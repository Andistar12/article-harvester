"""Markdown writer for harvested articles."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path

import yaml

from ingestor.fetcher import ExtractedArticle


def slugify(text: str, max_len: int = 64) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not slug:
        slug = "article"
    return slug[:max_len].rstrip("-")


def build_article_path(
    output_dir: Path,
    feed_name: str,
    title: str,
    canonical_url: str,
    published_at: str | None,
) -> Path:
    date_prefix = "undated"
    if published_at:
        date_prefix = published_at[:10]
    digest = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:8]
    filename = f"{date_prefix}_{slugify(title)}_{digest}.md"
    return output_dir / slugify(feed_name, max_len=40) / filename


def render_markdown(
    article: ExtractedArticle,
    feed_name: str,
    category: str,
    ingested_at: str | None = None,
) -> str:
    now_iso = ingested_at or datetime.now(timezone.utc).isoformat()
    entry = article.entry

    frontmatter: dict[str, object] = {
        "title": entry.title,
        "url": entry.canonical_url,
        "feed": feed_name,
        "category": category,
        "published_at": entry.published_at,
        "ingested_at": now_iso,
        "content_source": article.content_source,
    }
    if article.author:
        frontmatter["author"] = article.author
    if article.site_name:
        frontmatter["site_name"] = article.site_name
    if article.fetch_error:
        frontmatter["fetch_error"] = article.fetch_error

    yaml_header = yaml.safe_dump(
        frontmatter,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
    ).strip()

    lines = [
        "---",
        yaml_header,
        "---",
        "",
        f"# {entry.title}",
        "",
        f"- **URL:** {entry.canonical_url}",
        f"- **Feed:** {feed_name} ({category})",
    ]
    if entry.published_at:
        lines.append(f"- **Published:** {entry.published_at[:10]}")
    if article.author:
        lines.append(f"- **Author:** {article.author}")
    lines.append("")

    if entry.rss_summary and article.content_source == "full_article":
        lines.extend(["## RSS Summary", "", entry.rss_summary, ""])

    section_heading = (
        "## Article Content"
        if article.content_source == "full_article"
        else "## Summary (Full HTML Unavailable)"
    )
    lines.extend([section_heading, "", article.markdown_body.strip(), ""])

    return "\n".join(lines)


def write_article(
    output_dir: Path,
    feed_name: str,
    category: str,
    article: ExtractedArticle,
) -> Path:
    target = build_article_path(
        output_dir=output_dir,
        feed_name=feed_name,
        title=article.entry.title,
        canonical_url=article.entry.canonical_url,
        published_at=article.entry.published_at,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    content = render_markdown(article, feed_name=feed_name, category=category)
    target.write_text(content, encoding="utf-8")
    return target
