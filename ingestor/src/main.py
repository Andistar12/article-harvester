"""CLI and polling daemon for the RSS article harvester."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import logging
import os
import signal
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from ingestor.config import AppConfig, FeedConfig, load_config
from ingestor.fetcher import extract_article, fetch_feed
from ingestor.notifier import send_error_webhook
from ingestor.state import StateStore
from ingestor.writer import write_article

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("article-harvester")


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def retention_cutoff(retention_days: int, now: datetime | None = None) -> datetime | None:
    if retention_days <= 0:
        return None
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return ref - timedelta(days=retention_days)


def is_within_retention(published_at: str | None, cutoff: datetime | None) -> bool:
    if cutoff is None:
        return True
    pub_dt = _parse_iso_datetime(published_at)
    if pub_dt is None:
        return True
    return pub_dt >= cutoff


def _prune_empty_parents(file_path: Path, root_dir: Path) -> None:
    try:
        resolved_root = root_dir.resolve()
        current = file_path.resolve().parent
    except OSError:
        return

    while current != resolved_root and resolved_root in current.parents:
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def expire_old_articles(
    state: StateStore,
    output_dir: Path,
    retention_days: int,
    now: datetime | None = None,
) -> int:
    cutoff = retention_cutoff(retention_days, now=now)
    if cutoff is None:
        return 0

    expired_urls: list[str] = []
    for article in state.list_active_articles():
        ref_dt = _parse_iso_datetime(article.published_at) or _parse_iso_datetime(
            article.ingested_at
        )
        if ref_dt is None or ref_dt >= cutoff:
            continue

        try:
            article.file_path.unlink(missing_ok=True)
            _prune_empty_parents(article.file_path, output_dir)
        except OSError as exc:
            logger.warning(
                "Failed to remove expired article file %s: %s",
                article.file_path,
                exc,
            )
            continue

        expired_urls.append(article.canonical_url)

    if expired_urls:
        state.mark_expired(expired_urls)
        logger.info(
            "Expired %d article(s) older than %d day(s) (active tracked=%d)",
            len(expired_urls),
            retention_days,
            state.count(),
        )
    return len(expired_urls)


async def process_feed(
    client: httpx.AsyncClient,
    state: StateStore,
    config: AppConfig,
    feed: FeedConfig,
    now: datetime | None = None,
) -> int:
    max_items = (
        feed.max_items_per_run
        if feed.max_items_per_run is not None
        else config.settings.max_items_per_feed_per_run
    )
    cutoff = retention_cutoff(config.settings.retention_days, now=now)

    logger.info("Polling feed '%s' (%s)", feed.name, feed.url)
    entries = await fetch_feed(
        client,
        feed.url,
        exclude_keywords=feed.exclude_keywords,
    )
    unseen_all = [e for e in entries if not state.is_seen(e.canonical_url)]
    unseen = [e for e in unseen_all if is_within_retention(e.published_at, cutoff)]
    skipped_old = len(unseen_all) - len(unseen)
    if skipped_old > 0:
        logger.info(
            "Feed '%s': skipped %d article(s) published more than %d day(s) ago",
            feed.name,
            skipped_old,
            config.settings.retention_days,
        )
    if max_items > 0:
        unseen = unseen[:max_items]

    if not unseen:
        logger.info("Feed '%s': no new articles (total parsed=%d)", feed.name, len(entries))
        return 0

    logger.info("Feed '%s': fetching %d new article(s)", feed.name, len(unseen))
    sem = asyncio.Semaphore(max(1, config.settings.concurrency))

    async def _worker(entry):
        async with sem:
            return await extract_article(
                client,
                entry,
                fetch_full_html=config.settings.fetch_full_html,
                fallback_to_rss_summary=config.settings.fallback_to_rss_summary,
            )

    results = await asyncio.gather(*(_worker(e) for e in unseen))
    written = 0
    for article in results:
        if article is None:
            continue
        path = write_article(
            output_dir=config.settings.output_dir,
            feed_name=feed.name,
            category=feed.category,
            article=article,
        )
        state.mark_ingested(
            canonical_url=article.entry.canonical_url,
            feed_name=feed.name,
            title=article.entry.title,
            published_at=article.entry.published_at,
            file_path=path,
            content_source=article.content_source,
            fetch_error=article.fetch_error,
        )
        written += 1

    logger.info(
        "Feed '%s': wrote %d article(s) (total tracked=%d)",
        feed.name,
        written,
        state.count(),
    )
    return written


async def trigger_oikb_sync(trigger_url: str, api_key: str | None) -> str | None:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(trigger_url, headers=headers)
            resp.raise_for_status()
            logger.info("Triggered oikb sync (%s): %s", trigger_url, resp.text[:200])
            return None
    except Exception as exc:
        logger.warning("Failed to trigger oikb sync (%s): %s", trigger_url, exc)
        return f"oikb sync ({trigger_url}): {type(exc).__name__}: {exc}"


@dataclass(frozen=True)
class RunResult:
    written: int
    expired: int
    errors: tuple[str, ...]
    fatal_error: Exception | None = None


async def _run_once(config: AppConfig) -> RunResult:
    state: StateStore | None = None
    total_written = 0
    total_expired = 0
    errors: list[str] = []
    fatal_error: Exception | None = None

    try:
        state = StateStore(config.settings.state_db)
        total_expired = expire_old_articles(
            state=state,
            output_dir=config.settings.output_dir,
            retention_days=config.settings.retention_days,
        )
        timeout = httpx.Timeout(config.settings.request_timeout_seconds)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for feed in config.feeds:
                if not feed.enabled:
                    continue
                try:
                    total_written += await process_feed(client, state, config, feed)
                except Exception as exc:
                    logger.exception("Error polling feed '%s': %s", feed.name, exc)
                    errors.append(
                        f"Feed '{feed.name}' ({feed.url}): {type(exc).__name__}: {exc}"
                    )
    except Exception as exc:
        logger.exception("Ingest run failed: %s", exc)
        errors.append(f"Ingest run: {type(exc).__name__}: {exc}")
        fatal_error = exc
    finally:
        if state is not None:
            state.close()

    if (
        fatal_error is None
        and (total_written > 0 or total_expired > 0)
        and config.settings.oikb_trigger_url
    ):
        try:
            oikb_err = await trigger_oikb_sync(
                config.settings.oikb_trigger_url,
                config.settings.oikb_api_key,
            )
        except Exception as exc:
            oikb_err = (
                f"oikb sync ({config.settings.oikb_trigger_url}): "
                f"{type(exc).__name__}: {exc}"
            )
        if oikb_err:
            errors.append(oikb_err)

    if errors:
        await send_error_webhook(
            config.settings.error_webhook_url,
            errors,
            written=total_written,
            expired=total_expired,
        )

    return RunResult(
        written=total_written,
        expired=total_expired,
        errors=tuple(errors),
        fatal_error=fatal_error,
    )


async def run_once(config: AppConfig) -> int:
    result = await _run_once(config)
    if result.fatal_error is not None:
        raise result.fatal_error
    return result.written


def _fallback_poll_interval() -> int:
    raw = os.getenv("POLL_INTERVAL_SECONDS", "").strip()
    if raw:
        try:
            return max(10, int(raw))
        except ValueError:
            pass
    return 900


async def run_daemon(config_path: str | None) -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    while not stop_event.is_set():
        interval = _fallback_poll_interval()
        try:
            config = load_config(config_path)
            interval = max(10, config.settings.poll_interval_seconds)
        except Exception as exc:
            logger.exception("Failed to load config: %s", exc)
            cfg_label = config_path or os.getenv("FEEDS_CONFIG", "/app/feeds.yaml")
            await send_error_webhook(
                os.getenv("ERROR_WEBHOOK_URL", "").strip() or None,
                [f"Configuration load ({cfg_label}): {type(exc).__name__}: {exc}"],
            )
        else:
            await _run_once(config)

        logger.info("Sleeping %ds until next poll", interval)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue

    logger.info("Article harvester shutting down cleanly.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RSS article harvester")
    parser.add_argument("--config", default=None, help="Path to feeds.yaml")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single poll cycle and exit",
    )
    args = parser.parse_args(argv)

    if args.once:
        try:
            config = load_config(args.config)
        except Exception as exc:
            logger.exception("Failed to load config: %s", exc)
            cfg_label = args.config or os.getenv("FEEDS_CONFIG", "/app/feeds.yaml")
            asyncio.run(
                send_error_webhook(
                    os.getenv("ERROR_WEBHOOK_URL", "").strip() or None,
                    [f"Configuration load ({cfg_label}): {type(exc).__name__}: {exc}"],
                )
            )
            return 1

        result = asyncio.run(_run_once(config))
        return 1 if result.errors else 0

    asyncio.run(run_daemon(args.config))
    return 0


if __name__ == "__main__":
    sys.exit(main())
