"""SQLite state tracking for ingested articles."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path


_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingested_articles (
    canonical_url   TEXT PRIMARY KEY,
    feed_name       TEXT NOT NULL,
    title           TEXT NOT NULL,
    published_at    TEXT,
    file_path       TEXT NOT NULL,
    content_source  TEXT NOT NULL,
    fetch_error     TEXT,
    ingested_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ingested_feed ON ingested_articles(feed_name);
"""


class StateStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def is_seen(self, canonical_url: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM ingested_articles WHERE canonical_url = ?",
            (canonical_url,),
        ).fetchone()
        return row is not None

    def mark_ingested(
        self,
        canonical_url: str,
        feed_name: str,
        title: str,
        published_at: str | None,
        file_path: Path,
        content_source: str,
        fetch_error: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self._conn.execute(
            """
            INSERT OR REPLACE INTO ingested_articles (
                canonical_url, feed_name, title, published_at,
                file_path, content_source, fetch_error, ingested_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                canonical_url,
                feed_name,
                title,
                published_at,
                str(file_path),
                content_source,
                fetch_error,
                now,
            ),
        )
        self._conn.commit()

    def count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM ingested_articles").fetchone()
        return int(row[0]) if row else 0
