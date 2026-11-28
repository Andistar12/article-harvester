"""Unit tests for the RSS article harvester."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
import yaml

from ingestor.bootstrap import ensure_open_webui_folder, render_oikb_config
from ingestor.config import AppConfig, FeedConfig, Settings, load_config
from ingestor.fetcher import (
    ExtractedArticle,
    FeedEntry,
    canonicalize_url,
    matches_exclude_keywords,
    parse_feed_bytes,
    unescape_url,
)
from ingestor.main import expire_old_articles, process_feed, run_once
from ingestor.state import StateStore
from ingestor.writer import build_article_path, render_markdown


SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Feed</title>
    <item>
      <title>Sponsor: Buy Our Tool (Sponsor)</title>
      <pubDate>Fri, 27 Nov 2026 00:00:00 GMT</pubDate>
      <guid isPermaLink="true">https://example.com/ad?utm_source=TLDR&amp;amp;utm_medium=paid-newsletter</guid>
      <description><![CDATA[Sponsored message.]]></description>
    </item>
    <item>
      <title>Agent Evaluation: Best Practices</title>
      <pubDate>Thu, 26 Nov 2026 12:00:00 GMT</pubDate>
      <guid isPermaLink="true">https://engineering.example.com/posts/agent-evals?utm_source=tldrai&amp;amp;id=42</guid>
      <description><![CDATA[<p>How teams benchmark <b>AI agents</b> in production.</p>]]></description>
    </item>
  </channel>
</rss>
"""


def test_unescape_and_canonicalize_url() -> None:
    raw = "https://Engineering.Example.com/posts/eval?utm_source=tldr&amp;amp;id=42&fbclid=abc#section"
    assert unescape_url(raw) == "https://Engineering.Example.com/posts/eval?utm_source=tldr&id=42&fbclid=abc#section"
    assert canonicalize_url(raw) == "https://engineering.example.com/posts/eval?id=42"


def test_parse_feed_filters_exclude_keywords_and_keeps_real_query_params() -> None:
    entries = parse_feed_bytes(
        SAMPLE_RSS,
        exclude_keywords=("(sponsor)", "[sponsor]", "utm_medium=paid-newsletter"),
    )
    assert len(entries) == 1
    assert entries[0].title == "Agent Evaluation: Best Practices"
    assert entries[0].canonical_url == "https://engineering.example.com/posts/agent-evals?id=42"
    assert entries[0].published_at == "2026-11-26T12:00:00+00:00"
    assert entries[0].rss_summary == "How teams benchmark AI agents in production."

    all_entries = parse_feed_bytes(SAMPLE_RSS)
    assert len(all_entries) == 2


def test_matches_exclude_keywords() -> None:
    assert matches_exclude_keywords("Cool Product (Sponsor)", "https://x.com/a", ["(sponsor)"])
    assert matches_exclude_keywords("Cool Product", "https://x.com/a?UTM_MEDIUM=PAID-NEWSLETTER", ["utm_medium=paid-newsletter"])
    assert matches_exclude_keywords("Weekly Hiring Roundup", "https://x.com/a", ["hiring"])
    assert not matches_exclude_keywords("Engineering Guide", "https://blog.example.com/guide", ["(sponsor)", "hiring"])
    assert not matches_exclude_keywords("Anything", "https://x.com/a", ["", "   "])
    assert not matches_exclude_keywords("Anything", "https://x.com/a", ())


def test_render_markdown_valid_frontmatter(tmp_path: Path) -> None:
    entry = FeedEntry(
        title='SWE Hiring: "Structured" Loops & Rubrics',
        raw_url="https://example.com/hiring?utm_source=tldr",
        canonical_url="https://example.com/hiring",
        published_at="2026-11-26T12:00:00+00:00",
        rss_summary="Summary text.",
        author="Jane Doe",
    )
    article = ExtractedArticle(
        entry=entry,
        markdown_body="## Section\n\nBody paragraph about structured interviews.",
        content_source="full_article",
        author="Jane Doe",
        site_name="Example Blog",
    )
    md = render_markdown(article, feed_name="tldr-newsletter", category="tech-digest")
    assert md.startswith("---\n")
    _, fm_raw, body = md.split("---", 2)
    fm = yaml.safe_load(fm_raw)
    assert fm["title"] == 'SWE Hiring: "Structured" Loops & Rubrics'
    assert fm["url"] == "https://example.com/hiring"
    assert fm["content_source"] == "full_article"
    assert "## Article Content" in body

    path = build_article_path(tmp_path, "tldr-newsletter", entry.title, entry.canonical_url, entry.published_at)
    assert path.parent.name == "tldr-newsletter"
    assert path.name.startswith("2026-11-26_swe-hiring-structured-loops-rubrics_")
    assert path.suffix == ".md"


def test_state_store_roundtrip(tmp_path: Path) -> None:
    db = StateStore(tmp_path / "state.db")
    try:
        assert not db.is_seen("https://example.com/1")
        db.mark_ingested(
            canonical_url="https://example.com/1",
            feed_name="tldr",
            title="Test",
            published_at="2026-11-26T00:00:00+00:00",
            file_path=tmp_path / "a.md",
            content_source="full_article",
        )
        assert db.is_seen("https://example.com/1")
        assert db.count() == 1
    finally:
        db.close()


def test_load_config_retention_days(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "feeds.yaml"
    cfg_path.write_text("feeds: []\n", encoding="utf-8")
    monkeypatch.delenv("RETENTION_DAYS", raising=False)
    assert load_config(cfg_path).settings.retention_days == 180

    cfg_path.write_text("settings:\n  retention_days: 90\nfeeds: []\n", encoding="utf-8")
    assert load_config(cfg_path).settings.retention_days == 90

    monkeypatch.setenv("RETENTION_DAYS", "30")
    assert load_config(cfg_path).settings.retention_days == 30


def test_load_config_per_feed_exclude_keywords(tmp_path: Path) -> None:
    cfg_path = tmp_path / "feeds.yaml"
    cfg_path.write_text(
        """
feeds:
  - name: feed-a
    url: https://example.com/a.xml
    exclude_keywords:
      - "(sponsor)"
      - "utm_medium=paid-newsletter"
  - name: feed-b
    url: https://example.com/b.xml
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.feeds[0].exclude_keywords == ("(sponsor)", "utm_medium=paid-newsletter")
    assert cfg.feeds[1].exclude_keywords == ()

    cfg_path.write_text(
        """
feeds:
  - name: bad-feed
    url: https://example.com/bad.xml
    exclude_keywords:
      key: value
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="exclude_keywords"):
        load_config(cfg_path)


def test_process_feed_applies_exclude_keywords_per_feed(tmp_path: Path) -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Feed</title>
    <item>
      <title>Podcast Episode: Agents</title>
      <pubDate>Thu, 26 Nov 2026 12:00:00 GMT</pubDate>
      <link>https://example.com/podcast-1</link>
      <description>Audio episode.</description>
    </item>
    <item>
      <title>Deep Dive on Evals</title>
      <pubDate>Thu, 26 Nov 2026 12:00:00 GMT</pubDate>
      <link>https://example.com/evals?ref=promo</link>
      <description>Eval article.</description>
    </item>
  </channel>
</rss>
"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=rss_xml)

    config = AppConfig(
        settings=Settings(
            fetch_full_html=False,
            output_dir=tmp_path / "articles",
            state_db=tmp_path / "state.db",
            retention_days=0,
        ),
        feeds=[
            FeedConfig(
                name="filtered-feed",
                url="https://feed.example.com/a.xml",
                exclude_keywords=("podcast", "ref=promo"),
            ),
            FeedConfig(
                name="unfiltered-feed",
                url="https://feed.example.com/b.xml",
            ),
        ],
    )

    async def _run() -> tuple[int, int]:
        db = StateStore(config.settings.state_db)
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                w1 = await process_feed(client, db, config, config.feeds[0])
                w2 = await process_feed(client, db, config, config.feeds[1])
                return w1, w2
        finally:
            db.close()

    written_filtered, written_unfiltered = asyncio.run(_run())
    assert written_filtered == 0
    assert written_unfiltered == 2


def test_render_oikb_config() -> None:
    rendered = render_oikb_config(kb_id="kb-123", interval="10m", concurrency=4, max_size="5mb")
    parsed = yaml.safe_load(rendered)
    assert parsed["defaults"]["interval"] == "10m"
    assert parsed["defaults"]["concurrency"] == 4
    assert parsed["defaults"]["filter"]["max-size"] == "5mb"
    assert parsed["sources"] == [
        {"name": "articles", "source": "/data/articles", "kb-id": "kb-123"}
    ]


def test_state_store_migrates_legacy_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE ingested_articles (
            canonical_url   TEXT PRIMARY KEY,
            feed_name       TEXT NOT NULL,
            title           TEXT NOT NULL,
            published_at    TEXT,
            file_path       TEXT NOT NULL,
            content_source  TEXT NOT NULL,
            fetch_error     TEXT,
            ingested_at     TEXT NOT NULL
        );
        INSERT INTO ingested_articles VALUES (
            'https://example.com/legacy',
            'tldr',
            'Legacy',
            '2026-01-01T00:00:00+00:00',
            '/data/articles/tldr/legacy.md',
            'full_article',
            NULL,
            '2026-01-02T00:00:00+00:00'
        );
        """
    )
    conn.commit()
    conn.close()

    db = StateStore(db_path)
    try:
        assert db.is_seen("https://example.com/legacy")
        assert db.count() == 1
        active = db.list_active_articles()
        assert len(active) == 1
        assert active[0].canonical_url == "https://example.com/legacy"

        assert db.mark_expired(["https://example.com/legacy"]) == 1
        assert db.count() == 0
        assert db.count(include_expired=True) == 1
        assert db.is_seen("https://example.com/legacy")
    finally:
        db.close()


def test_expire_old_articles_uses_publication_date_and_prunes_empty_dirs(tmp_path: Path) -> None:
    output_dir = tmp_path / "articles"
    old_dir = output_dir / "old-feed"
    keep_dir = output_dir / "keep-feed"
    old_dir.mkdir(parents=True)
    keep_dir.mkdir(parents=True)

    old_file = old_dir / "old.md"
    old_file.write_text("old", encoding="utf-8")
    missing_file = old_dir / "already-gone.md"
    recent_pub_old_ingest_file = keep_dir / "recent_pub.md"
    recent_pub_old_ingest_file.write_text("keep", encoding="utf-8")
    undated_old_file = keep_dir / "undated_old.md"
    undated_old_file.write_text("undated old", encoding="utf-8")

    db = StateStore(tmp_path / "state.db")
    try:
        # Expired by published_at (> 180 days before 2026-11-27)
        db.mark_ingested(
            canonical_url="https://example.com/old",
            feed_name="old-feed",
            title="Old",
            published_at="2026-05-01T00:00:00+00:00",
            file_path=old_file,
            content_source="full_article",
        )
        # Expired by published_at, file already absent on disk
        db.mark_ingested(
            canonical_url="https://example.com/missing",
            feed_name="old-feed",
            title="Missing",
            published_at="2026-04-01T00:00:00+00:00",
            file_path=missing_file,
            content_source="full_article",
        )
        # Kept because published_at is within 180 days (even if ingested_at were older)
        db.mark_ingested(
            canonical_url="https://example.com/recent-pub",
            feed_name="keep-feed",
            title="Recent Pub",
            published_at="2026-09-01T00:00:00+00:00",
            file_path=recent_pub_old_ingest_file,
            content_source="full_article",
        )
        db._conn.execute(
            "UPDATE ingested_articles SET ingested_at = ? WHERE canonical_url = ?",
            ("2025-01-01T00:00:00+00:00", "https://example.com/recent-pub"),
        )
        # Undated article falls back to ingested_at
        db.mark_ingested(
            canonical_url="https://example.com/undated-old",
            feed_name="keep-feed",
            title="Undated Old",
            published_at=None,
            file_path=undated_old_file,
            content_source="full_article",
        )
        db._conn.execute(
            "UPDATE ingested_articles SET ingested_at = ? WHERE canonical_url = ?",
            ("2026-01-01T00:00:00+00:00", "https://example.com/undated-old"),
        )
        db._conn.commit()

        now = datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc)

        # retention_days=0 disables expiration
        assert expire_old_articles(db, output_dir, retention_days=0, now=now) == 0
        assert old_file.exists()

        expired = expire_old_articles(db, output_dir, retention_days=180, now=now)
        assert expired == 3
        assert not old_file.exists()
        assert not old_dir.exists()
        assert output_dir.exists()
        assert keep_dir.exists()
        assert recent_pub_old_ingest_file.exists()
        assert not undated_old_file.exists()
        assert db.count() == 1
        assert db.count(include_expired=True) == 4
        assert db.is_seen("https://example.com/old")
    finally:
        db.close()


def test_process_feed_skips_entries_older_than_retention(tmp_path: Path) -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Test Feed</title>
    <item>
      <title>Old Post</title>
      <pubDate>Sun, 01 Mar 2026 00:00:00 GMT</pubDate>
      <link>https://example.com/old-post</link>
      <description>Old summary.</description>
    </item>
    <item>
      <title>Recent Post</title>
      <pubDate>Thu, 26 Nov 2026 12:00:00 GMT</pubDate>
      <link>https://example.com/recent-post</link>
      <description>Recent summary.</description>
    </item>
  </channel>
</rss>
"""
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if str(request.url) == "https://feed.example.com/rss.xml":
            return httpx.Response(200, content=rss_xml)
        raise AssertionError(f"Unexpected HTTP request: {request.url}")

    config = AppConfig(
        settings=Settings(
            fetch_full_html=False,
            output_dir=tmp_path / "articles",
            state_db=tmp_path / "state.db",
            retention_days=180,
        ),
        feeds=[FeedConfig(name="test", url="https://feed.example.com/rss.xml")],
    )

    async def _run() -> int:
        db = StateStore(config.settings.state_db)
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await process_feed(
                    client,
                    db,
                    config,
                    config.feeds[0],
                    now=datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc),
                )
        finally:
            db.close()

    written = asyncio.run(_run())
    assert written == 1
    assert requested_urls == ["https://feed.example.com/rss.xml"]

    db = StateStore(config.settings.state_db)
    try:
        assert db.is_seen("https://example.com/recent-post")
        assert not db.is_seen("https://example.com/old-post")
    finally:
        db.close()


def test_run_once_triggers_oikb_when_articles_expire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_dir = tmp_path / "articles"
    feed_dir = output_dir / "tldr"
    feed_dir.mkdir(parents=True)
    expired_file = feed_dir / "expired.md"
    expired_file.write_text("expired", encoding="utf-8")

    db_path = tmp_path / "state.db"
    db = StateStore(db_path)
    db.mark_ingested(
        canonical_url="https://example.com/expired",
        feed_name="tldr",
        title="Expired",
        published_at="2020-01-01T00:00:00+00:00",
        file_path=expired_file,
        content_source="full_article",
    )
    db.close()

    triggered: list[str] = []

    async def fake_trigger(trigger_url: str, api_key: str | None) -> None:
        triggered.append(trigger_url)

    monkeypatch.setattr("ingestor.main.trigger_oikb_sync", fake_trigger)

    config = AppConfig(
        settings=Settings(
            output_dir=output_dir,
            state_db=db_path,
            retention_days=180,
            oikb_trigger_url="http://oikb:8080/sync/articles",
        ),
        feeds=[],
    )
    written = asyncio.run(run_once(config))
    assert written == 0
    assert triggered == ["http://oikb:8080/sync/articles"]
    assert not expired_file.exists()


def test_ensure_open_webui_folder_creates_folder_with_kb() -> None:
    calls: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path == "/api/v1/folders/":
            return httpx.Response(200, json=[])
        if request.method == "POST" and request.url.path == "/api/v1/folders/":
            return httpx.Response(200, json={"id": "folder-1", "name": "Tech Articles"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    with httpx.Client(base_url="http://open-webui:8080", transport=httpx.MockTransport(handler)) as client:
        folder_id = ensure_open_webui_folder(
            client,
            headers={"Authorization": "Bearer tok"},
            folder_name="Tech Articles",
            kb_id="kb-1",
            kb_name="Tech Articles",
        )

    assert folder_id == "folder-1"
    assert calls == [
        ("GET", "/api/v1/folders/", None),
        (
            "POST",
            "/api/v1/folders/",
            {
                "name": "Tech Articles",
                "data": {"files": [{"type": "collection", "id": "kb-1", "name": "Tech Articles"}]},
            },
        ),
    ]


def test_ensure_open_webui_folder_updates_existing_folder_and_is_idempotent() -> None:
    attached = False
    updates: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attached
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        if request.method == "GET" and request.url.path == "/api/v1/folders/":
            return httpx.Response(200, json=[{"id": "folder-1", "name": "Tech Articles", "parent_id": None}])
        if request.method == "GET" and request.url.path == "/api/v1/folders/folder-1":
            files = [{"type": "file", "id": "file-99", "name": "notes.md"}]
            if attached:
                files.append({"type": "collection", "id": "kb-1", "name": "Tech Articles"})
            return httpx.Response(200, json={"id": "folder-1", "name": "Tech Articles", "data": {"files": files}})
        if request.method == "POST" and request.url.path == "/api/v1/folders/folder-1/update":
            assert body is not None
            updates.append(body)
            attached = True
            return httpx.Response(200, json={"id": "folder-1", "name": "Tech Articles"})
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    with httpx.Client(base_url="http://open-webui:8080", transport=httpx.MockTransport(handler)) as client:
        first_id = ensure_open_webui_folder(
            client,
            headers={"Authorization": "Bearer tok"},
            folder_name="Tech Articles",
            kb_id="kb-1",
            kb_name="Tech Articles",
        )
        second_id = ensure_open_webui_folder(
            client,
            headers={"Authorization": "Bearer tok"},
            folder_name="Tech Articles",
            kb_id="kb-1",
            kb_name="Tech Articles",
        )

    assert first_id == "folder-1"
    assert second_id == "folder-1"
    assert updates == [
        {
            "data": {
                "files": [
                    {"type": "file", "id": "file-99", "name": "notes.md"},
                    {"type": "collection", "id": "kb-1", "name": "Tech Articles"},
                ]
            }
        }
    ]
