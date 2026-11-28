"""RSS feed parsing and HTML-to-Markdown article extraction."""

from __future__ import annotations

import asyncio
import calendar
from collections.abc import Sequence
import html
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import feedparser
import httpx
import trafilatura
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

_TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "yclid",
    "mc_cid",
    "mc_eid",
    "mkt_tok",
    "_hsenc",
    "_hsmi",
}

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_MIN_EXTRACTED_CHARS = 120


@dataclass(frozen=True)
class FeedEntry:
    title: str
    raw_url: str
    canonical_url: str
    published_at: str | None
    rss_summary: str
    author: str | None


@dataclass(frozen=True)
class ExtractedArticle:
    entry: FeedEntry
    markdown_body: str
    content_source: str  # "full_article" | "rss_summary"
    author: str | None
    site_name: str | None
    fetch_error: str | None = None


def unescape_url(raw: str) -> str:
    """Decode single- or double-escaped HTML entities in feed URLs."""
    val = (raw or "").strip()
    for _ in range(3):
        decoded = html.unescape(val)
        if decoded == val:
            break
        val = decoded
    return val


def canonicalize_url(url: str) -> str:
    """Normalize a URL and strip tracking query parameters."""
    cleaned = unescape_url(url)
    if not cleaned:
        return ""
    parts = urlsplit(cleaned)
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    new_query = urlencode(query_pairs, doseq=True)
    path = parts.path or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, new_query, ""))


def matches_exclude_keywords(
    title: str,
    raw_url: str,
    keywords: Sequence[str],
) -> bool:
    if not keywords:
        return False
    t = title.lower()
    u = raw_url.lower()
    for kw in keywords:
        needle = kw.lower()
        if needle.strip() and (needle in t or needle in u):
            return True
    return False


def clean_html_snippet(raw_html: str) -> str:
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    text = soup.get_text(separator=" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def _parse_published(entry: dict) -> str | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        ts = calendar.timegm(parsed)
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return None


def parse_feed_bytes(
    content: bytes,
    exclude_keywords: Sequence[str] = (),
) -> list[FeedEntry]:
    parsed = feedparser.parse(content)
    results: list[FeedEntry] = []
    seen_in_feed: set[str] = set()

    for item in parsed.entries:
        title = clean_html_snippet(str(item.get("title") or "Untitled"))
        raw_link = str(item.get("link") or item.get("id") or "").strip()
        raw_link = unescape_url(raw_link)
        if not raw_link:
            continue

        if matches_exclude_keywords(title, raw_link, exclude_keywords):
            continue

        canonical = canonicalize_url(raw_link)
        if not canonical or canonical in seen_in_feed:
            continue
        seen_in_feed.add(canonical)

        summary_raw = ""
        if item.get("content") and isinstance(item["content"], list):
            summary_raw = str(item["content"][0].get("value") or "")
        if not summary_raw:
            summary_raw = str(item.get("summary") or item.get("description") or "")

        results.append(
            FeedEntry(
                title=title,
                raw_url=raw_link,
                canonical_url=canonical,
                published_at=_parse_published(item),
                rss_summary=clean_html_snippet(summary_raw),
                author=str(item.get("author")) if item.get("author") else None,
            )
        )

    return results


async def fetch_feed(
    client: httpx.AsyncClient,
    feed_url: str,
    exclude_keywords: Sequence[str] = (),
) -> list[FeedEntry]:
    resp = await client.get(feed_url, follow_redirects=True)
    resp.raise_for_status()
    return parse_feed_bytes(resp.content, exclude_keywords=exclude_keywords)


def _extract_markdown_sync(html_text: str, url: str) -> tuple[str | None, str | None, str | None]:
    extracted = trafilatura.extract(
        html_text,
        url=url,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_formatting=True,
        favor_precision=False,
    )
    meta = trafilatura.extract_metadata(html_text, default_url=url)
    author = meta.author if meta and meta.author else None
    site_name = meta.sitename if meta and meta.sitename else None
    return extracted, author, site_name


async def extract_article(
    client: httpx.AsyncClient,
    entry: FeedEntry,
    fetch_full_html: bool = True,
    fallback_to_rss_summary: bool = True,
) -> ExtractedArticle | None:
    if not fetch_full_html:
        if entry.rss_summary:
            return ExtractedArticle(
                entry=entry,
                markdown_body=entry.rss_summary,
                content_source="rss_summary",
                author=entry.author,
                site_name=None,
            )
        return None

    fetch_error: str | None = None
    try:
        resp = await client.get(
            entry.canonical_url,
            headers=_BROWSER_HEADERS,
            follow_redirects=True,
        )
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "").lower()
        if "html" not in content_type and "xml" not in content_type:
            fetch_error = f"Unsupported content-type: {content_type or 'unknown'}"
        else:
            extracted, meta_author, site_name = await asyncio.to_thread(
                _extract_markdown_sync, resp.text, str(resp.url)
            )
            if extracted and len(extracted.strip()) >= _MIN_EXTRACTED_CHARS:
                return ExtractedArticle(
                    entry=entry,
                    markdown_body=extracted.strip(),
                    content_source="full_article",
                    author=entry.author or meta_author,
                    site_name=site_name,
                )
            fetch_error = "Extracted article text too short or empty"
    except Exception as exc:
        fetch_error = f"{type(exc).__name__}: {exc}"

    if fallback_to_rss_summary and entry.rss_summary:
        logger.info(
            "Fallback to RSS summary for %s (%s)", entry.canonical_url, fetch_error
        )
        return ExtractedArticle(
            entry=entry,
            markdown_body=entry.rss_summary,
            content_source="rss_summary",
            author=entry.author,
            site_name=None,
            fetch_error=fetch_error,
        )

    logger.warning("Skipping %s: %s", entry.canonical_url, fetch_error)
    return None
