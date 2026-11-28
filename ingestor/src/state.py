"""SQLite state tracking for harvested articles."""

from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from collections.abc import Sequence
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
    ingested_at     TEXT NOT NULL,
    expired_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_ingested_feed ON ingested_articles(feed_name);
"""


@dataclass(frozen=True)
class StoredArticle:
    canonical_url: str
    published_at: str | None
    ingested_at: str
    file_path: Path


class StateStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        columns = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(ingested_articles)").fetchall()
        }
        if "expired_at" not in columns:
            self._conn.execute("ALTER TABLE ingested_articles ADD COLUMN expired_at TEXT")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ingested_expired ON ingested_articles(expired_at)"
        )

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

    def list_active_articles(self) -> list[StoredArticle]:
        rows = self._conn.execute(
            """
            SELECT canonical_url, published_at, ingested_at, file_path
            FROM ingested_articles
            WHERE expired_at IS NULL
            """
        ).fetchall()
        return [
            StoredArticle(
                canonical_url=row[0],
                published_at=row[1],
                ingested_at=row[2],
                file_path=Path(row[3]),
            )
            for row in rows
        ]

    def mark_expired(
        self,
        canonical_urls: Sequence[str],
        expired_at: str | None = None,
    ) -> int:
        if not canonical_urls:
            return 0
        now = expired_at or datetime.now(timezone.utc).isoformat()
        cur = self._conn.executemany(
            """
            UPDATE ingested_articles
            SET expired_at = ?
            WHERE canonical_url = ? AND expired_at IS NULL
            """,
            [(now, url) for url in canonical_urls],
        )
        self._conn.commit()
        return cur.rowcount

    def count(self, include_expired: bool = False) -> int:
        if include_expired:
            row = self._conn.execute("SELECT COUNT(*) FROM ingested_articles").fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM ingested_articles WHERE expired_at IS NULL"
            ).fetchone()
        return int(row[0]) if row else 0
