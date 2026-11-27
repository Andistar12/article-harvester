"""Unit tests for the RSS article ingestor."""

from __future__ import annotations

from pathlib import Path

import yaml

from ingestor.fetcher import (
    ExtractedArticle,
    FeedEntry,
    canonicalize_url,
    is_sponsored,
    parse_feed_bytes,
    unescape_url,
)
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


def test_parse_feed_filters_sponsors_and_keeps_real_query_params() -> None:
    entries = parse_feed_bytes(SAMPLE_RSS, skip_sponsors=True)
    assert len(entries) == 1
    assert entries[0].title == "Agent Evaluation: Best Practices"
    assert entries[0].canonical_url == "https://engineering.example.com/posts/agent-evals?id=42"
    assert entries[0].published_at == "2026-11-26T12:00:00+00:00"
    assert entries[0].rss_summary == "How teams benchmark AI agents in production."


def test_is_sponsored() -> None:
    assert is_sponsored("Cool Product (Sponsor)", "https://x.com/a")
    assert is_sponsored("Cool Product", "https://x.com/a?utm_medium=paid-newsletter")
    assert not is_sponsored("Engineering Hiring Guide", "https://blog.example.com/hiring")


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
