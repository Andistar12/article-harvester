"""CLI and polling daemon for the RSS article ingestor."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

import httpx

from ingestor.config import AppConfig, FeedConfig, load_config
from ingestor.fetcher import extract_article, fetch_feed
from ingestor.state import StateStore
from ingestor.writer import write_article

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("ingestor")


async def process_feed(
    client: httpx.AsyncClient,
    state: StateStore,
    config: AppConfig,
    feed: FeedConfig,
) -> int:
    skip_sponsors = (
        feed.skip_sponsors
        if feed.skip_sponsors is not None
        else config.settings.skip_sponsors
    )
    max_items = (
        feed.max_items_per_run
        if feed.max_items_per_run is not None
        else config.settings.max_items_per_feed_per_run
    )

    logger.info("Polling feed '%s' (%s)", feed.name, feed.url)
    entries = await fetch_feed(client, feed.url, skip_sponsors=skip_sponsors)
    unseen = [e for e in entries if not state.is_seen(e.canonical_url)]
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


async def trigger_oikb_sync(trigger_url: str, api_key: str | None) -> None:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(trigger_url, headers=headers)
            resp.raise_for_status()
            logger.info("Triggered oikb sync (%s): %s", trigger_url, resp.text[:200])
    except Exception as exc:
        logger.warning("Failed to trigger oikb sync (%s): %s", trigger_url, exc)


async def run_once(config: AppConfig) -> int:
    state = StateStore(config.settings.state_db)
    total_written = 0
    try:
        timeout = httpx.Timeout(config.settings.request_timeout_seconds)
        async with httpx.AsyncClient(timeout=timeout) as client:
            for feed in config.feeds:
                if not feed.enabled:
                    continue
                try:
                    total_written += await process_feed(client, state, config, feed)
                except Exception as exc:
                    logger.exception("Error polling feed '%s': %s", feed.name, exc)
    finally:
        state.close()

    if total_written > 0 and config.settings.oikb_trigger_url:
        await trigger_oikb_sync(
            config.settings.oikb_trigger_url,
            config.settings.oikb_api_key,
        )
    return total_written


async def run_daemon(config_path: str | None) -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    while not stop_event.is_set():
        config = load_config(config_path)
        await run_once(config)
        interval = max(10, config.settings.poll_interval_seconds)
        logger.info("Sleeping %ds until next poll", interval)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue

    logger.info("Ingestor shutting down cleanly.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RSS article ingestor")
    parser.add_argument("--config", default=None, help="Path to feeds.yaml")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single poll cycle and exit",
    )
    args = parser.parse_args(argv)

    if args.once:
        config = load_config(args.config)
        asyncio.run(run_once(config))
        return 0

    asyncio.run(run_daemon(args.config))
    return 0


if __name__ == "__main__":
    sys.exit(main())
