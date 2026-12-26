"""Versioned, deduplicated transfer activity event store for TAMS Phase 17.

Persisted in the existing SQLite history database (``activity_events`` table)
with zero credentials or raw file contents.

Event types: ``started``, ``paused``, ``resumed``, ``completed``, ``failed``.
``completed`` events are strictly gated on ``verified=True`` so notifications
can never fire before whole-file SHA-256 verification succeeds.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from tams.manifest import utc_now_iso
from tams.security import redact_secrets

ACTIVITY_SCHEMA_VERSION = "1.0"
VALID_EVENT_TYPES: frozenset[str] = frozenset(
    {"started", "paused", "resumed", "completed", "failed"}
)


def _activity_date_bounds(
    date_range: str,
    *,
    now: datetime | None = None,
) -> tuple[str | None, str | None, bool]:
    ref = now or datetime.now(timezone.utc)
    key = str(date_range or "").strip().lower()
    if key == "today":
        return ref.strftime("%Y-%m-%dT00:00:00"), None, False
    if key == "7d":
        return (ref - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S"), None, False
    if key == "30d":
        return (ref - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S"), None, False
    if key == "90d":
        return (ref - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%S"), None, False
    if key == "older":
        return None, (ref - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%S"), True
    return None, None, False


class ActivityStore:
    """SQLite-backed deduplicated activity log (zero secrets)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS activity_events (
                    event_id TEXT PRIMARY KEY,
                    schema_version TEXT NOT NULL,
                    transfer_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    dedup_key TEXT NOT NULL UNIQUE,
                    verified INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_activity_transfer_time
                ON activity_events (transfer_id, created_at DESC)
                """
            )
            conn.commit()

    def emit(
        self,
        *,
        transfer_id: str,
        filename: str,
        event_type: str,
        message: str,
        dedup_key: str | None = None,
        verified: bool = False,
    ) -> dict[str, Any] | None:
        """Persist a single deduplicated event.

        Returns the created event dict, or ``None`` if an event with the same
        ``dedup_key`` was already recorded. Raises ``ValueError`` if
        ``event_type == 'completed'`` without ``verified=True``.
        """
        et = event_type.strip().lower()
        if et not in VALID_EVENT_TYPES:
            raise ValueError(f"Unsupported activity event_type: {event_type!r}")
        if et == "completed" and not verified:
            raise ValueError("Cannot emit 'completed' event before SHA-256 verification succeeds.")

        safe_msg = redact_secrets(str(message).strip())[:500]
        key = dedup_key or f"{transfer_id}:{et}"
        event_id = f"ev-{uuid.uuid4().hex[:10]}"
        now = utc_now_iso()

        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO activity_events (
                    event_id, schema_version, transfer_id, filename,
                    event_type, message, dedup_key, verified, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    ACTIVITY_SCHEMA_VERSION,
                    transfer_id,
                    filename,
                    et,
                    safe_msg,
                    key,
                    1 if verified else 0,
                    now,
                ),
            )
            conn.commit()
            if cur.rowcount == 0:
                return None

        return {
            "event_id": event_id,
            "schema_version": ACTIVITY_SCHEMA_VERSION,
            "transfer_id": transfer_id,
            "filename": filename,
            "event_type": et,
            "message": safe_msg,
            "dedup_key": key,
            "verified": bool(verified),
            "created_at": now,
        }

    def list_events(
        self,
        *,
        transfer_id: str | None = None,
        search: str = "",
        event_type: str = "",
        date_range: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return newest-first activity events with optional search and filters."""
        lim = max(1, min(int(limit), 200))
        clauses: list[str] = []
        params: list[Any] = []
        if transfer_id and transfer_id.strip():
            clauses.append("transfer_id = ?")
            params.append(transfer_id.strip())
        if search and search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(filename LIKE ? OR message LIKE ? OR transfer_id LIKE ?)")
            params.extend([like, like, like])
        et = str(event_type or "").strip().lower()
        if et == "errors":
            clauses.append("event_type = 'failed'")
        elif et == "outcomes":
            clauses.append("event_type IN ('completed', 'failed')")
        elif et in VALID_EVENT_TYPES:
            clauses.append("event_type = ?")
            params.append(et)
        lower_19, upper_19, upper_exclusive = _activity_date_bounds(date_range)
        if lower_19 is not None:
            clauses.append("substr(created_at, 1, 19) >= ?")
            params.append(lower_19)
        if upper_19 is not None:
            op = "<" if upper_exclusive else "<="
            clauses.append(f"substr(created_at, 1, 19) {op} ?")
            params.append(upper_19)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(lim)
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"""
                SELECT * FROM activity_events
                {where_sql}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["verified"] = bool(d["verified"])
                out.append(d)
            return out

    def summary_counts(self) -> dict[str, int]:
        """Return total and per-event-type counts across all recorded activity."""
        counts = {et: 0 for et in sorted(VALID_EVENT_TYPES)}
        total = 0
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            for row in conn.execute(
                "SELECT event_type, COUNT(*) FROM activity_events GROUP BY event_type"
            ).fetchall():
                key = str(row[0])
                cnt = int(row[1])
                total += cnt
                if key in counts:
                    counts[key] = cnt
        counts["total"] = total
        return counts
