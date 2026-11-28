"""Slack-compatible webhook notifications for ingest job failures."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
import logging

import httpx

logger = logging.getLogger("article-harvester")

_MAX_ERROR_LEN = 400
_MAX_MESSAGE_LEN = 3500


def _truncate(text: str, max_len: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def format_failure_message(
    errors: Sequence[str],
    *,
    written: int | None = None,
    expired: int | None = None,
    timestamp: datetime | None = None,
) -> str:
    ts = (timestamp or datetime.now(timezone.utc)).isoformat()
    lines = [
        "🚨 *article-harvester ingest job failed*",
        f"*Time:* {ts}",
        f"*Errors ({len(errors)}):*",
    ]
    for err in errors:
        lines.append(f"• {_truncate(err, _MAX_ERROR_LEN)}")

    if written is not None or expired is not None:
        parts = []
        if written is not None:
            parts.append(f"{written} article(s) written")
        if expired is not None:
            parts.append(f"{expired} expired")
        lines.append(f"*Run summary:* {', '.join(parts)}")

    message = "\n".join(lines)
    if len(message) > _MAX_MESSAGE_LEN:
        suffix = "\n... (truncated)"
        message = message[: _MAX_MESSAGE_LEN - len(suffix)].rstrip() + suffix
    return message


async def send_error_webhook(
    webhook_url: str | None,
    errors: Sequence[str],
    *,
    written: int | None = None,
    expired: int | None = None,
    timeout_seconds: float = 10.0,
    client: httpx.AsyncClient | None = None,
) -> bool:
    """Send a Slack-compatible error webhook payload. Returns True if delivered."""
    if not webhook_url or not errors:
        return False

    payload = {
        "text": format_failure_message(
            errors,
            written=written,
            expired=expired,
        )
    }

    try:
        if client is not None:
            resp = await client.post(webhook_url, json=payload)
            resp.raise_for_status()
        else:
            async with httpx.AsyncClient(timeout=timeout_seconds) as owned_client:
                resp = await owned_client.post(webhook_url, json=payload)
                resp.raise_for_status()
        logger.info("Sent failure alert to error webhook")
        return True
    except Exception as exc:
        logger.warning("Failed to send error webhook: %s", exc)
        return False
