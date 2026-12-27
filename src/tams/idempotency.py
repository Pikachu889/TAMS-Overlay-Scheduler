"""Idempotent chunk-upload operation IDs and relay receipt store (Item 5).

Provides:
  - Deterministic ``compute_upload_operation_id()`` bound to transfer ID, chunk
    index, replica index, destination key, expected SHA-256 digest, byte count,
    and optional replacement nonce.
  - Thread-safe SQLite-backed ``RelayReceiptStore`` with singleflight
    coordination so concurrent identical requests wait for the leader instead of
    dispatching duplicate upstream writes.
  - Replay across Python relay restarts when configured with an on-disk SQLite
    ``db_path``. Any row left ``in_flight`` across a crash is downgraded to
    ``uncertain`` on startup so it is honestly reconciled or surfaced rather
    than silently overwritten.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from tams.manifest import utc_now_iso

HEADER_OPERATION_ID = "X-TAMS-Operation-Id"
HEADER_CONTENT_SHA256 = "X-TAMS-Content-Sha256"
HEADER_REPLICA_INDEX = "X-TAMS-Replica-Index"


def compute_upload_operation_id(
    *,
    transfer_id: str,
    chunk_id: int,
    replica_index: int,
    destination_key: str,
    sha256: str,
    size_bytes: int,
    replacement_nonce: str = "",
) -> str:
    """Return a deterministic logical placement operation ID (``op-<32 hex>``).

    Reused across retries of the same logical placement to the same destination.
    Produces a distinct ID for separate replicas, intentional replacements,
    different destinations, or changed chunk content.
    """
    payload = json.dumps(
        {
            "transfer_id": str(transfer_id).strip(),
            "chunk_id": int(chunk_id),
            "replica_index": int(replica_index),
            "destination": str(destination_key).strip().lower(),
            "sha256": str(sha256 or "").strip().lower(),
            "size_bytes": int(size_bytes),
            "replacement_nonce": str(replacement_nonce or "").strip(),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return f"op-{hashlib.sha256(payload).hexdigest()[:32]}"


class RelayReceiptStore:
    """Durable (when ``db_path`` is set) idempotency & singleflight store."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.durable = db_path is not None
        self.db_path = Path(db_path) if db_path is not None else None
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        if self.db_path is not None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        else:
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS upload_receipts (
                    operation_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    alias TEXT NOT NULL,
                    chunk_id INTEGER NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    remote_ref_json TEXT,
                    error_code TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            # Downgrade any crashed in-flight writes to uncertain on startup.
            self._conn.execute(
                "UPDATE upload_receipts SET status = 'uncertain', updated_at = ? WHERE status = 'in_flight'",
                (utc_now_iso(),),
            )
            self._conn.commit()
        self._active_ops: set[str] = set()

    def close(self) -> None:
        with self._lock:
            with contextlib.suppress(Exception):
                self._conn.close()

    @staticmethod
    def _matches(
        row: sqlite3.Row,
        *,
        provider: str,
        alias: str,
        chunk_id: int,
        size_bytes: int,
        sha256: str,
    ) -> bool:
        return (
            str(row["provider"]).lower() == provider.lower()
            and str(row["alias"]) == alias
            and int(row["chunk_id"]) == int(chunk_id)
            and int(row["size_bytes"]) == int(size_bytes)
            and str(row["sha256"]).lower() == sha256.lower()
        )

    def begin(
        self,
        operation_id: str,
        *,
        provider: str,
        alias: str,
        chunk_id: int,
        size_bytes: int,
        sha256: str,
        wait_timeout_s: float = 30.0,
    ) -> tuple[str, dict[str, Any] | None]:
        """Coordinate a single upstream write per ``operation_id``.

        Returns ``(action, payload)`` where ``action`` is one of:
          - ``"execute"``: caller owns the singleflight slot and must call
            ``commit()``, ``mark_uncertain()``, or ``abort()``.
          - ``"replay"``: already committed; ``payload`` is the ``remote_ref`` dict.
          - ``"conflict"``: same ``operation_id`` reused with different
            destination/chunk/size/digest.
          - ``"uncertain"``: previous dispatch ended without reliable outcome
            (caller may reconcile with provider or report ``uncertain_write``).
        """
        prov = provider.strip().lower()
        sha_l = sha256.strip().lower()
        with self._cond:
            while True:
                row = self._conn.execute(
                    "SELECT * FROM upload_receipts WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
                if row is not None:
                    if not self._matches(
                        row,
                        provider=prov,
                        alias=alias,
                        chunk_id=chunk_id,
                        size_bytes=size_bytes,
                        sha256=sha_l,
                    ):
                        return "conflict", {
                            "error": (
                                "operation_id is already bound to a different "
                                "destination, chunk, size, or SHA-256 digest."
                            )
                        }
                    st = str(row["status"])
                    if st == "committed" and row["remote_ref_json"]:
                        return "replay", json.loads(str(row["remote_ref_json"]))
                    if st == "uncertain":
                        return "uncertain", {"error_code": row["error_code"]}
                    if operation_id in self._active_ops:
                        if not self._cond.wait(timeout=wait_timeout_s):
                            return "uncertain", {"error_code": "singleflight_timeout"}
                        continue
                    # Row existed as in_flight with no active leader (recover safely).
                    return "uncertain", {"error_code": "orphaned_in_flight"}

                now = utc_now_iso()
                self._conn.execute(
                    """
                    INSERT INTO upload_receipts (
                        operation_id, provider, alias, chunk_id, size_bytes,
                        sha256, status, remote_ref_json, error_code, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'in_flight', NULL, NULL, ?)
                    """,
                    (operation_id, prov, alias, int(chunk_id), int(size_bytes), sha_l, now),
                )
                self._conn.commit()
                self._active_ops.add(operation_id)
                return "execute", None

    def commit(self, operation_id: str, remote_ref_dict: dict[str, Any]) -> None:
        with self._cond:
            self._conn.execute(
                """
                UPDATE upload_receipts
                SET status = 'committed', remote_ref_json = ?, error_code = NULL, updated_at = ?
                WHERE operation_id = ?
                """,
                (json.dumps(remote_ref_dict, sort_keys=True), utc_now_iso(), operation_id),
            )
            self._conn.commit()
            self._active_ops.discard(operation_id)
            self._cond.notify_all()

    def mark_uncertain(self, operation_id: str, error_code: str = "uncertain_write") -> None:
        with self._cond:
            self._conn.execute(
                """
                UPDATE upload_receipts
                SET status = 'uncertain', error_code = ?, updated_at = ?
                WHERE operation_id = ?
                """,
                (str(error_code or "uncertain_write"), utc_now_iso(), operation_id),
            )
            self._conn.commit()
            self._active_ops.discard(operation_id)
            self._cond.notify_all()

    def abort(self, operation_id: str) -> None:
        """Clear an uncommitted pre-dispatch or explicitly rejected attempt."""
        with self._cond:
            self._conn.execute(
                "DELETE FROM upload_receipts WHERE operation_id = ? AND status = 'in_flight'",
                (operation_id,),
            )
            self._conn.commit()
            self._active_ops.discard(operation_id)
            self._cond.notify_all()

    def get(self, operation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM upload_receipts WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if row is None:
                return None
            out = dict(row)
            if out.get("remote_ref_json"):
                out["remote_ref"] = json.loads(str(out.pop("remote_ref_json")))
            else:
                out.pop("remote_ref_json", None)
            return out
