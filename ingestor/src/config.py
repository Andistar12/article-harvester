"""Configuration loader for the RSS article harvester."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class FeedConfig:
    name: str
    url: str
    category: str = "general"
    enabled: bool = True
    max_items_per_run: int | None = None
    exclude_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settings:
    poll_interval_seconds: int = 900
    request_timeout_seconds: float = 20.0
    concurrency: int = 4
    max_items_per_feed_per_run: int = 15
    fetch_full_html: bool = True
    fallback_to_rss_summary: bool = True
    output_dir: Path = Path("/data/articles")
    state_db: Path = Path("/data/state/ingestor.db")
    retention_days: int = 180
    oikb_trigger_url: str | None = None
    oikb_api_key: str | None = None
    error_webhook_url: str | None = None


@dataclass(frozen=True)
class AppConfig:
    settings: Settings = field(default_factory=Settings)
    feeds: list[FeedConfig] = field(default_factory=list)


def _env_int(name: str, default: int) -> int:
    val = os.getenv(name)
    return int(val) if val not in (None, "") else default


def _env_str(name: str, default: str | None = None) -> str | None:
    val = os.getenv(name)
    if val is not None and val.strip():
        return val.strip()
    if default is not None and str(default).strip():
        return str(default).strip()
    return None


def _parse_keywords(raw: Any, feed_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        return (raw,) if raw.strip() else ()
    if isinstance(raw, (list, tuple)):
        return tuple(str(k) for k in raw if k is not None and str(k).strip())
    raise ValueError(f"Feed '{feed_name}': exclude_keywords must be a list of strings")


def load_config(path: str | Path | None = None) -> AppConfig:
    config_path = Path(path or os.getenv("FEEDS_CONFIG", "/app/feeds.yaml"))
    if not config_path.exists():
        raise FileNotFoundError(f"Feeds config not found: {config_path}")

    raw: dict[str, Any] = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    s_raw: dict[str, Any] = raw.get("settings") or {}

    settings = Settings(
        poll_interval_seconds=_env_int(
            "POLL_INTERVAL_SECONDS", int(s_raw.get("poll_interval_seconds", 900))
        ),
        request_timeout_seconds=float(s_raw.get("request_timeout_seconds", 20.0)),
        concurrency=int(s_raw.get("concurrency", 4)),
        max_items_per_feed_per_run=_env_int(
            "MAX_ITEMS_PER_FEED_PER_RUN",
            int(s_raw.get("max_items_per_feed_per_run", 15)),
        ),
        fetch_full_html=bool(s_raw.get("fetch_full_html", True)),
        fallback_to_rss_summary=bool(s_raw.get("fallback_to_rss_summary", True)),
        output_dir=Path(os.getenv("OUTPUT_DIR") or s_raw.get("output_dir", "/data/articles")),
        state_db=Path(os.getenv("STATE_DB") or s_raw.get("state_db", "/data/state/ingestor.db")),
        retention_days=_env_int(
            "RETENTION_DAYS",
            int(s_raw.get("retention_days", 180)),
        ),
        oikb_trigger_url=os.getenv("OIKB_TRIGGER_URL") or None,
        oikb_api_key=os.getenv("OIKB_API_KEY") or None,
        error_webhook_url=_env_str("ERROR_WEBHOOK_URL", s_raw.get("error_webhook_url")),
    )

    feeds: list[FeedConfig] = []
    for item in raw.get("feeds") or []:
        name = str(item["name"])
        feeds.append(
            FeedConfig(
                name=name,
                url=str(item["url"]),
                category=str(item.get("category", "general")),
                enabled=bool(item.get("enabled", True)),
                max_items_per_run=(
                    int(item["max_items_per_run"])
                    if item.get("max_items_per_run") is not None
                    else None
                ),
                exclude_keywords=_parse_keywords(item.get("exclude_keywords"), name),
            )
        )

    return AppConfig(settings=settings, feeds=feeds)
