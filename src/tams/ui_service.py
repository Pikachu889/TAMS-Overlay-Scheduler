"""Minimal local Python service and SQLite catalog for the TAMS Phase 6 UI.

Zero new external dependencies (uses Python stdlib ``http.server``, ``sqlite3``,
``threading``, ``asyncio`` + existing ``src/tams`` modules).

Never exposes tokens, webhook URLs, S3 keys, or raw file contents via any API
endpoint, log line, or persisted history record.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from tams import APP_NAME, RELEASE_DATE, __version__
from tams.adapters import (
    CloudflareR2Adapter,
    DiscordWebhookAdapter,
    RelayProviderAdapter,
    TelegramBotAdapter,
    client_device_label,
    fetch_relay_admin_activity,
    fetch_relay_destinations,
    load_bundled_default_relay_url,
    relay_admin_login,
    report_relay_upload_metadata,
    validate_relay_url,
)
from tams.activity import ActivityStore
from tams.admin_auth import (
    ADMIN_SESSION_COOKIE,
    ENV_HOST,
    GUEST_RECORD_KEYS,
    GUEST_UPLOAD_RECORD_KEYS,
    AdminAuthManager,
    GuestActivityStore,
    GuestUploadLogStore,
    _DEFAULT_GEOIP_CACHE,
    _parse_ip,
    derive_coarse_location,
    extract_client_ip,
    extract_file_extension,
    extract_session_cookie,
    geoip_lookup_enabled,
    load_admin_env_file,
    parse_device_name,
    resolve_guest_ip_and_location,
    resolve_loopback_ip_enabled,
    sanitize_upload_filename,
    trust_proxy_headers_enabled,
    warm_self_geoip_async,
)
from tams.availability_monitor import (
    DEFAULT_MANUAL_MAX_CHUNKS,
    DEFAULT_MAX_CHUNKS_PER_RUN,
    DEFAULT_MAX_FILES_PER_RUN,
    DEFAULT_STALE_AFTER_MINUTES,
    METADATA_CHECK_NOTE,
    AvailabilityMonitorScheduler,
    ProviderRateGuard,
    format_monitor_status,
    is_check_stale,
    probe_manifest_availability,
)
from tams.backup import (
    export_catalog_backup,
    restore_catalog_backup,
    validate_catalog_backup,
)
from tams.batch_queue import BatchQueueStore, _compute_total_chunks
from tams.chunk_map import build_chunk_map, build_missing_manifest_chunk_map
from tams.dashboard import export_records_csv, filter_records, load_saved_evaluation_data
from tams.demo_workspace import export_markdown_report, setup_demo_workspace
from tams.desktop import (
    default_user_downloads_dir,
    desktop_capabilities,
    list_folder_shortcuts,
    open_folder_in_file_manager,
    resolve_managed_folder,
    send_native_notification,
)
from tams.diagnostics import (
    build_diagnostic_report,
    build_release_info,
    format_diagnostic_text,
)
from tams.contracts import (
    DestinationRef,
    ProviderCapabilities,
    ProviderOperation,
    ProviderResult,
    RemoteObjectRef,
)
from tams.local_store import (
    TransferCancelledError,
    load_manifest,
    reassemble_file_streaming,
    save_manifest_atomic,
    split_file_streaming,
    verify_reassembled_file,
)
from tams.manifest import TransferManifest, TransferState, utc_now_iso
from tams.session_recovery import (
    cleanup_incomplete_writes,
    normalize_manifest_for_resume,
    validate_recovery_state,
)
from tams.multipath_scheduler import (
    RouteDescriptor,
    schedule_download_multipath,
    schedule_upload_multipath,
)
from tams.network_visualizer import (
    build_live_telemetry_snapshot,
    build_simulated_comparison_trace,
    list_visualizer_scenarios,
)
from tams.transfer_planner import build_transfer_plan
from tams.previews import (
    classify_file,
    inspect_archive_metadata,
    is_safe_preview_path,
    parse_byte_range,
    read_text_preview,
)
from tams.runtime_paths import asset_path, bundle_root, is_frozen
from tams.replication import analyze_manifest_diversity, normalize_replication_policy
from tams.fair_scheduler import FairFileTask, FairMultiFileScheduler
from tams.security import redact_secrets, resolve_safe_child, sanitize_filename
from tams.settings import SettingsStore, default_settings, provider_chunk_choices
from tams.storage_manager import execute_cleanup, preview_cleanup, scan_storage
from tams.tracing import TraceStore

ROOT_DIR = bundle_root()
UI_HTML_PATH = asset_path("ui_static.html")
UI_SHARED_JS_PATH = asset_path("ui_shared.js")
UI_THEME_CSS_PATH = asset_path("ui_theme.css")
LOCALES_PATH = asset_path("locales.json")
ASSETS_DIR = asset_path("assets")
DEFAULT_DB_PATH = ROOT_DIR / "tams_ui_history.db"
DEFAULT_WORK_DIR = ROOT_DIR / "tams_ui_runs"


class LocalMockAdapter:
    """Zero-credential mock adapter (in-memory by default, optional disk store)."""

    def __init__(
        self,
        provider: str = "mock",
        max_chunk_bytes: int = 16 * 1024 * 1024,
        store_dir: Path | None = None,
    ) -> None:
        self.provider = provider
        self._max_chunk_bytes = max_chunk_bytes
        self._blobs: dict[str, bytes] = {}
        self._store_dir = store_dir
        if self._store_dir is not None:
            self._store_dir.mkdir(parents=True, exist_ok=True)

    def _blob_path(self, remote_id: str) -> Path | None:
        if self._store_dir is None:
            return None
        return self._store_dir / f"{sanitize_filename(remote_id)}.bin"

    def _read_blob(self, remote_id: str) -> bytes | None:
        blob = self._blobs.get(remote_id)
        if blob is not None:
            return blob
        bp = self._blob_path(remote_id)
        if bp is not None and bp.is_file():
            data = bp.read_bytes()
            self._blobs[remote_id] = data
            return data
        return None

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=True,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self._max_chunk_bytes,
            notes="In-process mock provider (no network traffic).",
        )

    async def upload(
        self,
        destination: DestinationRef,
        chunk_id: int,
        data: bytes,
        *,
        filename: str | None = None,
        transfer_id: str | None = None,
    ) -> ProviderResult[RemoteObjectRef]:
        t0 = time.time()
        await asyncio.sleep(0.03)
        tid_part = f"{sanitize_filename(transfer_id)}-" if transfer_id else ""
        rid = f"{tid_part}{destination.alias}-{chunk_id}-{uuid.uuid4().hex[:6]}"
        self._blobs[rid] = data
        bp = self._blob_path(rid)
        if bp is not None:
            bp.write_bytes(data)
        t1 = time.time()
        ref = RemoteObjectRef(
            provider=self.provider,
            destination_alias=destination.alias,
            remote_id=rid,
            size_bytes=len(data),
            checksum_sha256=hashlib.sha256(data).hexdigest(),
        )
        return ProviderResult(ProviderOperation.UPLOAD, destination, True, t0, t1, (t1 - t0) * 1000.0, value=ref, bytes_transferred=len(data), status_code=200)

    async def lookup(self, destination: DestinationRef, remote_id: str) -> ProviderResult[RemoteObjectRef]:
        now = time.time()
        blob = self._read_blob(remote_id)
        if blob is None:
            return ProviderResult(ProviderOperation.LOOKUP, destination, False, now, now, 0.0, status_code=404)
        return ProviderResult(ProviderOperation.LOOKUP, destination, True, now, now, 0.0, value=RemoteObjectRef(self.provider, destination.alias, remote_id, size_bytes=len(blob)), status_code=200)

    async def list_objects(self, destination: DestinationRef, *, limit: int = 100, cursor: str | None = None) -> ProviderResult[list[RemoteObjectRef]]:
        now = time.time()
        return ProviderResult(ProviderOperation.LIST, destination, True, now, now, 0.0, value=[], status_code=200)

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        t0 = time.time()
        await asyncio.sleep(0.02)
        dest = DestinationRef(self.provider, remote_ref.destination_alias)
        blob = self._read_blob(remote_ref.remote_id)
        t1 = time.time()
        if blob is None:
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, t0, t1, (t1 - t0) * 1000.0, status_code=404)
        return ProviderResult(ProviderOperation.DOWNLOAD, dest, True, t0, t1, (t1 - t0) * 1000.0, value=blob, bytes_transferred=len(blob), status_code=200)

    async def delete(self, remote_ref: RemoteObjectRef) -> ProviderResult[bool]:
        self._blobs.pop(remote_ref.remote_id, None)
        bp = self._blob_path(remote_ref.remote_id)
        if bp is not None:
            bp.unlink(missing_ok=True)
        now = time.time()
        return ProviderResult(ProviderOperation.DELETE, DestinationRef(self.provider, remote_ref.destination_alias), True, now, now, 0.0, value=True, status_code=204)


class HistoryStore:
    """SQLite-backed transfer library catalog with safe migrations (zero secrets)."""

    _SORT_SQL: dict[str, str] = {
        "newest": "updated_at DESC",
        "oldest": "updated_at ASC",
        "name_asc": "filename COLLATE NOCASE ASC",
        "name_desc": "filename COLLATE NOCASE DESC",
        "size_desc": "size_bytes DESC",
        "size_asc": "size_bytes ASC",
        "recent": "COALESCE(last_retrieved_at, updated_at) DESC",
    }

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS transfers (
                    transfer_id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    chunk_size_bytes INTEGER NOT NULL,
                    chunk_count INTEGER NOT NULL,
                    policy TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    state TEXT NOT NULL,
                    bytes_uploaded INTEGER NOT NULL DEFAULT 0,
                    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
                    bytes_verified INTEGER NOT NULL DEFAULT 0,
                    whole_file_sha256 TEXT,
                    output_path TEXT,
                    manifest_path TEXT,
                    error TEXT,
                    category TEXT NOT NULL DEFAULT '',
                    availability_state TEXT NOT NULL DEFAULT 'unknown',
                    availability_checked_at TEXT,
                    availability_summary_json TEXT,
                    upload_duration_s REAL,
                    upload_throughput_bps REAL,
                    source_path TEXT,
                    destinations_json TEXT,
                    replication_factor INTEGER NOT NULL DEFAULT 1,
                    verify_round_trip INTEGER NOT NULL DEFAULT 0,
                    operation_kind TEXT NOT NULL DEFAULT 'upload',
                    recovery_dismissed INTEGER NOT NULL DEFAULT 0,
                    last_retrieved_at TEXT,
                    is_favorite INTEGER NOT NULL DEFAULT 0,
                    collection_id TEXT,
                    deleted_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS chunk_availability (
                    transfer_id TEXT NOT NULL,
                    chunk_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT '',
                    destination_alias TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    error_code TEXT NOT NULL DEFAULT '',
                    checked_at TEXT NOT NULL,
                    PRIMARY KEY (transfer_id, chunk_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS collections (
                    collection_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    parent_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            # Non-destructive migrations for pre-Phase 11 / 22 / 41 / 47 / 55 / 66 databases
            cols = {row[1] for row in conn.execute("PRAGMA table_info(transfers)").fetchall()}
            if "category" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN category TEXT NOT NULL DEFAULT ''")
            if "availability_state" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN availability_state TEXT NOT NULL DEFAULT 'unknown'")
            if "availability_checked_at" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN availability_checked_at TEXT")
            if "availability_summary_json" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN availability_summary_json TEXT")
            if "upload_duration_s" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN upload_duration_s REAL")
            if "upload_throughput_bps" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN upload_throughput_bps REAL")
            if "source_path" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN source_path TEXT")
            if "destinations_json" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN destinations_json TEXT")
            if "replication_factor" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN replication_factor INTEGER NOT NULL DEFAULT 1")
            if "verify_round_trip" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN verify_round_trip INTEGER NOT NULL DEFAULT 0")
            if "operation_kind" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN operation_kind TEXT NOT NULL DEFAULT 'upload'")
            if "recovery_dismissed" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN recovery_dismissed INTEGER NOT NULL DEFAULT 0")
            if "last_retrieved_at" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN last_retrieved_at TEXT")
            if "is_favorite" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN is_favorite INTEGER NOT NULL DEFAULT 0")
            if "collection_id" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN collection_id TEXT")
            if "deleted_at" not in cols:
                conn.execute("ALTER TABLE transfers ADD COLUMN deleted_at TEXT")
            conn.commit()

    def upsert(self, record: dict[str, Any]) -> None:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO transfers (
                    transfer_id, filename, size_bytes, chunk_size_bytes, chunk_count,
                    policy, mode, state, bytes_uploaded, bytes_downloaded, bytes_verified,
                    whole_file_sha256, output_path, manifest_path, error, category,
                    upload_duration_s, upload_throughput_bps, source_path, destinations_json,
                    replication_factor, verify_round_trip, operation_kind, recovery_dismissed,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(transfer_id) DO UPDATE SET
                    state=excluded.state,
                    bytes_uploaded=excluded.bytes_uploaded,
                    bytes_downloaded=excluded.bytes_downloaded,
                    bytes_verified=excluded.bytes_verified,
                    whole_file_sha256=excluded.whole_file_sha256,
                    output_path=excluded.output_path,
                    manifest_path=excluded.manifest_path,
                    error=excluded.error,
                    category=CASE WHEN excluded.category != '' THEN excluded.category ELSE transfers.category END,
                    upload_duration_s=COALESCE(excluded.upload_duration_s, transfers.upload_duration_s),
                    upload_throughput_bps=COALESCE(excluded.upload_throughput_bps, transfers.upload_throughput_bps),
                    source_path=COALESCE(excluded.source_path, transfers.source_path),
                    destinations_json=COALESCE(excluded.destinations_json, transfers.destinations_json),
                    replication_factor=COALESCE(excluded.replication_factor, transfers.replication_factor),
                    verify_round_trip=COALESCE(excluded.verify_round_trip, transfers.verify_round_trip),
                    operation_kind=COALESCE(excluded.operation_kind, transfers.operation_kind),
                    recovery_dismissed=excluded.recovery_dismissed,
                    updated_at=excluded.updated_at
                """,
                (
                    record["transfer_id"],
                    record["filename"],
                    record["size_bytes"],
                    record["chunk_size_bytes"],
                    record["chunk_count"],
                    record["policy"],
                    record["mode"],
                    record["state"],
                    record.get("bytes_uploaded", 0),
                    record.get("bytes_downloaded", 0),
                    record.get("bytes_verified", 0),
                    record.get("whole_file_sha256"),
                    record.get("output_path"),
                    record.get("manifest_path"),
                    record.get("error"),
                    record.get("category", ""),
                    record.get("upload_duration_s"),
                    record.get("upload_throughput_bps"),
                    record.get("source_path"),
                    record.get("destinations_json"),
                    int(record["replication_factor"]) if record.get("replication_factor") is not None else 1,
                    int(bool(record["verify_round_trip"])) if record.get("verify_round_trip") is not None else 0,
                    record.get("operation_kind") or "upload",
                    int(bool(record.get("recovery_dismissed", False))),
                    record["created_at"],
                    record["updated_at"],
                ),
            )
            conn.commit()

    def list_recent(self, limit: int = 30) -> list[dict[str, Any]]:
        return self.query(limit=limit)

    def mark_in_progress_interrupted(self) -> int:
        """Downgrade any non-deleted in-progress transfers left behind after a restart."""
        now = utc_now_iso()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            cur = conn.execute(
                """
                UPDATE transfers
                SET state = 'interrupted',
                    error = COALESCE(error, 'Interrupted by application restart — ready for recovery.'),
                    recovery_dismissed = 0,
                    updated_at = ?
                WHERE deleted_at IS NULL
                  AND state IN ('created', 'splitting', 'uploading', 'downloading', 'verifying')
                """,
                (now,),
            )
            conn.commit()
            return int(cur.rowcount)

    def list_unfinished_transfers(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT * FROM transfers
                WHERE deleted_at IS NULL
                  AND recovery_dismissed = 0
                  AND state IN ('created', 'splitting', 'uploading', 'downloading', 'verifying', 'paused', 'interrupted')
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 500)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def set_recovery_dismissed(
        self,
        transfer_id: str,
        dismissed: bool,
        *,
        new_state: str | None = None,
        error: str | None = None,
    ) -> bool:
        updates = ["recovery_dismissed = ?", "updated_at = ?"]
        params: list[Any] = [1 if dismissed else 0, utc_now_iso()]
        if new_state is not None:
            updates.append("state = ?")
            params.append(new_state)
        if error is not None:
            updates.append("error = ?")
            params.append(redact_secrets(error))
        params.append(transfer_id.strip())
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            cur = conn.execute(
                f"UPDATE transfers SET {', '.join(updates)} WHERE transfer_id = ?",
                tuple(params),
            )
            conn.commit()
            return cur.rowcount > 0

    def set_operation_kind(self, transfer_id: str, operation_kind: str, *, state: str | None = None) -> bool:
        updates = ["operation_kind = ?", "updated_at = ?"]
        params: list[Any] = [operation_kind, utc_now_iso()]
        if state is not None:
            updates.append("state = ?")
            params.append(state)
        params.append(transfer_id.strip())
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            cur = conn.execute(
                f"UPDATE transfers SET {', '.join(updates)} WHERE transfer_id = ?",
                tuple(params),
            )
            conn.commit()
            return cur.rowcount > 0

    def query(
        self,
        *,
        search: str = "",
        state: str = "",
        category: str = "",
        collection_id: str = "",
        date_range: str = "",
        date_from: str = "",
        date_to: str = "",
        size_range: str = "",
        min_size: int | None = None,
        max_size: int | None = None,
        favorites_only: bool = False,
        recent_only: bool = False,
        include_deleted: bool = False,
        only_deleted: bool = False,
        sort: str = "newest",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if only_deleted:
            clauses.append("(deleted_at IS NOT NULL AND deleted_at != '')")
        elif not include_deleted:
            clauses.append("(deleted_at IS NULL OR deleted_at = '')")
        if search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(filename LIKE ? OR transfer_id LIKE ?)")
            params.extend([like, like])
        if state.strip():
            clauses.append("state = ?")
            params.append(state.strip())
        if category.strip():
            clauses.append("category = ? COLLATE NOCASE")
            params.append(category.strip())
        cid_clean = collection_id.strip()
        if cid_clean == "__unfiled__":
            clauses.append("(collection_id IS NULL OR collection_id = '')")
        elif cid_clean:
            clauses.append("collection_id = ?")
            params.append(cid_clean)
        lower_19, upper_19, upper_exclusive = _date_range_bounds(date_range, date_from, date_to)
        if lower_19 is not None:
            clauses.append("substr(COALESCE(last_retrieved_at, updated_at, created_at), 1, 19) >= ?")
            params.append(lower_19)
        if upper_19 is not None:
            op = "<" if upper_exclusive else "<="
            clauses.append(f"substr(COALESCE(last_retrieved_at, updated_at, created_at), 1, 19) {op} ?")
            params.append(upper_19)
        size_bounds = _SIZE_RANGE_BOUNDS.get(size_range.strip().lower())
        if size_bounds is not None:
            low_b, high_b = size_bounds
            if low_b is not None:
                clauses.append("size_bytes >= ?")
                params.append(low_b)
            if high_b is not None:
                clauses.append("size_bytes < ?")
                params.append(high_b)
        if min_size is not None:
            clauses.append("size_bytes >= ?")
            params.append(max(0, int(min_size)))
        if max_size is not None:
            clauses.append("size_bytes <= ?")
            params.append(max(0, int(max_size)))
        if favorites_only:
            clauses.append("is_favorite = 1")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        if only_deleted and sort == "newest":
            order_sql = "deleted_at DESC, updated_at DESC"
        elif recent_only and sort in ("newest", "recent"):
            order_sql = self._SORT_SQL["recent"]
        else:
            order_sql = self._SORT_SQL.get(sort, self._SORT_SQL["newest"])
        effective_limit = min(limit, 20) if recent_only else limit
        params.append(max(1, min(effective_limit, 500)))
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"SELECT * FROM transfers {where_sql} ORDER BY {order_sql} LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def get_by_id(self, transfer_id: str) -> dict[str, Any] | None:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM transfers WHERE transfer_id = ?", (transfer_id,)).fetchone()
            return dict(row) if row is not None else None

    def set_availability(
        self,
        transfer_id: str,
        state: str,
        *,
        last_retrieved_at: str | None = None,
        checked_at: str | None = None,
        summary_json: str | None = None,
    ) -> bool:
        if state not in ("available", "partially_available", "unavailable", "unknown"):
            raise ValueError(f"Invalid availability state: {state!r}")
        updates = ["availability_state = ?", "updated_at = ?"]
        params: list[Any] = [state, utc_now_iso()]
        if last_retrieved_at is not None:
            updates.append("last_retrieved_at = ?")
            params.append(last_retrieved_at)
        if checked_at is not None:
            updates.append("availability_checked_at = ?")
            params.append(checked_at)
        if summary_json is not None:
            updates.append("availability_summary_json = ?")
            params.append(summary_json)
        params.append(transfer_id)
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            cur = conn.execute(
                f"UPDATE transfers SET {', '.join(updates)} WHERE transfer_id = ?",
                tuple(params),
            )
            conn.commit()
            return cur.rowcount > 0

    def save_chunk_availability(self, transfer_id: str, chunk_rows: list[dict[str, Any]]) -> None:
        tid = transfer_id.strip()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("DELETE FROM chunk_availability WHERE transfer_id = ?", (tid,))
            conn.executemany(
                """
                INSERT INTO chunk_availability (
                    transfer_id, chunk_id, status, provider, destination_alias,
                    message, error_code, checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        tid,
                        int(row.get("chunk_id", 0)),
                        str(row.get("status") or "not_checked"),
                        str(row.get("provider") or ""),
                        str(row.get("destination_alias") or ""),
                        redact_secrets(str(row.get("message") or ""))[:300],
                        str(row.get("error_code") or "")[:64],
                        str(row.get("checked_at") or utc_now_iso()),
                    )
                    for row in chunk_rows
                ],
            )
            conn.commit()

    def get_chunk_availability(self, transfer_id: str) -> dict[int, dict[str, Any]]:
        tid = transfer_id.strip()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM chunk_availability WHERE transfer_id = ? ORDER BY chunk_id ASC",
                (tid,),
            ).fetchall()
            return {int(r["chunk_id"]): dict(r) for r in rows}

    def set_category(self, transfer_id: str, category: str) -> bool:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            cur = conn.execute(
                "UPDATE transfers SET category = ?, updated_at = ? WHERE transfer_id = ?",
                (category.strip()[:64], utc_now_iso(), transfer_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def set_favorite(self, transfer_id: str, is_favorite: bool) -> bool:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            cur = conn.execute(
                "UPDATE transfers SET is_favorite = ? WHERE transfer_id = ?",
                (1 if is_favorite else 0, transfer_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def _enrich_collections(
        self,
        raw_rows: list[dict[str, Any]],
        direct_counts: dict[str, int],
    ) -> list[dict[str, Any]]:
        by_id: dict[str, dict[str, Any]] = {r["collection_id"]: dict(r) for r in raw_rows}
        children: dict[str | None, list[dict[str, Any]]] = {}
        for r in by_id.values():
            pid = r.get("parent_id")
            if pid and pid not in by_id:
                pid = None
                r["parent_id"] = None
            children.setdefault(pid, []).append(r)
        for group in children.values():
            group.sort(key=lambda x: str(x.get("name", "")).lower())

        ordered: list[dict[str, Any]] = []
        visited: set[str] = set()

        def walk(parent_id: str | None, ancestors: list[dict[str, str]]) -> int:
            subtotal = 0
            for item in children.get(parent_id, []):
                cid = item["collection_id"]
                if cid in visited:
                    continue
                visited.add(cid)
                path = [*ancestors, {"collection_id": cid, "name": item["name"]}]
                item["depth"] = len(ancestors)
                item["path"] = path
                item["path_label"] = " / ".join(p["name"] for p in path)
                direct = int(direct_counts.get(cid, 0))
                item["file_count"] = direct
                ordered.append(item)
                child_total = walk(cid, path)
                item["total_file_count"] = direct + child_total
                subtotal += item["total_file_count"]
            return subtotal

        walk(None, [])
        # Guard against any disconnected cycle created externally
        for cid, item in by_id.items():
            if cid not in visited:
                visited.add(cid)
                item["depth"] = 0
                item["path"] = [{"collection_id": cid, "name": item["name"]}]
                item["path_label"] = item["name"]
                direct = int(direct_counts.get(cid, 0))
                item["file_count"] = direct
                item["total_file_count"] = direct
                ordered.append(item)
        return ordered

    def list_collections(self) -> list[dict[str, Any]]:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM collections ORDER BY name COLLATE NOCASE ASC"
                ).fetchall()
            ]
            counts = {
                str(r[0]): int(r[1])
                for r in conn.execute(
                    "SELECT collection_id, COUNT(*) FROM transfers "
                    "WHERE collection_id IS NOT NULL AND collection_id != '' "
                    "AND (deleted_at IS NULL OR deleted_at = '') "
                    "GROUP BY collection_id"
                ).fetchall()
            }
        return self._enrich_collections(rows, counts)

    def get_collection(self, collection_id: str) -> dict[str, Any] | None:
        cid = collection_id.strip()
        if not cid:
            return None
        for col in self.list_collections():
            if col["collection_id"] == cid:
                return col
        return None

    def count_collection_overview(self) -> tuple[int, int]:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM transfers WHERE deleted_at IS NULL OR deleted_at = ''"
                ).fetchone()[0]
            )
            unfiled = int(
                conn.execute(
                    "SELECT COUNT(*) FROM transfers "
                    "WHERE (collection_id IS NULL OR collection_id = '') "
                    "AND (deleted_at IS NULL OR deleted_at = '')"
                ).fetchone()[0]
            )
        return total, unfiled

    def count_trash(self) -> int:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM transfers WHERE deleted_at IS NOT NULL AND deleted_at != ''"
                ).fetchone()[0]
            )

    def soft_delete(self, transfer_id: str) -> dict[str, Any]:
        tid = transfer_id.strip()
        now = utc_now_iso()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM transfers WHERE transfer_id = ?", (tid,)).fetchone()
            if row is None:
                raise LookupError("Transfer not found.")
            if not row["deleted_at"]:
                conn.execute(
                    "UPDATE transfers SET deleted_at = ? WHERE transfer_id = ?", (now, tid)
                )
                conn.commit()
            updated = conn.execute("SELECT * FROM transfers WHERE transfer_id = ?", (tid,)).fetchone()
            assert updated is not None
            return dict(updated)

    def restore(self, transfer_id: str) -> dict[str, Any]:
        tid = transfer_id.strip()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM transfers WHERE transfer_id = ?", (tid,)).fetchone()
            if row is None:
                raise LookupError("Transfer not found.")
            cid = row["collection_id"]
            if cid:
                col_ok = conn.execute(
                    "SELECT 1 FROM collections WHERE collection_id = ?", (cid,)
                ).fetchone()
                if col_ok is None:
                    cid = None
            conn.execute(
                "UPDATE transfers SET deleted_at = NULL, collection_id = ? WHERE transfer_id = ?",
                (cid, tid),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM transfers WHERE transfer_id = ?", (tid,)).fetchone()
            assert updated is not None
            return dict(updated)

    def delete_permanently(self, transfer_id: str) -> dict[str, Any]:
        tid = transfer_id.strip()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM transfers WHERE transfer_id = ?", (tid,)).fetchone()
            if row is None:
                raise LookupError("Transfer not found.")
            if not row["deleted_at"]:
                raise ValueError("Move the file to the Recycle Bin before permanent deletion.")
            data = dict(row)
            conn.execute("DELETE FROM chunk_availability WHERE transfer_id = ?", (tid,))
            conn.execute("DELETE FROM transfers WHERE transfer_id = ?", (tid,))
            conn.commit()
            return data

    def restore_collection_record(
        self,
        *,
        collection_id: str,
        name: str,
        parent_id: str | None,
        created_at: str,
        updated_at: str,
        overwrite: bool = False,
    ) -> bool:
        cid = collection_id.strip()
        clean_name = _validate_collection_name(name)
        pid = (parent_id or "").strip() or None
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            existing = conn.execute(
                "SELECT collection_id FROM collections WHERE collection_id = ?", (cid,)
            ).fetchone()
            if existing is not None:
                if not overwrite:
                    return False
                conn.execute(
                    "UPDATE collections SET name = ?, parent_id = ?, updated_at = ? WHERE collection_id = ?",
                    (clean_name, pid, updated_at, cid),
                )
            else:
                conn.execute(
                    "INSERT INTO collections (collection_id, name, parent_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (cid, clean_name, pid, created_at, updated_at),
                )
            conn.commit()
            return True

    def restore_transfer_record(self, record: dict[str, Any], *, overwrite: bool = False) -> bool:
        tid = str(record["transfer_id"]).strip()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            existing = conn.execute(
                "SELECT transfer_id FROM transfers WHERE transfer_id = ?", (tid,)
            ).fetchone()
            if existing is not None and not overwrite:
                return False
            vals = (
                tid,
                record["filename"],
                int(record["size_bytes"]),
                int(record["chunk_size_bytes"]),
                int(record["chunk_count"]),
                record["policy"],
                record["mode"],
                record["state"],
                int(record.get("bytes_uploaded", 0)),
                int(record.get("bytes_downloaded", 0)),
                int(record.get("bytes_verified", 0)),
                record.get("whole_file_sha256"),
                record.get("output_path"),
                record.get("manifest_path"),
                record.get("error"),
                record.get("category", ""),
                record.get("availability_state", "unknown"),
                record.get("last_retrieved_at"),
                1 if record.get("is_favorite") else 0,
                record.get("collection_id"),
                record.get("deleted_at"),
                record["created_at"],
                record["updated_at"],
            )
            if existing is not None:
                conn.execute(
                    """
                    UPDATE transfers SET
                        filename = ?, size_bytes = ?, chunk_size_bytes = ?, chunk_count = ?,
                        policy = ?, mode = ?, state = ?, bytes_uploaded = ?,
                        bytes_downloaded = ?, bytes_verified = ?, whole_file_sha256 = ?,
                        output_path = ?, manifest_path = ?, error = ?, category = ?,
                        availability_state = ?, last_retrieved_at = ?, is_favorite = ?,
                        collection_id = ?, deleted_at = ?, created_at = ?, updated_at = ?
                    WHERE transfer_id = ?
                    """,
                    (*vals[1:], tid),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO transfers (
                        transfer_id, filename, size_bytes, chunk_size_bytes, chunk_count,
                        policy, mode, state, bytes_uploaded, bytes_downloaded, bytes_verified,
                        whole_file_sha256, output_path, manifest_path, error, category,
                        availability_state, last_retrieved_at, is_favorite,
                        collection_id, deleted_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    vals,
                )
            conn.commit()
            return True

    def create_collection(self, name: str, parent_id: str | None = None) -> dict[str, Any]:
        clean_name = _validate_collection_name(name)
        pid = (parent_id or "").strip() or None
        now = utc_now_iso()
        cid = f"col-{uuid.uuid4().hex[:10]}"
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            if pid is not None:
                parent_row = conn.execute(
                    "SELECT collection_id FROM collections WHERE collection_id = ?", (pid,)
                ).fetchone()
                if parent_row is None:
                    raise ValueError("Parent collection not found.")
                dup = conn.execute(
                    "SELECT 1 FROM collections WHERE parent_id = ? AND name = ? COLLATE NOCASE",
                    (pid, clean_name),
                ).fetchone()
            else:
                dup = conn.execute(
                    "SELECT 1 FROM collections WHERE parent_id IS NULL AND name = ? COLLATE NOCASE",
                    (clean_name,),
                ).fetchone()
            if dup is not None:
                raise FileExistsError(f"A collection named '{clean_name}' already exists here.")
            conn.execute(
                "INSERT INTO collections (collection_id, name, parent_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (cid, clean_name, pid, now, now),
            )
            conn.commit()
        found = self.get_collection(cid)
        assert found is not None
        return found

    def rename_collection(self, collection_id: str, name: str) -> dict[str, Any]:
        cid = collection_id.strip()
        clean_name = _validate_collection_name(name)
        now = utc_now_iso()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(
                "SELECT parent_id FROM collections WHERE collection_id = ?", (cid,)
            ).fetchone()
            if row is None:
                raise LookupError("Collection not found.")
            pid = row[0]
            if pid is not None:
                dup = conn.execute(
                    "SELECT 1 FROM collections WHERE parent_id = ? AND name = ? COLLATE NOCASE AND collection_id != ?",
                    (pid, clean_name, cid),
                ).fetchone()
            else:
                dup = conn.execute(
                    "SELECT 1 FROM collections WHERE parent_id IS NULL AND name = ? COLLATE NOCASE AND collection_id != ?",
                    (clean_name, cid),
                ).fetchone()
            if dup is not None:
                raise FileExistsError(f"A collection named '{clean_name}' already exists here.")
            conn.execute(
                "UPDATE collections SET name = ?, updated_at = ? WHERE collection_id = ?",
                (clean_name, now, cid),
            )
            conn.commit()
        found = self.get_collection(cid)
        assert found is not None
        return found

    def move_collection(self, collection_id: str, parent_id: str | None) -> dict[str, Any]:
        cid = collection_id.strip()
        new_pid = (parent_id or "").strip() or None
        now = utc_now_iso()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute("SELECT collection_id, name, parent_id FROM collections").fetchall()
            meta = {str(r[0]): (str(r[1]), r[2]) for r in rows}
            if cid not in meta:
                raise LookupError("Collection not found.")
            my_name = meta[cid][0]
            if new_pid is not None:
                if new_pid not in meta:
                    raise ValueError("Destination collection not found.")
                cursor: str | None = new_pid
                seen: set[str] = set()
                while cursor is not None and cursor not in seen:
                    if cursor == cid:
                        raise ValueError("Cannot move a collection into itself or one of its subfolders.")
                    seen.add(cursor)
                    cursor = meta.get(cursor, ("", None))[1]
            if new_pid is not None:
                dup = conn.execute(
                    "SELECT 1 FROM collections WHERE parent_id = ? AND name = ? COLLATE NOCASE AND collection_id != ?",
                    (new_pid, my_name, cid),
                ).fetchone()
            else:
                dup = conn.execute(
                    "SELECT 1 FROM collections WHERE parent_id IS NULL AND name = ? COLLATE NOCASE AND collection_id != ?",
                    (my_name, cid),
                ).fetchone()
            if dup is not None:
                raise FileExistsError(f"A collection named '{my_name}' already exists in the destination.")
            conn.execute(
                "UPDATE collections SET parent_id = ?, updated_at = ? WHERE collection_id = ?",
                (new_pid, now, cid),
            )
            conn.commit()
        found = self.get_collection(cid)
        assert found is not None
        return found

    def delete_collection(self, collection_id: str) -> dict[str, Any]:
        cid = collection_id.strip()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(
                "SELECT parent_id FROM collections WHERE collection_id = ?", (cid,)
            ).fetchone()
            if row is None:
                raise LookupError("Collection not found.")
            fallback_pid = row[0]
            moved_subs = conn.execute(
                "UPDATE collections SET parent_id = ?, updated_at = ? WHERE parent_id = ?",
                (fallback_pid, utc_now_iso(), cid),
            ).rowcount
            moved_files = conn.execute(
                "UPDATE transfers SET collection_id = ? WHERE collection_id = ?",
                (fallback_pid, cid),
            ).rowcount
            conn.execute("DELETE FROM collections WHERE collection_id = ?", (cid,))
            conn.commit()
        return {
            "deleted_id": cid,
            "fallback_parent_id": fallback_pid,
            "moved_files": int(moved_files),
            "moved_subcollections": int(moved_subs),
        }

    def set_collection(self, transfer_id: str, collection_id: str | None) -> bool:
        tid = transfer_id.strip()
        cid = (collection_id or "").strip() or None
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            if cid is not None:
                exists = conn.execute(
                    "SELECT 1 FROM collections WHERE collection_id = ?", (cid,)
                ).fetchone()
                if exists is None:
                    raise ValueError("Target collection not found.")
            cur = conn.execute(
                "UPDATE transfers SET collection_id = ? WHERE transfer_id = ?",
                (cid, tid),
            )
            conn.commit()
            return cur.rowcount > 0


_SIZE_RANGE_BOUNDS: dict[str, tuple[int | None, int | None]] = {
    "small": (None, 1_048_576),
    "medium": (1_048_576, 52_428_800),
    "large": (52_428_800, 524_288_000),
    "xlarge": (524_288_000, None),
}
_VALID_FILE_TYPES: frozenset[str] = frozenset(
    {"image", "pdf", "text", "audio", "video", "archive", "other"}
)


def _parse_optional_nonneg_int(raw: str) -> int | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        val = int(text)
    except ValueError:
        return None
    return val if val >= 0 else None


def _parse_iso_date_prefix(raw: str) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return None
    return dt.strftime("%Y-%m-%d")


def _date_range_bounds(
    date_range: str,
    date_from: str = "",
    date_to: str = "",
    *,
    now: datetime | None = None,
) -> tuple[str | None, str | None, bool]:
    ref = now or datetime.now(timezone.utc)
    key = str(date_range or "").strip().lower()
    lower_19: str | None = None
    upper_19: str | None = None
    upper_exclusive = False
    if key == "today":
        lower_19 = ref.strftime("%Y-%m-%dT00:00:00")
    elif key == "7d":
        lower_19 = (ref - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S")
    elif key == "30d":
        lower_19 = (ref - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S")
    elif key == "90d":
        lower_19 = (ref - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%S")
    elif key == "older":
        upper_19 = (ref - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%S")
        upper_exclusive = True
    df = _parse_iso_date_prefix(date_from)
    if df is not None:
        lower_19 = f"{df}T00:00:00"
    dt = _parse_iso_date_prefix(date_to)
    if dt is not None:
        upper_19 = f"{dt}T23:59:59"
        upper_exclusive = False
    return lower_19, upper_19, upper_exclusive


PROVIDER_DELETION_LIMITATIONS: list[dict[str, str]] = [
    {
        "provider": "local",
        "label": "Local Workspace",
        "note": "Removes the catalog entry and files inside tams_ui_runs/. Copies saved to custom folders outside tams_ui_runs/ are untouched.",
    },
    {
        "provider": "discord",
        "label": "Discord",
        "note": "Calls the Discord webhook message delete API for each recorded chunk. Requires original webhook credentials in config.json; revoked webhooks or CDN caches may prevent removal.",
    },
    {
        "provider": "telegram",
        "label": "Telegram",
        "note": "Calls the Telegram deleteMessage API for each recorded chunk. Subject to Telegram's 48-hour deletion window, permissions, and regional network reachability.",
    },
    {
        "provider": "r2",
        "label": "Cloudflare R2",
        "note": "Calls the Cloudflare R2 S3 DELETE API for each recorded chunk. Subject to valid S3 credentials, bucket permissions, and bucket versioning/lifecycle policies.",
    },
    {
        "provider": "mock",
        "label": "Local Simulator",
        "note": "Deletes offline local mock blobs immediately on this computer.",
    },
]


def _validate_collection_name(name: str) -> str:
    clean = str(name or "").strip()
    if not clean:
        raise ValueError("Collection name cannot be empty.")
    if len(clean) > 64:
        raise ValueError("Collection name must be 64 characters or fewer.")
    if any(ch in clean for ch in ("\x00", "\r", "\n", "/", "\\")):
        raise ValueError("Collection name cannot contain slashes or control characters.")
    return clean


def _availability_summary(record: dict[str, Any]) -> tuple[str, str]:
    """Return consistent plain-language ``(tone, label)`` for a library entry."""
    st = str(record.get("state") or "unknown").lower()
    av = str(record.get("availability_state") or "unknown").lower()
    if record.get("can_retrieve"):
        return ("ok", "Ready locally")
    if st in ("created", "splitting", "uploading", "downloading", "verifying"):
        return ("warn", "In progress")
    if st in ("paused", "interrupted"):
        return ("warn", "Incomplete")
    if av == "unavailable":
        return ("err", "Unavailable")
    if av == "partially_available":
        return ("warn", "Partially available")
    if st in ("failed", "cancelled"):
        return ("err", "Needs attention")
    if av == "available":
        return ("ok", "Available remotely")
    if st == "uploaded" or (st == "verified" and record.get("can_retrieve_remote")):
        return ("ok", "Stored remotely")
    return ("", "Status unknown")


def inspect_available_destinations(
    config_path: Path,
    *,
    relay_destinations: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return secret-free list of selectable destinations with plain-language guidance."""
    items: list[dict[str, Any]] = [
        {
            "id": "mock:tams-mock-1",
            "provider": "mock",
            "alias": "tams-mock-1",
            "configured": True,
            "max_chunk_mib": 16,
            "note": "Local offline mock",
            "summary": "Offline local simulator — ready out of the box for safe testing",
            "unavailable_reason": "",
        },
        {
            "id": "mock:tams-mock-2",
            "provider": "mock",
            "alias": "tams-mock-2",
            "configured": True,
            "max_chunk_mib": 16,
            "note": "Local offline mock",
            "summary": "Offline local simulator — ready out of the box for safe testing",
            "unavailable_reason": "",
        },
        {
            "id": "mock:tams-mock-3",
            "provider": "mock",
            "alias": "tams-mock-3",
            "configured": True,
            "max_chunk_mib": 16,
            "note": "Local offline mock",
            "summary": "Offline local simulator — ready out of the box for safe testing",
            "unavailable_reason": "",
        },
    ]

    seen_ids: set[str] = {it["id"] for it in items}
    configured_providers: set[str] = {"mock"}

    cfg: dict[str, Any] = {}
    if config_path.is_file():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except (OSError, json.JSONDecodeError):
            cfg = {}

    if cfg:
        webhooks = cfg.get("webhooks", [])
        if isinstance(webhooks, list):
            for idx, val in enumerate(webhooks, start=1):
                ok = isinstance(val, str) and bool(val.strip()) and not val.strip().startswith("PASTE_WEBHOOK_")
                did = f"discord:tams-test-{idx}"
                if ok:
                    configured_providers.add("discord")
                items.append({
                    "id": did,
                    "provider": "discord",
                    "alias": f"tams-test-{idx}",
                    "configured": ok,
                    "via_relay": False,
                    "max_chunk_mib": 8,
                    "note": "Discord webhook (Phase 3 verified)",
                    "summary": "Discord channel webhook (up to 8 MiB per part)",
                    "unavailable_reason": "" if ok else "Unavailable — configure a TAMS Relay URL in Preferences or add a Discord webhook URL in config.json.",
                })
                seen_ids.add(did)

        tg_ids = cfg.get("telegram-chat-ids", {})
        tg_tok = cfg.get("telegram-bot-api", [])
        tg_has_tok = isinstance(tg_tok, list) and bool(tg_tok) and bool(str(tg_tok[0]).strip())
        if isinstance(tg_ids, dict):
            for alias in sorted(tg_ids.keys()):
                did = f"telegram:{alias}"
                if tg_has_tok:
                    configured_providers.add("telegram")
                items.append({
                    "id": did,
                    "provider": "telegram",
                    "alias": alias,
                    "configured": tg_has_tok,
                    "via_relay": False,
                    "max_chunk_mib": 15,
                    "note": "Telegram Bot API (blocked in PK)",
                    "summary": "Telegram Bot channel (up to 15 MiB per part)",
                    "unavailable_reason": "" if tg_has_tok else "Unavailable — configure a TAMS Relay URL in Preferences or add a Telegram Bot token in config.json.",
                })
                seen_ids.add(did)

        r2 = cfg.get("cloudflare-r2", {})
        r2_ok = isinstance(r2, dict) and all(isinstance(r2.get(k), str) and r2[k].strip() and not r2[k].startswith("PASTE_") for k in ("endpoint_url", "bucket", "access_key_id", "secret_access_key"))
        if r2_ok:
            configured_providers.add("r2")
            items.append({
                "id": "r2:tams-r2-1",
                "provider": "r2",
                "alias": "tams-r2-1",
                "configured": True,
                "via_relay": False,
                "max_chunk_mib": 16,
                "note": "Cloudflare R2 S3-compatible",
                "summary": "Cloudflare R2 object storage (up to 16 MiB per part)",
                "unavailable_reason": "",
            })
            seen_ids.add("r2:tams-r2-1")

    # Merge relay-backed destinations (only when direct config did not supply them)
    if relay_destinations:
        for ritem in relay_destinations:
            if not isinstance(ritem, dict):
                continue
            prov = str(ritem.get("provider") or "").strip().lower()
            alias = str(ritem.get("alias") or "").strip()
            did = f"{prov}:{alias}"
            if not prov or not alias or prov in configured_providers:
                continue
            if did in seen_ids:
                # Replace unconfigured local placeholder with active relay entry
                items = [x for x in items if x["id"] != did]
            items.append({
                "id": did,
                "provider": prov,
                "alias": alias,
                "configured": bool(ritem.get("configured", True)),
                "via_relay": True,
                "max_chunk_mib": int(ritem.get("max_chunk_mib") or 16),
                "note": redact_secrets(str(ritem.get("note") or f"{prov} via TAMS Relay")),
                "summary": redact_secrets(str(ritem.get("summary") or f"{prov.upper()} via TAMS Relay")),
                "unavailable_reason": redact_secrets(str(ritem.get("unavailable_reason") or "")),
            })
            seen_ids.add(did)

    # Ensure Discord, Telegram, and R2 always appear visibly even with no config.json or relay
    for did, prov, alias, mib, label, summary, reason in (
        (
            "discord:tams-test-1",
            "discord",
            "tams-test-1",
            8,
            "Discord webhook",
            "Discord channel webhook (up to 8 MiB per part)",
            "Unavailable — configure a TAMS Relay URL in Preferences or add a Discord webhook URL in config.json.",
        ),
        (
            "telegram:tams-test-1",
            "telegram",
            "tams-test-1",
            15,
            "Telegram Bot API",
            "Telegram Bot channel (up to 15 MiB per part)",
            "Unavailable — configure a TAMS Relay URL in Preferences or add a Telegram Bot token in config.json.",
        ),
        (
            "r2:tams-r2-1",
            "r2",
            "tams-r2-1",
            16,
            "Cloudflare R2 S3-compatible",
            "Cloudflare R2 object storage (up to 16 MiB per part)",
            "Unavailable — configure a TAMS Relay URL in Preferences or add Cloudflare R2 credentials in config.json.",
        ),
    ):
        if did not in seen_ids:
            items.append({
                "id": did,
                "provider": prov,
                "alias": alias,
                "configured": False,
                "via_relay": False,
                "max_chunk_mib": mib,
                "note": label,
                "summary": summary,
                "unavailable_reason": reason,
            })
            seen_ids.add(did)

    has_live = any(bool(it.get("configured")) and it.get("provider") != "mock" for it in items)
    for it in items:
        it["default_selected"] = bool(
            it.get("configured") and (it.get("provider") != "mock" if has_live else it.get("provider") == "mock")
        )

    return items


@dataclass
class TransferJob:
    transfer_id: str
    filename: str
    source_path: Path
    output_path: Path
    manifest_path: Path
    chunks_dir: Path
    dl_dir: Path
    chunk_size_bytes: int
    destinations: list[str]
    policy: str
    replication_factor: int
    verify_round_trip: bool = False
    replication_policy: str = "default"
    state: str = "created"
    mode: str = "mock"
    size_bytes: int = 0
    chunk_count: int = 0
    bytes_uploaded: int = 0
    bytes_downloaded: int = 0
    bytes_verified: int = 0
    throughput_mbps: float = 0.0
    eta_seconds: float | None = None
    elapsed_seconds: float = 0.0
    whole_file_sha256: str | None = None
    verified: bool = False
    error: str | None = None
    per_destination_chunks: dict[str, int] = field(default_factory=dict)
    cooldowns: dict[str, str] = field(default_factory=dict)
    chunks_state: list[dict[str, Any]] = field(default_factory=list)
    throughput_history: list[dict[str, float]] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    pause_event: threading.Event = field(default_factory=threading.Event)

    def compute_eta_seconds(self) -> float | None:
        """Return ETA only when actively transferring with sufficient measured data."""
        if self.state not in ("uploading", "downloading", "verifying"):
            return None
        if self.size_bytes <= 0 or self.elapsed_seconds < 0.5:
            return None
        done = self.bytes_downloaded if self.state == "downloading" else self.bytes_uploaded
        if done <= 0 or done >= self.size_bytes:
            return None
        rate = done / self.elapsed_seconds
        if rate <= 0:
            return None
        return round((self.size_bytes - done) / rate, 1)

    def record_throughput_sample(self, elapsed_s: float, mbps: float) -> None:
        self.throughput_history.append({"t": round(elapsed_s, 2), "mbps": round(max(0.0, mbps), 2)})
        if len(self.throughput_history) > 60:
            self.throughput_history = self.throughput_history[-60:]

    def to_status(self) -> dict[str, Any]:
        return {
            "transfer_id": self.transfer_id,
            "filename": self.filename,
            "state": self.state,
            "mode": self.mode,
            "policy": self.policy,
            "size_bytes": self.size_bytes,
            "chunk_size_bytes": self.chunk_size_bytes,
            "chunk_count": self.chunk_count,
            "bytes_uploaded": self.bytes_uploaded,
            "bytes_downloaded": self.bytes_downloaded,
            "bytes_verified": self.bytes_verified,
            "throughput_mbps": round(self.throughput_mbps, 2),
            "eta_seconds": self.eta_seconds if self.eta_seconds is not None else self.compute_eta_seconds(),
            "elapsed_seconds": round(self.elapsed_seconds, 2),
            "whole_file_sha256": self.whole_file_sha256,
            "verified": self.verified,
            "error": self.error,
            "output_path": str(self.output_path) if self.verified else None,
            "per_destination_chunks": dict(self.per_destination_chunks),
            "cooldowns": dict(self.cooldowns),
            "chunks_state": list(self.chunks_state),
            "throughput_history": list(self.throughput_history),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class TransferService:
    """Thread-safe coordinator running TAMS transfers for the local HTTP UI."""

    def __init__(
        self,
        *,
        config_path: Path | None = None,
        db_path: Path = DEFAULT_DB_PATH,
        work_dir: Path = DEFAULT_WORK_DIR,
        settings_path: Path | None = None,
        persist_mock: bool = False,
        enable_native_notifications: bool = False,
        instance_id: str | None = None,
        window_mode: str = "browser",
        webview2_info: dict[str, Any] | None = None,
        default_downloads_dir: Path | None = None,
    ) -> None:
        self.config_path = config_path or (ROOT_DIR / "config.json")
        self.instance_id = str(instance_id or uuid.uuid4().hex)
        self.window_mode = str(window_mode or "browser")
        self.webview2_info = dict(webview2_info) if webview2_info else None
        self.default_downloads_dir = (
            Path(default_downloads_dir).expanduser() if default_downloads_dir is not None else None
        )
        self.history = HistoryStore(db_path)
        self.batch_queue = BatchQueueStore(db_path)
        self.activity = ActivityStore(db_path)
        self.trace_store = TraceStore(max_entries=500)
        self.admin_auth = AdminAuthManager()
        self.guest_activity = GuestActivityStore(db_path)
        self.guest_upload_logs = GuestUploadLogStore(db_path)
        self._reported_upload_telemetry: set[str] = set()
        self._relay_admin_tokens: dict[str, str] = {}
        self._guest_throttle: dict[tuple[str, str], float] = {}
        self._guest_throttle_lock = threading.Lock()
        self._guest_enrich_inflight: set[tuple[str, str]] = set()
        self.settings_store = SettingsStore(settings_path or (ROOT_DIR / "tams_settings.json"))
        self.work_dir = work_dir
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.enable_native_notifications = bool(enable_native_notifications)
        self._lock = threading.Lock()
        self._active_job: TransferJob | None = None
        mock_store = (self.work_dir / "_mock_remote") if persist_mock else None
        self._shared_mock_adapter = LocalMockAdapter("mock", store_dir=mock_store)
        self._batch_worker_running = False
        self._shutting_down = False
        self._batch_job_events: dict[str, tuple[threading.Event, threading.Event]] = {}
        self._in_flight_retrievals: set[str] = set()
        self._recovery_in_flight: set[str] = set()
        self._startup_interrupted_count = self.history.mark_in_progress_interrupted()
        self._avail_rate_guard = ProviderRateGuard()
        self._avail_lock = threading.Lock()
        self._avail_last_run: dict[str, Any] | None = None
        self._relay_cache_lock = threading.Lock()
        self._relay_cache_at: float = 0.0
        self._relay_cache_url: str = ""
        self._relay_cache_result: dict[str, Any] | None = None
        self._avail_scheduler = AvailabilityMonitorScheduler(
            get_config=lambda: self.settings_store.load(),
            run_cycle=self.run_scheduled_availability_check,
        )

    def start_availability_monitor(self) -> None:
        self._avail_scheduler.start()

    def stop_availability_monitor(self) -> None:
        self._avail_scheduler.stop()

    def prepare_shutdown(self, *, wait_s: float = 1.5) -> dict[str, Any]:
        """Pause active transfers cleanly before server shutdown so work resumes after restart."""
        self._shutting_down = True
        self.stop_availability_monitor()
        paused_active = False
        paused_batch = 0

        with self._lock:
            job = self._active_job
        if job is not None and job.state not in ("uploaded", "verified", "paused", "cancelled", "failed"):
            job.pause_event.set()
            job.cancel_event.set()
            job.state = "paused"
            job.updated_at = utc_now_iso()
            self._record(job)
            self.activity.emit(
                transfer_id=job.transfer_id,
                filename=job.filename,
                event_type="paused",
                message=f"Paused on application shutdown — resume after restart: {job.filename}",
            )
            paused_active = True

        for job_id, (cancel_ev, pause_ev) in list(self._batch_job_events.items()):
            pause_ev.set()
            cancel_ev.set()
            self.batch_queue.update_job(job_id, state="paused", error=None)
            paused_batch += 1

        for rec in self.batch_queue.list_jobs():
            if rec.get("state") == "running":
                self.batch_queue.update_job(rec["job_id"], state="paused", error=None)
                paused_batch += 1

        deadline = time.monotonic() + max(0.0, min(float(wait_s), 1.5))
        while time.monotonic() < deadline:
            with self._lock:
                running = self._batch_worker_running
            if not running:
                break
            time.sleep(0.05)

        return {"paused_active": paused_active, "paused_batch_jobs": paused_batch}

    def _enrich_availability_fields(
        self,
        rec: dict[str, Any],
        *,
        stale_after_minutes: int | None = None,
        now: datetime | None = None,
    ) -> None:
        av = str(rec.get("availability_state") or "unknown").lower()
        checked_at = rec.get("availability_checked_at") or None
        raw_summ = rec.get("availability_summary_json")
        summary: dict[str, Any] | None = None
        message = ""
        if isinstance(raw_summ, str) and raw_summ.strip():
            try:
                parsed = json.loads(raw_summ)
                if isinstance(parsed, dict):
                    summary = parsed.get("counts") if isinstance(parsed.get("counts"), dict) else parsed
                    message = str(parsed.get("message") or "")
            except json.JSONDecodeError:
                summary = None
        threshold = (
            int(stale_after_minutes)
            if stale_after_minutes is not None
            else int(self.settings_store.load().get("availability_stale_after_minutes", DEFAULT_STALE_AFTER_MINUTES))
        )
        stale = is_check_stale(checked_at, stale_after_minutes=threshold, now=now)
        fmt = format_monitor_status(av, checked_at, summary=summary, is_stale=stale)
        rec["availability_state"] = av
        rec["availability_checked_at"] = checked_at
        rec["availability_is_stale"] = fmt["is_stale"]
        rec["availability_monitor_status"] = fmt["monitor_status"]
        rec["availability_monitor_label"] = fmt["monitor_label"]
        rec["availability_monitor_tone"] = fmt["monitor_tone"]
        rec["availability_check_type"] = fmt["check_type"]
        rec["availability_integrity_verified_by_check"] = False
        rec["availability_integrity_note"] = fmt["integrity_note"]
        rec["availability_summary"] = summary
        rec["availability_message"] = redact_secrets(message) if message else ""

    def _maybe_notify_native(self, title: str, message: str) -> None:
        if not self.enable_native_notifications:
            return
        try:
            cfg = self.settings_store.load()
            if cfg.get("desktop_notifications"):
                send_native_notification(title, message, enabled=True)
        except Exception:
            pass

    def get_desktop_status(self) -> dict[str, Any]:
        """Return secret-free desktop integration status, capabilities, and folder shortcuts."""
        cfg = self.settings_store.load()
        data_dir = self.settings_store.path.parent
        tc = self.get_transfer_center_status()
        counts = tc.get("counts") or {}
        return {
            "ok": True,
            "capabilities": desktop_capabilities(
                window_mode=self.window_mode,
                webview2_info=self.webview2_info,
            ),
            "desktop_notifications": bool(cfg.get("desktop_notifications")),
            "native_notifications_active": bool(self.enable_native_notifications),
            "background_transfers": {
                "continues_when_tab_closed": True,
                "active_count": int(counts.get("active") or 0),
                "queued_count": int(counts.get("queued") or 0),
                "in_flight_downloads": len(tc.get("active_downloads") or []),
            },
            "shortcuts": list_folder_shortcuts(
                work_dir=self.work_dir,
                data_dir=data_dir,
                settings=cfg,
                default_downloads_dir=self.default_downloads_dir,
            ),
        }

    def open_managed_folder(
        self,
        target: str,
        *,
        recent_path: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Validate and open a managed TAMS folder shortcut in the OS file manager."""
        cfg = self.settings_store.load()
        data_dir = self.settings_store.path.parent
        try:
            folder = resolve_managed_folder(
                target,
                work_dir=self.work_dir,
                data_dir=data_dir,
                settings=cfg,
                recent_path=recent_path,
                default_downloads_dir=self.default_downloads_dir,
            )
        except PermissionError as exc:
            return {"ok": False, "status_code": 403, "error": redact_secrets(str(exc))}
        except FileNotFoundError as exc:
            return {"ok": False, "status_code": 404, "error": redact_secrets(str(exc))}
        except ValueError as exc:
            return {"ok": False, "status_code": 400, "error": redact_secrets(str(exc))}
        return open_folder_in_file_manager(folder, dry_run=dry_run)

    def send_test_notification(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Send a test native notification honoring the user's notification preference."""
        cfg = self.settings_store.load()
        enabled = bool(cfg.get("desktop_notifications"))
        return send_native_notification(
            "TAMS Desktop",
            "Desktop notifications are enabled and ready.",
            enabled=enabled,
            dry_run=dry_run,
        )

    def _relay_url_with_source(self) -> tuple[str, str]:
        env_raw = os.environ.get("TAMS_RELAY_URL", "").strip()
        if env_raw:
            try:
                u = validate_relay_url(env_raw)
                if u:
                    return u, "env"
            except ValueError:
                pass
        cfg_raw = str(self.settings_store.load().get("relay_url") or "").strip()
        if cfg_raw:
            try:
                u = validate_relay_url(cfg_raw)
                if u:
                    return u, "settings"
            except ValueError:
                pass
        bundled = load_bundled_default_relay_url()
        if bundled:
            return bundled, "bundled"
        return "", "none"

    def effective_relay_url(self) -> str:
        return self._relay_url_with_source()[0]

    def effective_relay_token(self) -> str:
        return os.environ.get("TAMS_RELAY_TOKEN", "").strip()

    def _has_any_direct_external_config(self) -> bool:
        if not self.config_path.is_file():
            return False
        try:
            cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(cfg, dict):
            return False
        hooks = cfg.get("webhooks")
        if isinstance(hooks, list) and any(isinstance(u, str) and u.strip() and not u.strip().startswith("PASTE_") for u in hooks):
            return True
        tg_tok = cfg.get("telegram-bot-api")
        if isinstance(tg_tok, list) and tg_tok and str(tg_tok[0]).strip():
            return True
        r2 = cfg.get("cloudflare-r2")
        if isinstance(r2, dict) and all(isinstance(r2.get(k), str) and r2[k].strip() and not r2[k].startswith("PASTE_") for k in ("endpoint_url", "bucket", "access_key_id", "secret_access_key")):
            return True
        return False

    def invalidate_relay_cache(self) -> None:
        with self._relay_cache_lock:
            self._relay_cache_at = 0.0
            self._relay_cache_url = ""
            self._relay_cache_result = None

    def get_relay_status(self, *, force: bool = False) -> dict[str, Any]:
        relay_url, source = self._relay_url_with_source()
        if not relay_url:
            return {
                "ok": True,
                "relay_url": "",
                "source": "none",
                "reachable": False,
                "destinations_count": 0,
                "destinations": [],
                "error": None,
            }
        now = time.monotonic()
        with self._relay_cache_lock:
            if (
                not force
                and self._relay_cache_result is not None
                and self._relay_cache_url == relay_url
                and (now - self._relay_cache_at) < 15.0
            ):
                cached = dict(self._relay_cache_result)
                cached["source"] = source
                return cached
        res = fetch_relay_destinations(
            relay_url,
            access_token=self.effective_relay_token(),
            timeout_s=3.5,
        )
        out = {
            "ok": True,
            "relay_url": relay_url,
            "source": source,
            "reachable": bool(res.get("ok")),
            "destinations_count": len(res.get("destinations") or []),
            "destinations": list(res.get("destinations") or []),
            "limits": res.get("limits") or {},
            "error": res.get("error"),
            "shared_relay_failure_domain": bool(
                res.get("ok")
                and res.get("destinations")
                and not self._has_any_direct_external_config()
            ),
        }
        with self._relay_cache_lock:
            self._relay_cache_at = now
            self._relay_cache_url = relay_url
            self._relay_cache_result = dict(out)
        return out

    def get_destinations(self) -> list[dict[str, Any]]:
        relay_dests: list[dict[str, Any]] | None = None
        if self.effective_relay_url():
            status = self.get_relay_status(force=False)
            if status.get("reachable"):
                relay_dests = status.get("destinations") or []
        return inspect_available_destinations(self.config_path, relay_destinations=relay_dests)

    def get_diagnostics(self) -> dict[str, Any]:
        return build_diagnostic_report(self)

    def get_admin_summary(self) -> dict[str, Any]:
        """Return secret-free operational & evaluation summary for Admin views."""
        dests = self.get_destinations()
        prov_map: dict[str, dict[str, Any]] = {}
        for d in dests:
            p = str(d.get("provider") or "unknown")
            entry = prov_map.setdefault(
                p,
                {
                    "provider": p,
                    "ready": 0,
                    "total": 0,
                    "max_chunk_mib": d.get("max_chunk_mib", 0),
                    "status": "unavailable",
                    "chunks_recorded": 0,
                    "transfers_using": 0,
                },
            )
            entry["total"] += 1
            if d.get("configured"):
                entry["ready"] += 1
            entry["status"] = "available" if entry["ready"] > 0 else "unavailable"

        rows = self.history.query(limit=500)
        local_up = sum(int(r.get("bytes_uploaded") or 0) for r in rows)
        local_dl = sum(int(r.get("bytes_downloaded") or 0) for r in rows)
        local_ver = sum(int(r.get("bytes_verified") or 0) for r in rows)
        for r in rows:
            mf_raw = r.get("manifest_path")
            if not mf_raw or not Path(mf_raw).is_file():
                continue
            try:
                mf = load_manifest(Path(mf_raw))
            except Exception:
                continue
            seen_provs: set[str] = set()
            for chunk in mf.chunks:
                for ref in chunk.remote_refs:
                    p = str(ref.provider or "unknown")
                    entry = prov_map.setdefault(
                        p,
                        {
                            "provider": p,
                            "ready": 0,
                            "total": 0,
                            "max_chunk_mib": 0,
                            "status": "unavailable",
                            "chunks_recorded": 0,
                            "transfers_using": 0,
                        },
                    )
                    entry["chunks_recorded"] += 1
                    seen_provs.add(p)
            for p in seen_provs:
                prov_map[p]["transfers_using"] += 1

        eval_data = load_saved_evaluation_data(ROOT_DIR)
        eval_records = eval_data.get("records", [])
        eval_counts = {"total": len(eval_records), "live": 0, "simulated": 0, "mock": 0}
        eval_bytes = {"uploaded": 0, "downloaded": 0, "verified": 0}
        by_mode = {
            "live": {"runs": 0, "uploaded": 0, "downloaded": 0, "verified": 0},
            "simulated_or_mock": {"runs": 0, "uploaded": 0, "downloaded": 0, "verified": 0},
        }
        for rec in eval_records:
            m = str(rec.get("mode") or "unknown").lower()
            if m in ("live", "simulated", "mock"):
                eval_counts[m] += 1
            bucket = by_mode["live"] if m == "live" else by_mode["simulated_or_mock"]
            bucket["runs"] += 1
            for src_k, dst_k in (
                ("bytes_uploaded", "uploaded"),
                ("bytes_downloaded", "downloaded"),
                ("bytes_verified", "verified"),
            ):
                val = rec.get(src_k)
                if isinstance(val, (int, float)):
                    iv = int(val)
                    eval_bytes[dst_k] += iv
                    bucket[dst_k] += iv

        storage = scan_storage(self.work_dir, active_transfer_ids=self.active_transfer_ids())
        return {
            "local_transfer_count": len(rows),
            "local_bytes_uploaded": local_up,
            "local_bytes_downloaded": local_dl,
            "local_bytes_verified": local_ver,
            "providers": list(prov_map.values()),
            "destinations_ready": sum(1 for d in dests if d.get("configured")),
            "destinations_total": len(dests),
            "evaluation_counts": eval_counts,
            "evaluation_bytes": eval_bytes,
            "evaluation_by_mode": by_mode,
            "storage_total_bytes": int(storage.get("total_bytes") or 0),
            "storage_reclaimable_bytes": int(storage.get("reclaimable_bytes") or 0),
        }

    def get_admin_activity_summary(self) -> dict[str, Any]:
        """Return strictly anonymous aggregate counts, outcomes, and timestamps.

        Never queries ``guest_sessions`` and never returns filenames, transfer IDs,
        error text, IP addresses, device names, locations, cookies, or headers.
        """
        act_counts = self.activity.summary_counts()
        rows = self.history.query(limit=500)
        outcomes = {
            "total": len(rows),
            "uploaded": 0,
            "verified": 0,
            "failed": 0,
            "paused": 0,
            "interrupted": 0,
            "cancelled": 0,
            "in_progress": 0,
        }
        bytes_uploaded = 0
        bytes_downloaded = 0
        bytes_verified = 0
        for r in rows:
            st = str(r.get("state") or "").lower()
            if st in ("created", "splitting", "uploading", "downloading", "verifying"):
                outcomes["in_progress"] += 1
            elif st in outcomes:
                outcomes[st] += 1
            bytes_uploaded += int(r.get("bytes_uploaded") or 0)
            bytes_downloaded += int(r.get("bytes_downloaded") or 0)
            bytes_verified += int(r.get("bytes_verified") or 0)

        queue_counts = self.batch_queue.aggregate_summary().get("counts", {})

        daily_map: dict[str, dict[str, Any]] = {}
        oldest_at: str | None = None
        latest_at: str | None = None
        with contextlib.closing(sqlite3.connect(self.activity.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            ts_row = conn.execute(
                "SELECT MIN(created_at) AS min_ts, MAX(created_at) AS max_ts FROM activity_events"
            ).fetchone()
            if ts_row is not None:
                oldest_at = str(ts_row["min_ts"]) if ts_row["min_ts"] else None
                latest_at = str(ts_row["max_ts"]) if ts_row["max_ts"] else None
            bucket_rows = conn.execute(
                """
                SELECT substr(created_at, 1, 10) AS day, event_type, COUNT(*) AS cnt
                FROM activity_events
                GROUP BY day, event_type
                ORDER BY day DESC
                LIMIT 200
                """
            ).fetchall()
        for br in bucket_rows:
            day = str(br["day"] or "")
            if not day:
                continue
            b = daily_map.setdefault(
                day,
                {"date": day, "total": 0, "started": 0, "completed": 0, "paused": 0, "resumed": 0, "failed": 0},
            )
            et = str(br["event_type"] or "").lower()
            cnt = int(br["cnt"] or 0)
            b["total"] += cnt
            if et in b:
                b[et] += cnt
        daily_buckets = [daily_map[d] for d in sorted(daily_map.keys(), reverse=True)[:14]]

        return {
            "ok": True,
            "anonymous_aggregate": True,
            "privacy_scope": (
                "Anonymous aggregate counts, outcomes, and timestamps only. "
                "Excludes filenames, transfer IDs, error messages, IP addresses, "
                "device labels, locations, and all restricted guest session records."
            ),
            "activity_counts": act_counts,
            "transfer_outcomes": outcomes,
            "queue_counts": queue_counts,
            "bytes_summary": {
                "uploaded": bytes_uploaded,
                "downloaded": bytes_downloaded,
                "verified": bytes_verified,
            },
            "daily_buckets": daily_buckets,
            "oldest_event_at": oldest_at,
            "latest_event_at": latest_at,
        }

    def get_storage_overview(self) -> dict[str, Any]:
        """Return read-only recorded usage, file counts, local disk space, and honest provider capacity."""
        rows = self.history.query(limit=500)
        total_recorded_bytes = 0
        ready_locally_count = 0
        ready_locally_bytes = 0
        stored_remotely_count = 0
        stored_remotely_bytes = 0
        other_status_count = 0

        type_labels = {
            "image": ("image", "Images"),
            "pdf": ("pdf", "PDFs"),
            "text": ("text", "Text & Code"),
            "audio": ("audio", "Audio"),
            "video": ("video", "Video"),
            "archive": ("archive", "Archives"),
            "file": ("other", "Other"),
        }
        type_buckets: dict[str, dict[str, Any]] = {}

        provider_usage: dict[str, dict[str, Any]] = {}
        for r in rows:
            sz = int(r.get("size_bytes") or 0)
            total_recorded_bytes += sz
            st = str(r.get("state") or "")
            out_p = r.get("output_path")
            if st == "verified" and out_p and Path(out_p).is_file():
                ready_locally_count += 1
                ready_locally_bytes += sz
            elif st == "uploaded":
                stored_remotely_count += 1
                stored_remotely_bytes += sz
            else:
                other_status_count += 1

            ft = classify_file(str(r.get("filename", "")))
            raw_cat = ft.get("category", "file")
            filter_type, label = type_labels.get(raw_cat, ("other", "Other"))
            bucket = type_buckets.setdefault(
                raw_cat,
                {
                    "category": raw_cat,
                    "filter_type": filter_type,
                    "label": label,
                    "icon": ft.get("icon", "📦"),
                    "file_count": 0,
                    "bytes": 0,
                },
            )
            bucket["file_count"] += 1
            bucket["bytes"] += sz

            mf_p = r.get("manifest_path")
            if mf_p and Path(mf_p).is_file():
                try:
                    mf = load_manifest(Path(mf_p))
                    seen_provs: set[str] = set()
                    for ch in mf.chunks:
                        if not ch.remote_refs:
                            continue
                        ch_sz = int(ch.size_bytes or 0)
                        for ref in ch.remote_refs:
                            p_key = str(ref.provider or "unknown").lower()
                            pu = provider_usage.setdefault(
                                p_key,
                                {"files": 0, "chunks": 0, "bytes": 0},
                            )
                            pu["chunks"] += 1
                            pu["bytes"] += ch_sz
                            seen_provs.add(p_key)
                    for p_key in seen_provs:
                        provider_usage[p_key]["files"] += 1
                except Exception:
                    pass

        by_file_type = list(type_buckets.values())
        for b in by_file_type:
            b["share_percent"] = (
                round((b["bytes"] / total_recorded_bytes) * 100.0, 1)
                if total_recorded_bytes > 0
                else 0.0
            )
        by_file_type.sort(key=lambda x: (-int(x["bytes"]), -int(x["file_count"]), x["label"]))

        storage = scan_storage(self.work_dir, active_transfer_ids=self.active_transfer_ids())

        disk_target = self.work_dir if self.work_dir.exists() else self.work_dir.parent
        try:
            du = shutil.disk_usage(disk_target)
            used_pct = round((du.used / du.total) * 100.0, 1) if du.total > 0 else 0.0
            local_disk: dict[str, Any] = {
                "path": str(self.work_dir),
                "total_bytes": int(du.total),
                "used_bytes": int(du.used),
                "free_bytes": int(du.free),
                "used_percent": used_pct,
                "available_reported": True,
            }
        except OSError:
            local_disk = {
                "path": str(self.work_dir),
                "total_bytes": None,
                "used_bytes": None,
                "free_bytes": None,
                "used_percent": None,
                "available_reported": False,
            }

        prov_meta: dict[str, tuple[str, str]] = {
            "mock": (
                "Local Simulator",
                "Offline simulator backed by local disk free space.",
            ),
            "discord": (
                "Discord Webhooks",
                "Discord does not report a storage quota via Bot/Webhook APIs (chat platforms are not designed for durable storage).",
            ),
            "telegram": (
                "Telegram",
                "Telegram does not report a storage quota via its API (chat platforms are not designed for durable storage).",
            ),
            "r2": (
                "Cloudflare R2",
                "S3-compatible bucket capacity/quota is not reported by the upload endpoint; check your Cloudflare dashboard for billing limits.",
            ),
        }
        dest_groups: dict[str, dict[str, int]] = {}
        for d in self.get_destinations():
            p_key = str(d.get("provider") or "unknown").lower()
            grp = dest_groups.setdefault(p_key, {"ready": 0, "total": 0})
            grp["total"] += 1
            if d.get("configured"):
                grp["ready"] += 1

        all_provs = list(dict.fromkeys([*dest_groups.keys(), *provider_usage.keys()]))
        providers: list[dict[str, Any]] = []
        for p_key in all_provs:
            grp = dest_groups.get(p_key, {"ready": 0, "total": 0})
            usage = provider_usage.get(p_key, {"files": 0, "chunks": 0, "bytes": 0})
            label, default_note = prov_meta.get(
                p_key,
                (p_key.title(), "This provider does not report storage capacity through TAMS."),
            )
            is_mock = p_key == "mock" and bool(local_disk["available_reported"])
            providers.append(
                {
                    "provider": p_key,
                    "label": label,
                    "ready_destinations": grp["ready"],
                    "total_destinations": grp["total"],
                    "status": "ready" if grp["ready"] > 0 else "unavailable",
                    "file_count": int(usage["files"]),
                    "recorded_chunks": int(usage["chunks"]),
                    "recorded_bytes": int(usage["bytes"]),
                    "capacity_reported": is_mock,
                    "available_bytes": local_disk["free_bytes"] if is_mock else None,
                    "total_capacity_bytes": local_disk["total_bytes"] if is_mock else None,
                    "capacity_note": default_note,
                }
            )

        return {
            "ok": True,
            "catalog": {
                "total_files": len(rows),
                "total_recorded_bytes": total_recorded_bytes,
                "ready_locally_count": ready_locally_count,
                "ready_locally_bytes": ready_locally_bytes,
                "stored_remotely_count": stored_remotely_count,
                "stored_remotely_bytes": stored_remotely_bytes,
                "other_status_count": other_status_count,
            },
            "by_file_type": by_file_type,
            "local_disk": local_disk,
            "local_cache": storage,
            "providers": providers,
        }

    def get_history(self) -> list[dict[str, Any]]:
        return self.history.list_recent(30)

    def list_trash(self) -> dict[str, Any]:
        rows = self.history.query(only_deleted=True, limit=500)
        col_map = {c["collection_id"]: c for c in self.history.list_collections()}
        for r in rows:
            r["file_type"] = classify_file(str(r.get("filename", "")))
            cid = r.get("collection_id") or None
            col = col_map.get(cid) if cid else None
            r["collection_name"] = col["name"] if col else ""
            r["collection_path"] = col["path_label"] if col else ""
            r["can_restore"] = True
        return {
            "ok": True,
            "transfers": rows,
            "count": len(rows),
            "provider_limitations": PROVIDER_DELETION_LIMITATIONS,
        }

    def soft_delete_transfer(self, transfer_id: str) -> dict[str, Any]:
        tid = transfer_id.strip()
        if not tid:
            return {"ok": False, "status_code": 400, "error": "transfer_id is required."}
        if tid in self.active_transfer_ids():
            return {
                "ok": False,
                "status_code": 409,
                "error": "Cannot move an active transfer to the Recycle Bin. Pause or cancel it first.",
            }
        try:
            row = self.history.soft_delete(tid)
        except LookupError as exc:
            return {"ok": False, "status_code": 404, "error": str(exc)}
        return {
            "ok": True,
            "transfer_id": tid,
            "filename": row["filename"],
            "deleted_at": row["deleted_at"],
            "trash_count": self.history.count_trash(),
        }

    def restore_transfer(self, transfer_id: str) -> dict[str, Any]:
        tid = transfer_id.strip()
        if not tid:
            return {"ok": False, "status_code": 400, "error": "transfer_id is required."}
        try:
            row = self.history.restore(tid)
        except LookupError as exc:
            return {"ok": False, "status_code": 404, "error": str(exc)}
        return {
            "ok": True,
            "transfer_id": tid,
            "filename": row["filename"],
            "collection_id": row.get("collection_id"),
            "trash_count": self.history.count_trash(),
        }

    async def _delete_remote_chunks(
        self,
        manifest_path: Path,
        *,
        adapter_overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Call provider ``delete(remote_ref)`` APIs for unique chunks in ``manifest_path``."""
        summary: dict[str, Any] = {
            "attempted": 0,
            "deleted": 0,
            "failed": 0,
            "by_provider": {},
            "errors": [],
        }
        if not manifest_path.is_file():
            return summary

        try:
            mf = load_manifest(manifest_path)
        except Exception as exc:
            summary["errors"].append(redact_secrets(f"Manifest read failed: {type(exc).__name__}: {exc}"))
            return summary

        unique_refs: list[RemoteObjectRef] = []
        seen_keys: set[tuple[str, str, str, str | None]] = set()
        for chunk in mf.chunks:
            for ref in chunk.remote_refs:
                key = (
                    str(ref.provider or "").lower(),
                    str(ref.destination_alias or ""),
                    str(ref.remote_id or ""),
                    str(ref.container_id) if ref.container_id is not None else None,
                )
                if key not in seen_keys:
                    seen_keys.add(key)
                    unique_refs.append(ref)

        if not unique_refs:
            return summary

        cfg: dict[str, Any] = {}
        if self.config_path.is_file():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cfg = loaded
            except (OSError, json.JSONDecodeError):
                cfg = {}

        overrides = adapter_overrides or {}
        adapters: dict[str, Any] = {}
        adapters_to_close: list[Any] = []

        def _is_real(val: Any) -> bool:
            s = str(val or "").strip()
            return bool(s) and not s.startswith("<") and "your-" not in s.lower()

        need_discord: dict[str, str] = {}
        need_tg: dict[str, str] = {}
        need_r2 = False

        relay_url = self.effective_relay_url()
        relay_token = self.effective_relay_token()
        relay_providers_needed: set[str] = set()
        for ref in unique_refs:
            prov = str(ref.provider or "").lower()
            if prov in overrides:
                adapters[prov] = overrides[prov]
                continue
            if prov == "mock":
                adapters["mock"] = self._shared_mock_adapter
            elif prov == "discord":
                hooks = cfg.get("webhooks")
                matched = False
                if isinstance(hooks, list):
                    try:
                        idx = int(ref.destination_alias.rsplit("-", 1)[-1]) - 1
                        if 0 <= idx < len(hooks) and _is_real(hooks[idx]):
                            need_discord[ref.destination_alias] = str(hooks[idx])
                            matched = True
                    except (ValueError, IndexError):
                        pass
                if not matched and relay_url:
                    relay_providers_needed.add("discord")
            elif prov == "telegram":
                chat_map = cfg.get("telegram-chat-ids")
                tg_tokens = cfg.get("telegram-bot-api")
                if isinstance(chat_map, dict) and _is_real(chat_map.get(ref.destination_alias)) and isinstance(tg_tokens, list) and tg_tokens and _is_real(tg_tokens[0]):
                    need_tg[ref.destination_alias] = str(chat_map[ref.destination_alias])
                elif relay_url:
                    relay_providers_needed.add("telegram")
            elif prov == "r2":
                r2_cfg_check = cfg.get("cloudflare-r2")
                if isinstance(r2_cfg_check, dict) and all(_is_real(r2_cfg_check.get(k)) for k in ("endpoint_url", "bucket", "access_key_id", "secret_access_key")):
                    need_r2 = True
                elif relay_url:
                    relay_providers_needed.add("r2")

        try:
            for rprov in sorted(relay_providers_needed):
                if rprov not in adapters:
                    ra = RelayProviderAdapter(rprov, relay_url, access_token=relay_token)
                    await ra.__aenter__()
                    adapters_to_close.append(ra)
                    adapters[rprov] = ra
            if need_discord and "discord" not in adapters:
                d_adapter = DiscordWebhookAdapter(need_discord)
                await d_adapter.__aenter__()
                adapters_to_close.append(d_adapter)
                adapters["discord"] = d_adapter

            if need_tg and "telegram" not in adapters:
                tg_tokens = cfg.get("telegram-bot-api")
                if isinstance(tg_tokens, list) and tg_tokens and _is_real(tg_tokens[0]):
                    t_adapter = TelegramBotAdapter(str(tg_tokens[0]), need_tg)
                    await t_adapter.__aenter__()
                    adapters_to_close.append(t_adapter)
                    adapters["telegram"] = t_adapter

            if need_r2 and "r2" not in adapters:
                r2_cfg = cfg.get("cloudflare-r2")
                if (
                    isinstance(r2_cfg, dict)
                    and _is_real(r2_cfg.get("endpoint_url"))
                    and _is_real(r2_cfg.get("bucket"))
                    and _is_real(r2_cfg.get("access_key_id"))
                    and _is_real(r2_cfg.get("secret_access_key"))
                ):
                    r_adapter = CloudflareR2Adapter(
                        endpoint_url=str(r2_cfg["endpoint_url"]),
                        bucket=str(r2_cfg["bucket"]),
                        access_key_id=str(r2_cfg["access_key_id"]),
                        secret_access_key=str(r2_cfg["secret_access_key"]),
                        region=str(r2_cfg.get("region", "auto")),
                    )
                    await r_adapter.__aenter__()
                    adapters_to_close.append(r_adapter)
                    adapters["r2"] = r_adapter

            def _record_err(msg: str) -> None:
                if len(summary["errors"]) < 10:
                    summary["errors"].append(redact_secrets(msg))

            for ref in unique_refs:
                prov = str(ref.provider or "unknown").lower()
                bucket = summary["by_provider"].setdefault(
                    prov, {"attempted": 0, "deleted": 0, "failed": 0}
                )
                summary["attempted"] += 1
                bucket["attempted"] += 1

                adapter = adapters.get(prov)
                if adapter is None or (
                    prov == "discord" and prov not in overrides and prov not in relay_providers_needed and ref.destination_alias not in need_discord
                ) or (
                    prov == "telegram" and prov not in overrides and prov not in relay_providers_needed and ref.destination_alias not in need_tg
                ):
                    summary["failed"] += 1
                    bucket["failed"] += 1
                    _record_err(
                        f"{prov}:{ref.destination_alias} credentials not configured for remote delete."
                    )
                    continue

                try:
                    res = await adapter.delete(ref)
                    if res.ok:
                        summary["deleted"] += 1
                        bucket["deleted"] += 1
                    else:
                        summary["failed"] += 1
                        bucket["failed"] += 1
                        err_txt = (
                            res.error.message
                            if res.error is not None and res.error.message
                            else f"HTTP {res.status_code}"
                        )
                        _record_err(f"{prov}:{ref.destination_alias} delete failed: {err_txt}")
                except Exception as exc:
                    summary["failed"] += 1
                    bucket["failed"] += 1
                    _record_err(f"{prov}:{ref.destination_alias} delete error: {type(exc).__name__}: {exc}")
        finally:
            for adapter in adapters_to_close:
                try:
                    await adapter.aclose()
                except Exception:
                    pass

        return summary

    def permanent_delete_transfer(
        self, transfer_id: str, *, confirm: bool = False
    ) -> dict[str, Any]:
        if not confirm:
            return {
                "ok": False,
                "status_code": 400,
                "error": "Explicit confirmation (confirm=true) is required for permanent deletion.",
            }
        tid = transfer_id.strip()
        if not tid:
            return {"ok": False, "status_code": 400, "error": "transfer_id is required."}
        if tid in self.active_transfer_ids():
            return {
                "ok": False,
                "status_code": 409,
                "error": "Cannot permanently delete an active transfer.",
            }
        existing = self.history.get_by_id(tid)
        if existing is None:
            return {"ok": False, "status_code": 404, "error": "Transfer not found."}
        if not existing.get("deleted_at"):
            return {
                "ok": False,
                "status_code": 400,
                "error": "Move the file to the Recycle Bin before permanent deletion.",
            }

        raw_mf = existing.get("manifest_path")
        mf_path = Path(str(raw_mf)) if raw_mf else (self.work_dir / tid / "manifest.json")
        if not mf_path.is_file():
            mf_path = self.work_dir / tid / "manifest.json"
        remote_summary = asyncio.run(self._delete_remote_chunks(mf_path))

        try:
            removed = self.history.delete_permanently(tid)
        except LookupError as exc:
            return {"ok": False, "status_code": 404, "error": str(exc)}
        except ValueError as exc:
            return {"ok": False, "status_code": 400, "error": str(exc)}

        local_removed = False
        try:
            work_root = self.work_dir.resolve()
            tx_dir = (work_root / tid).resolve()
            if (
                tx_dir != work_root
                and tx_dir.is_dir()
                and _path_under(tx_dir, work_root)
            ):
                shutil.rmtree(tx_dir)
                local_removed = True
        except OSError:
            local_removed = False

        remote_deleted = bool(remote_summary["attempted"] > 0 and remote_summary["failed"] == 0)
        return {
            "ok": True,
            "transfer_id": tid,
            "filename": removed.get("filename", tid),
            "local_workspace_removed": local_removed,
            "remote_deleted": remote_deleted,
            "remote_delete_summary": remote_summary,
            "trash_count": self.history.count_trash(),
            "provider_limitations": PROVIDER_DELETION_LIMITATIONS,
        }

    def empty_trash(self, *, confirm: bool = False) -> dict[str, Any]:
        if not confirm:
            return {
                "ok": False,
                "status_code": 400,
                "error": "Explicit confirmation (confirm=true) is required to empty the Recycle Bin.",
            }
        trashed = self.history.query(only_deleted=True, limit=500)
        deleted_count = 0
        skipped_active = 0
        agg_attempted = 0
        agg_deleted = 0
        agg_failed = 0
        agg_by_provider: dict[str, dict[str, int]] = {}
        agg_errors: list[str] = []
        for r in trashed:
            res = self.permanent_delete_transfer(str(r["transfer_id"]), confirm=True)
            if res.get("ok"):
                deleted_count += 1
                rs = res.get("remote_delete_summary") or {}
                agg_attempted += int(rs.get("attempted") or 0)
                agg_deleted += int(rs.get("deleted") or 0)
                agg_failed += int(rs.get("failed") or 0)
                for p, counts in (rs.get("by_provider") or {}).items():
                    pb = agg_by_provider.setdefault(p, {"attempted": 0, "deleted": 0, "failed": 0})
                    pb["attempted"] += int(counts.get("attempted") or 0)
                    pb["deleted"] += int(counts.get("deleted") or 0)
                    pb["failed"] += int(counts.get("failed") or 0)
                for err in rs.get("errors") or []:
                    if len(agg_errors) < 10:
                        agg_errors.append(str(err))
            elif res.get("status_code") == 409:
                skipped_active += 1
        return {
            "ok": True,
            "deleted_count": deleted_count,
            "skipped_active": skipped_active,
            "remote_deleted": bool(agg_attempted > 0 and agg_failed == 0),
            "remote_delete_summary": {
                "attempted": agg_attempted,
                "deleted": agg_deleted,
                "failed": agg_failed,
                "by_provider": agg_by_provider,
                "errors": agg_errors,
            },
            "trash_count": self.history.count_trash(),
            "provider_limitations": PROVIDER_DELETION_LIMITATIONS,
        }

    def export_backup(
        self,
        *,
        include_trash: bool = False,
        include_settings: bool = True,
    ) -> dict[str, Any]:
        return export_catalog_backup(
            history=self.history,
            settings_store=self.settings_store,
            work_dir=self.work_dir,
            include_trash=include_trash,
            include_settings=include_settings,
        )

    def validate_backup(self, raw: Any) -> dict[str, Any]:
        return validate_catalog_backup(raw)

    def restore_backup(
        self,
        raw: Any,
        *,
        restore_settings: bool = False,
        conflict_policy: str = "skip",
    ) -> dict[str, Any]:
        return restore_catalog_backup(
            raw,
            history=self.history,
            settings_store=self.settings_store,
            work_dir=self.work_dir,
            restore_settings=restore_settings,
            conflict_policy=conflict_policy,
        )

    def get_library(
        self,
        *,
        search: str = "",
        state: str = "",
        category: str = "",
        collection_id: str = "",
        file_type: str = "",
        date_range: str = "",
        date_from: str = "",
        date_to: str = "",
        size_range: str = "",
        min_size: int | None = None,
        max_size: int | None = None,
        favorites_only: bool = False,
        recent_only: bool = False,
        sort: str = "newest",
    ) -> list[dict[str, Any]]:
        ft_filter = file_type.strip().lower()
        use_ft_filter = ft_filter in _VALID_FILE_TYPES
        rows = self.history.query(
            search=search,
            state=state,
            category=category,
            collection_id=collection_id,
            date_range=date_range,
            date_from=date_from,
            date_to=date_to,
            size_range=size_range,
            min_size=min_size,
            max_size=max_size,
            favorites_only=favorites_only,
            recent_only=False if use_ft_filter else recent_only,
            sort=sort,
            limit=500 if use_ft_filter else 100,
        )
        col_map = {c["collection_id"]: c for c in self.history.list_collections()}
        out: list[dict[str, Any]] = []
        cap = 20 if recent_only else 100
        for r in rows:
            ft_info = classify_file(str(r.get("filename", "")))
            if use_ft_filter:
                cat = ft_info.get("category", "file")
                if ft_filter == "other":
                    if cat != "file":
                        continue
                elif cat != ft_filter:
                    continue
            out_p = r.get("output_path")
            mf_p = r.get("manifest_path")
            r["has_local_output"] = bool(out_p and Path(out_p).is_file())
            r["can_retrieve"] = bool(r.get("state") == "verified" and r["has_local_output"])
            r["can_retrieve_remote"] = bool(
                r.get("state") in ("uploaded", "downloaded", "verified", "failed")
                and mf_p
                and Path(mf_p).is_file()
                and not r["has_local_output"]
            )
            expected = int(r.get("chunk_count") or 0)
            present = 0
            if mf_p and Path(mf_p).is_file():
                try:
                    mf = load_manifest(Path(mf_p))
                    expected = mf.chunk_count
                    present = sum(1 for c in mf.chunks if c.remote_refs)
                except Exception:
                    pass
            r["remote_refs_expected"] = expected
            r["remote_refs_present"] = present
            r["availability_state"] = r.get("availability_state") or "unknown"
            r["last_retrieved_at"] = r.get("last_retrieved_at")
            r["is_favorite"] = bool(r.get("is_favorite"))
            cid = r.get("collection_id") or None
            col = col_map.get(cid) if cid else None
            r["collection_id"] = col["collection_id"] if col else None
            r["collection_name"] = col["name"] if col else ""
            r["collection_path"] = col["path_label"] if col else ""
            r["file_type"] = ft_info
            tone, label = _availability_summary(r)
            r["availability_tone"] = tone
            r["availability_label"] = label
            self._enrich_availability_fields(r)
            out.append(r)
            if len(out) >= cap:
                break
        return out

    def get_library_item(self, transfer_id: str) -> dict[str, Any] | None:
        rec = self.history.get_by_id(transfer_id)
        if rec is None:
            return None
        out_p = rec.get("output_path")
        mf_path_raw = rec.get("manifest_path")
        rec["has_local_output"] = bool(out_p and Path(out_p).is_file())
        rec["can_retrieve"] = bool(rec.get("state") == "verified" and rec["has_local_output"])
        rec["can_retrieve_remote"] = bool(
            rec.get("state") in ("uploaded", "downloaded", "verified", "failed")
            and mf_path_raw
            and Path(mf_path_raw).is_file()
            and not rec["has_local_output"]
        )
        rec["is_favorite"] = bool(rec.get("is_favorite"))
        cid = rec.get("collection_id") or None
        col = self.history.get_collection(cid) if cid else None
        rec["collection_id"] = col["collection_id"] if col else None
        rec["collection_name"] = col["name"] if col else ""
        rec["collection_path"] = col["path_label"] if col else ""
        rec["availability_state"] = rec.get("availability_state") or "unknown"
        rec["file_type"] = classify_file(str(rec.get("filename", "")))
        tone, label = _availability_summary(rec)
        rec["availability_tone"] = tone
        rec["availability_label"] = label
        self._enrich_availability_fields(rec)
        chunk_avail_map = self.history.get_chunk_availability(transfer_id)
        missing_refs: list[int] = []
        chunk_summary: dict[str, int] = {}
        manifest_error: str | None = None
        provider_dist: dict[tuple[str, str], dict[str, Any]] = {}
        chunk_details: list[dict[str, Any]] = []
        chunks_total = int(rec.get("chunk_count") or 0)
        chunks_with_refs = 0
        max_detail_chunks = 200
        chunks_truncated = False
        chunk_map_preview: dict[str, Any] | None = None
        diversity_info: dict[str, Any] | None = None
        if mf_path_raw and Path(mf_path_raw).is_file():
            try:
                mf = load_manifest(Path(mf_path_raw))
                chunks_total = int(mf.chunk_count)
                relay_url_cur = self.effective_relay_url()
                access_map: dict[str, str] = {}
                if relay_url_cur:
                    for dest_meta in self.get_destinations():
                        did = str(dest_meta.get("id") or "")
                        if dest_meta.get("via_relay"):
                            access_map[did] = f"relay:{relay_url_cur}"
                        else:
                            access_map[did] = f"direct:{str(dest_meta.get('provider') or '').lower()}"
                diversity_info = analyze_manifest_diversity(mf, route_access_map=access_map)
                chunk_map_preview = build_chunk_map(
                    mf,
                    chunk_availability=chunk_avail_map,
                    transfer_state=str(rec.get("state") or ""),
                    offset=0,
                    limit=64,
                    include_technical=False,
                )
                for c in mf.chunks:
                    st = str(c.state)
                    chunk_summary[st] = chunk_summary.get(st, 0) + 1
                    has_ref = bool(c.remote_refs)
                    if has_ref:
                        chunks_with_refs += 1
                    else:
                        missing_refs.append(c.chunk_id)
                    dest_labels: list[str] = []
                    for ref in c.remote_refs:
                        p_name = str(ref.provider or "unknown").lower()
                        d_alias = str(ref.destination_alias or "unknown")
                        dest_labels.append(f"{p_name}:{d_alias}")
                        pd_key = (p_name, d_alias)
                        pd_entry = provider_dist.setdefault(
                            pd_key,
                            {
                                "provider": p_name,
                                "destination_alias": d_alias,
                                "chunk_count": 0,
                                "bytes": 0,
                            },
                        )
                        pd_entry["chunk_count"] += 1
                        pd_entry["bytes"] += int(c.size_bytes or 0)
                    if len(chunk_details) < max_detail_chunks:
                        sha_val = str(c.sha256 or "")
                        ca = chunk_avail_map.get(int(c.chunk_id))
                        chunk_details.append(
                            {
                                "chunk_id": int(c.chunk_id),
                                "size_bytes": int(c.size_bytes or 0),
                                "state": st,
                                "sha256_prefix": sha_val[:12] if sha_val else "",
                                "has_remote_ref": has_ref,
                                "destinations": dest_labels,
                                "availability_status": ca["status"] if ca else "not_checked",
                                "availability_message": ca["message"] if ca else "",
                                "availability_error_code": ca["error_code"] if ca else "",
                                "availability_checked_at": ca["checked_at"] if ca else None,
                            }
                        )
                    else:
                        chunks_truncated = True
            except Exception as exc:
                manifest_error = redact_secrets(f"{type(exc).__name__}: {exc}")
                chunk_map_preview = build_missing_manifest_chunk_map(
                    transfer_id=str(rec.get("transfer_id") or tid),
                    filename=str(rec.get("filename") or tid),
                    size_bytes=int(rec.get("size_bytes") or 0),
                    chunk_size_bytes=int(rec.get("chunk_size_bytes") or 0),
                    chunk_count=int(rec.get("chunk_count") or 0),
                    transfer_state=str(rec.get("state") or ""),
                    reason=manifest_error,
                    offset=0,
                    limit=64,
                    include_technical=False,
                )
        else:
            missing_reason = (
                "Manifest file path is not recorded."
                if not mf_path_raw
                else "Manifest file not found on disk."
            )
            chunk_map_preview = build_missing_manifest_chunk_map(
                transfer_id=str(rec.get("transfer_id") or tid),
                filename=str(rec.get("filename") or tid),
                size_bytes=int(rec.get("size_bytes") or 0),
                chunk_size_bytes=int(rec.get("chunk_size_bytes") or 0),
                chunk_count=int(rec.get("chunk_count") or 0),
                transfer_state=str(rec.get("state") or ""),
                reason=missing_reason,
                offset=0,
                limit=64,
                include_technical=False,
            )

        raw_state = str(rec.get("state") or "").lower()
        if raw_state == "verified" and rec["has_local_output"]:
            ver_status, ver_tone, ver_label = ("verified", "ok", "SHA-256 verified locally")
        elif raw_state == "verified":
            ver_status, ver_tone, ver_label = (
                "verified_remote_only",
                "ok",
                "Previously verified (local copy removed)",
            )
        elif raw_state == "uploaded":
            ver_status, ver_tone, ver_label = (
                "uploaded",
                "ok",
                "Uploaded (SHA-256 verified on download)",
            )
        elif raw_state in ("paused", "interrupted"):
            ver_status, ver_tone, ver_label = ("incomplete", "warn", "Incomplete transfer")
        else:
            ver_status, ver_tone, ver_label = ("failed", "err", "Not verified / needs attention")

        rec["dates"] = {
            "created_at": rec.get("created_at"),
            "updated_at": rec.get("updated_at"),
            "last_retrieved_at": rec.get("last_retrieved_at"),
        }
        rec["verification"] = {
            "status": ver_status,
            "tone": ver_tone,
            "label": ver_label,
            "whole_file_sha256": rec.get("whole_file_sha256"),
            "bytes_uploaded": int(rec.get("bytes_uploaded") or 0),
            "bytes_downloaded": int(rec.get("bytes_downloaded") or 0),
            "bytes_verified": int(rec.get("bytes_verified") or 0),
        }
        rec["providers_used"] = sorted(
            provider_dist.values(), key=lambda x: (x["provider"], x["destination_alias"])
        )
        rec["chunks"] = chunk_details
        rec["chunks_total"] = chunks_total
        rec["chunks_with_refs"] = chunks_with_refs
        rec["chunks_truncated"] = chunks_truncated
        rec["chunk_summary"] = chunk_summary
        rec["missing_remote_ref_chunks"] = missing_refs
        rec["manifest_error"] = manifest_error
        rec["chunk_map_preview"] = chunk_map_preview
        rec["diversity"] = diversity_info
        return rec

    def get_chunk_map(
        self,
        transfer_id: str,
        *,
        offset: int = 0,
        limit: int = 128,
        group_size: int | None = None,
        provider_filter: str = "",
        state_filter: str = "",
        include_technical: bool = True,
    ) -> dict[str, Any]:
        """Return secret-free grouped/windowed chunk map from actual recorded manifest."""
        tid = transfer_id.strip()
        rec = self.history.get_by_id(tid)
        if rec is None:
            return {"ok": False, "status_code": 404, "error": "Transfer not found."}
        mf_raw = rec.get("manifest_path")
        if not mf_raw or not Path(str(mf_raw)).is_file():
            reason = (
                "Manifest file path is not recorded."
                if not mf_raw
                else "Manifest file not found for this transfer."
            )
            cmap = build_missing_manifest_chunk_map(
                transfer_id=tid,
                filename=str(rec.get("filename") or tid),
                size_bytes=int(rec.get("size_bytes") or 0),
                chunk_size_bytes=int(rec.get("chunk_size_bytes") or 0),
                chunk_count=int(rec.get("chunk_count") or 0),
                transfer_state=str(rec.get("state") or ""),
                reason=reason,
                offset=offset,
                limit=limit,
                group_size=group_size,
                provider_filter=provider_filter,
                state_filter=state_filter,
                include_technical=include_technical,
            )
            return {"ok": True, "chunk_map": cmap}
        try:
            mf = load_manifest(Path(str(mf_raw)))
        except Exception as exc:
            reason = redact_secrets(f"Could not read manifest ({type(exc).__name__}: {exc}).")
            cmap = build_missing_manifest_chunk_map(
                transfer_id=tid,
                filename=str(rec.get("filename") or tid),
                size_bytes=int(rec.get("size_bytes") or 0),
                chunk_size_bytes=int(rec.get("chunk_size_bytes") or 0),
                chunk_count=int(rec.get("chunk_count") or 0),
                transfer_state=str(rec.get("state") or ""),
                reason=reason,
                offset=offset,
                limit=limit,
                group_size=group_size,
                provider_filter=provider_filter,
                state_filter=state_filter,
                include_technical=include_technical,
            )
            return {"ok": True, "chunk_map": cmap}
        chunk_avail = self.history.get_chunk_availability(tid)
        cmap = build_chunk_map(
            mf,
            chunk_availability=chunk_avail,
            transfer_state=str(rec.get("state") or ""),
            offset=offset,
            limit=limit,
            group_size=group_size,
            provider_filter=provider_filter,
            state_filter=state_filter,
            include_technical=include_technical,
        )
        return {"ok": True, "chunk_map": cmap}

    def get_visualizer_live_snapshot(self) -> dict[str, Any]:
        """Return strictly labeled live/mock transfer telemetry snapshot for Admin visualizer."""
        return build_live_telemetry_snapshot(
            active_status=self.get_status(),
            destinations=self.get_destinations(),
        )

    def import_manifest(self, raw: dict[str, Any], *, category: str = "") -> dict[str, Any]:
        mf = TransferManifest.from_dict(raw)
        tx_dir = self.work_dir / mf.transfer_id
        tx_dir.mkdir(parents=True, exist_ok=True)
        mf_path = tx_dir / "manifest.json"
        mf_path.write_text(json.dumps(mf.to_dict(), indent=2) + "\n", encoding="utf-8")
        missing_refs = [c.chunk_id for c in mf.chunks if not c.remote_refs]
        honest_state = str(mf.state)
        if honest_state == "verified" and missing_refs:
            honest_state = "interrupted"
        record = {
            "transfer_id": mf.transfer_id,
            "filename": mf.original_filename,
            "size_bytes": mf.size_bytes,
            "chunk_size_bytes": mf.chunk_size_bytes,
            "chunk_count": mf.chunk_count,
            "policy": "imported",
            "mode": "imported",
            "state": honest_state,
            "bytes_uploaded": sum(c.size_bytes for c in mf.chunks if c.remote_refs),
            "bytes_downloaded": 0,
            "bytes_verified": 0,
            "whole_file_sha256": mf.whole_file_sha256,
            "output_path": None,
            "manifest_path": str(mf_path),
            "error": (f"Missing remote references for {len(missing_refs)} chunk(s)." if missing_refs else None),
            "category": category.strip()[:64],
            "created_at": mf.created_at,
            "updated_at": utc_now_iso(),
        }
        self.history.upsert(record)
        return {"ok": True, "transfer_id": mf.transfer_id, "state": honest_state, "missing_remote_ref_chunks": missing_refs}

    def active_transfer_ids(self) -> set[str]:
        ids: set[str] = set()
        with self._lock:
            job = self._active_job
            if job is not None and job.state in ("created", "splitting", "uploading", "downloading", "verifying"):
                ids.add(job.transfer_id)
        for j in self.batch_queue.list_jobs():
            if j["state"] in ("queued", "running") and j.get("transfer_id"):
                ids.add(j["transfer_id"])
        return ids

    def _extract_job_chunk_snapshot(self, job: TransferJob) -> tuple[int, int, dict[str, int], int]:
        """Read confirmed chunk counts, destination breakdown, and confirmed bytes."""
        if job.manifest_path.is_file():
            try:
                mf_final = load_manifest(job.manifest_path)
                completed_chunks = 0
                confirmed_bytes = 0
                total_chunks_final = mf_final.chunk_count
                per_dest_final: dict[str, int] = {}
                for c in mf_final.chunks:
                    if c.remote_refs:
                        completed_chunks += 1
                        confirmed_bytes += int(c.size_bytes)
                    for ref in c.remote_refs:
                        rk = f"{ref.provider}:{ref.destination_alias}"
                        per_dest_final[rk] = per_dest_final.get(rk, 0) + 1
                return completed_chunks, total_chunks_final, per_dest_final, confirmed_bytes
            except Exception:
                pass
        completed_chunks = sum(
            1 for c in job.chunks_state if c.get("destinations") or c.get("state") in ("uploaded", "verified")
        )
        total_chunks_final = job.chunk_count or _compute_total_chunks(job.size_bytes, job.chunk_size_bytes)
        return completed_chunks, total_chunks_final, dict(job.per_destination_chunks), int(job.bytes_uploaded)

    def get_batch_status(self) -> dict[str, Any]:
        jobs = self.batch_queue.list_jobs()
        with self._lock:
            active = self._active_job
            active_tid = active.transfer_id if active is not None else None
            active_state = active.state if active is not None else None
            active_up = int(active.bytes_uploaded) if active is not None else 0
            active_dl = int(active.bytes_downloaded) if active is not None else 0
            active_mbps = round(active.throughput_mbps, 2) if active is not None else 0.0
            active_eta = (
                active.eta_seconds if active.eta_seconds is not None else active.compute_eta_seconds()
            ) if active is not None else None
            active_chunk_count = int(active.chunk_count) if active is not None else 0
            active_chunks_snapshot = list(active.chunks_state) if active is not None else []
            active_per_dest = dict(active.per_destination_chunks) if active is not None else {}

        batch_mbps = 0.0
        public_jobs: list[dict[str, Any]] = []
        for j in jobs:
            raw_state = str(j["state"])
            size = int(j.get("size_bytes") or 0)
            if raw_state == "running" and active_tid and active_tid == j.get("transfer_id"):
                j["bytes_uploaded"] = max(int(j.get("bytes_uploaded") or 0), active_up)
                j["bytes_downloaded"] = max(int(j.get("bytes_downloaded") or 0), active_dl)
                j["throughput_mbps"] = active_mbps
                j["eta_seconds"] = active_eta
                live_completed = sum(
                    1
                    for c in active_chunks_snapshot
                    if c.get("destinations") or c.get("state") in ("uploaded", "verified")
                )
                j["completed_chunks"] = max(int(j.get("completed_chunks") or 0), live_completed)
                if active_chunk_count > 0:
                    j["total_chunks"] = active_chunk_count
                if active_per_dest:
                    j["per_destination_chunks"] = dict(active_per_dest)
                if active_mbps > 0:
                    batch_mbps = active_mbps
                j["display_state"] = (
                    active_state
                    if active_state in ("splitting", "uploading", "downloading", "verifying")
                    else "uploading"
                )
            else:
                j["throughput_mbps"] = 0.0
                j["eta_seconds"] = None
                if raw_state == "verified":
                    j["display_state"] = "completed"
                elif raw_state == "running":
                    j["display_state"] = "uploading"
                else:
                    j["display_state"] = raw_state

            if raw_state in ("uploaded", "verified"):
                j["percent"] = 100.0
            elif size > 0:
                j["percent"] = min(100.0, round((int(j.get("bytes_uploaded") or 0) / size) * 100.0, 1))
            else:
                j["percent"] = None

            j["can_pause"] = raw_state in ("queued", "running")
            j["can_resume"] = raw_state == "paused"
            j["can_retry"] = raw_state in ("failed", "cancelled")
            j["can_cancel"] = raw_state in ("queued", "running", "paused")
            j.pop("source_path", None)
            public_jobs.append(j)

        summary = self.batch_queue.aggregate_summary(public_jobs)
        summary["throughput_mbps"] = batch_mbps
        remaining = max(0, int(summary["total_bytes"]) - int(summary["bytes_uploaded"]))
        if batch_mbps > 0 and remaining > 0:
            rate_bps = (batch_mbps * 1_000_000.0) / 8.0
            summary["eta_seconds"] = round(remaining / rate_bps, 1) if rate_bps > 0 else None
        else:
            summary["eta_seconds"] = None
        return {
            "summary": summary,
            "batches": self.batch_queue.group_batches(public_jobs),
            "jobs": public_jobs,
            "updated_at": utc_now_iso(),
        }

    def enqueue_batch(
        self,
        *,
        source_paths: list[str],
        destinations: list[str],
        chunk_size_bytes: int = 256 * 1024,
        policy: str = "tams",
        replication_factor: int = 1,
        replication_policy: str = "default",
        submission_id: str | None = None,
    ) -> dict[str, Any]:
        cleaned = [str(p).strip() for p in source_paths if str(p).strip()]
        if not cleaned:
            return {"ok": False, "error": "Provide at least one file path to enqueue."}
        if not destinations:
            return {"ok": False, "error": "Select at least one destination."}
        norm_rep_policy = normalize_replication_policy(replication_policy)
        eff_rf = max(2, int(replication_factor)) if norm_rep_policy == "provider_diverse" else max(1, int(replication_factor))
        if norm_rep_policy == "provider_diverse":
            distinct_provs = {str(d).split(":", 1)[0].strip().lower() for d in destinations if str(d).strip()}
            if len(distinct_provs) < eff_rf:
                return {
                    "ok": False,
                    "status_code": 400,
                    "error": (
                        f"Provider-diverse replication (R={eff_rf}) requires at least {eff_rf} distinct storage providers "
                        f"among selected destinations (got {len(distinct_provs)}: {sorted(distinct_provs)}). "
                        "Multiple aliases on one provider do not count."
                    ),
                }
        if submission_id is not None:
            try:
                submission_id = uuid.UUID(submission_id).hex
            except (AttributeError, ValueError):
                return {"ok": False, "error": "Invalid upload submission ID."}
        try:
            created = self.batch_queue.enqueue_many(
                source_paths=cleaned,
                destinations=destinations,
                chunk_size_bytes=chunk_size_bytes,
                policy=policy,
                replication_factor=eff_rf,
                replication_policy=norm_rep_policy,
                submission_id=submission_id,
            )
        except ValueError as exc:
            return {"ok": False, "status_code": 409, "error": str(exc)}
        self._ensure_batch_worker()
        return {"ok": True, "enqueued": len(created), "jobs": created, "summary": self.batch_queue.aggregate_summary()}

    def pause_batch_job(self, job_id: str) -> dict[str, Any]:
        rec = self.batch_queue.get_job(job_id)
        if rec is None:
            return {"ok": False, "error": "Batch job not found."}
        if rec["state"] in ("verified", "cancelled"):
            return {"ok": False, "error": f"Cannot pause job in state {rec['state']!r}."}
        evs = self._batch_job_events.get(job_id)
        if evs is not None:
            cancel_ev, pause_ev = evs
            pause_ev.set()
            cancel_ev.set()
        self.batch_queue.update_job(job_id, state="paused", error=None)
        return {"ok": True, "job_id": job_id, "state": "paused"}

    def cancel_batch_job(self, job_id: str) -> dict[str, Any]:
        rec = self.batch_queue.get_job(job_id)
        if rec is None:
            return {"ok": False, "error": "Batch job not found."}
        if rec["state"] == "verified":
            return {"ok": False, "error": "Verified job cannot be cancelled."}
        evs = self._batch_job_events.get(job_id)
        if evs is not None:
            cancel_ev, _ = evs
            cancel_ev.set()
        self.batch_queue.update_job(job_id, state="cancelled", error="Cancelled by user.")
        return {"ok": True, "job_id": job_id, "state": "cancelled"}

    def resume_batch_job(self, job_id: str) -> dict[str, Any]:
        rec = self.batch_queue.get_job(job_id)
        if rec is None:
            return {"ok": False, "error": "Batch job not found."}
        if rec["state"] == "verified":
            return {"ok": True, "job_id": job_id, "state": "verified"}
        src_path = Path(rec["source_path"])
        if not src_path.is_file():
            self.batch_queue.update_job(job_id, state="failed", error="Source file missing on resume.")
            return {"ok": False, "error": "Source file missing on resume."}
        refreshed_size = src_path.stat().st_size
        self.batch_queue.update_job(
            job_id,
            state="queued",
            size_bytes=refreshed_size,
            total_chunks=_compute_total_chunks(refreshed_size, int(rec["chunk_size_bytes"])),
            error=None,
        )
        self._ensure_batch_worker()
        return {"ok": True, "job_id": job_id, "state": "queued"}

    def retry_batch_job(self, job_id: str) -> dict[str, Any]:
        rec = self.batch_queue.get_job(job_id)
        if rec is None:
            return {"ok": False, "status_code": 404, "error": "Batch job not found."}
        if rec["state"] in ("running", "queued", "uploaded", "verified"):
            return {
                "ok": False,
                "status_code": 400,
                "error": f"Cannot retry job in state {rec['state']!r}.",
            }
        src_path = Path(rec["source_path"])
        if not src_path.is_file():
            self.batch_queue.update_job(job_id, state="failed", error="Source file missing on retry.")
            return {"ok": False, "status_code": 400, "error": "Source file missing on retry."}
        refreshed_size = src_path.stat().st_size
        self.batch_queue.update_job(
            job_id,
            state="queued",
            size_bytes=refreshed_size,
            total_chunks=_compute_total_chunks(refreshed_size, int(rec["chunk_size_bytes"])),
            error=None,
        )
        self._ensure_batch_worker()
        return {"ok": True, "job_id": job_id, "state": "queued"}

    def retry_active_transfer(self) -> dict[str, Any]:
        with self._lock:
            job = self._active_job
        if job is None or job.state not in ("failed", "cancelled", "interrupted", "paused"):
            return {"ok": False, "status_code": 400, "error": "No failed or interrupted transfer to retry."}
        if not job.source_path.is_file():
            return {"ok": False, "status_code": 400, "error": f"Source file missing: {job.filename}"}
        return self.start_transfer(
            source_path=str(job.source_path),
            destinations=list(job.destinations),
            chunk_size_bytes=job.chunk_size_bytes,
            policy=job.policy,
            replication_factor=job.replication_factor,
            replication_policy=job.replication_policy,
            verify_round_trip=job.verify_round_trip,
            resume=True,
        )

    def get_transfer_center_status(self) -> dict[str, Any]:
        """Return unified queue snapshot for the dedicated Transfer Center view."""
        batch = self.get_batch_status()
        jobs = batch["jobs"]
        batch_tids = {str(j.get("transfer_id")) for j in jobs if j.get("transfer_id")}
        st = self.get_status()

        active_transfer: dict[str, Any] | None = None
        if st.get("active"):
            tid = str(st.get("transfer_id") or "")
            if tid and tid not in batch_tids:
                raw_st = str(st.get("state") or "idle").lower()
                size = int(st.get("size_bytes") or 0)
                up = int(st.get("bytes_uploaded") or 0)
                dl = int(st.get("bytes_downloaded") or 0)
                ver = int(st.get("bytes_verified") or 0)
                if raw_st in ("uploaded", "verified"):
                    pct: float | None = 100.0
                elif size > 0:
                    done = dl if raw_st == "downloading" else up
                    pct = min(100.0, round((done / size) * 100.0, 1))
                else:
                    pct = None
                active_transfer = {
                    "transfer_id": tid,
                    "filename": str(st.get("filename") or ""),
                    "size_bytes": size,
                    "state": raw_st,
                    "display_state": "completed" if raw_st == "verified" else raw_st,
                    "bytes_uploaded": up,
                    "bytes_downloaded": dl,
                    "bytes_verified": ver,
                    "percent": pct,
                    "throughput_mbps": round(float(st.get("throughput_mbps") or 0.0), 2),
                    "eta_seconds": st.get("eta_seconds"),
                    "error": st.get("error"),
                    "per_destination_chunks": dict(st.get("chunks_per_destination") or {}),
                    "can_pause": raw_st in ("created", "splitting", "uploading", "downloading", "verifying"),
                    "can_resume": raw_st == "paused",
                    "can_retry": raw_st in ("failed", "cancelled", "interrupted"),
                    "can_cancel": raw_st in ("created", "splitting", "uploading", "downloading", "verifying", "paused"),
                }

        with self._lock:
            dl_tids = sorted(self._in_flight_retrievals)
        active_downloads: list[dict[str, Any]] = []
        for dtid in dl_tids:
            if active_transfer and active_transfer["transfer_id"] == dtid:
                continue
            rec = self.history.get_by_id(dtid)
            active_downloads.append(
                {
                    "transfer_id": dtid,
                    "filename": str((rec or {}).get("filename") or dtid),
                    "size_bytes": int((rec or {}).get("size_bytes") or 0),
                    "state": "downloading",
                    "display_state": "downloading",
                    "can_cancel": False,
                    "cancel_note": "Cancellation is not supported while verifying a local download.",
                }
            )

        counts = {
            "active": 0,
            "queued": 0,
            "paused": 0,
            "failed": 0,
            "completed": 0,
            "total": len(jobs) + (1 if active_transfer else 0) + len(active_downloads),
        }
        for j in jobs:
            jst = str(j.get("state") or "")
            if jst == "running":
                counts["active"] += 1
            elif jst == "queued":
                counts["queued"] += 1
            elif jst == "paused":
                counts["paused"] += 1
            elif jst in ("failed", "cancelled"):
                counts["failed"] += 1
            elif jst in ("uploaded", "verified"):
                counts["completed"] += 1
        if active_transfer:
            ast = active_transfer["state"]
            if ast in ("created", "splitting", "uploading", "downloading", "verifying"):
                counts["active"] += 1
            elif ast == "paused":
                counts["paused"] += 1
            elif ast in ("failed", "cancelled", "interrupted"):
                counts["failed"] += 1
            elif ast in ("uploaded", "verified"):
                counts["completed"] += 1
        counts["active"] += len(active_downloads)

        return {
            "ok": True,
            "summary": batch["summary"],
            "batches": batch["batches"],
            "counts": counts,
            "active_transfer": active_transfer,
            "active_downloads": active_downloads,
            "jobs": jobs,
            "updated_at": batch["updated_at"],
        }

    def pause_all_transfers(self) -> dict[str, Any]:
        paused_jobs = 0
        paused_active = False
        batch_tids = set()
        for j in self.batch_queue.list_jobs():
            if j.get("transfer_id"):
                batch_tids.add(str(j["transfer_id"]))
            if j.get("state") in ("queued", "running"):
                res = self.pause_batch_job(j["job_id"])
                if res.get("ok"):
                    paused_jobs += 1
        with self._lock:
            active = self._active_job
        if (
            active is not None
            and active.transfer_id not in batch_tids
            and active.state in ("created", "splitting", "uploading", "downloading", "verifying")
        ):
            res_a = self.pause()
            paused_active = bool(res_a.get("ok"))
        return {"ok": True, "paused_jobs": paused_jobs, "paused_active": paused_active}

    def resume_all_transfers(self) -> dict[str, Any]:
        resumed_jobs = 0
        failed_jobs = 0
        batch_tids = set()
        for j in self.batch_queue.list_jobs():
            if j.get("transfer_id"):
                batch_tids.add(str(j["transfer_id"]))
            if j.get("state") == "paused":
                res = self.resume_batch_job(j["job_id"])
                if res.get("ok"):
                    resumed_jobs += 1
                else:
                    failed_jobs += 1
        resumed_active = False
        with self._lock:
            active = self._active_job
        if active is not None and active.transfer_id not in batch_tids and active.state == "paused":
            res_a = self.start_transfer(
                source_path=str(active.source_path),
                destinations=list(active.destinations),
                chunk_size_bytes=active.chunk_size_bytes,
                policy=active.policy,
                replication_factor=active.replication_factor,
                replication_policy=active.replication_policy,
                verify_round_trip=active.verify_round_trip,
                resume=True,
            )
            resumed_active = bool(res_a.get("ok"))
            if not resumed_active:
                failed_jobs += 1
        return {
            "ok": True,
            "resumed_jobs": resumed_jobs,
            "resumed_active": resumed_active,
            "failed_jobs": failed_jobs,
        }

    def retry_failed_transfers(self) -> dict[str, Any]:
        retried_jobs = 0
        skipped_jobs = 0
        batch_tids = set()
        for j in self.batch_queue.list_jobs():
            if j.get("transfer_id"):
                batch_tids.add(str(j["transfer_id"]))
            if j.get("state") in ("failed", "cancelled"):
                res = self.retry_batch_job(j["job_id"])
                if res.get("ok"):
                    retried_jobs += 1
                else:
                    skipped_jobs += 1
        retried_active = False
        with self._lock:
            active = self._active_job
        if (
            active is not None
            and active.transfer_id not in batch_tids
            and active.state in ("failed", "cancelled", "interrupted")
        ):
            res_a = self.retry_active_transfer()
            retried_active = bool(res_a.get("ok"))
            if not retried_active:
                skipped_jobs += 1
        return {
            "ok": True,
            "retried_jobs": retried_jobs,
            "retried_active": retried_active,
            "skipped_jobs": skipped_jobs,
        }

    def clear_finished_transfers(self) -> dict[str, Any]:
        cleared = self.batch_queue.clear_finished()
        return {"ok": True, "cleared": cleared}

    def _ensure_batch_worker(self) -> None:
        with self._lock:
            if self._batch_worker_running:
                return
            self._batch_worker_running = True
        t = threading.Thread(target=self._batch_worker_loop, daemon=True)
        t.start()

    def _batch_worker_loop(self) -> None:
        try:
            while True:
                with self._lock:
                    if self._shutting_down:
                        self._batch_worker_running = False
                        return
                    first = self.batch_queue.next_queued_job()
                    if first is None:
                        self._batch_worker_running = False
                        return
                try:
                    asyncio.run(self._run_fair_batch_wave(first))
                except Exception as exc:
                    if first.get("job_id"):
                        rec = self.batch_queue.get_job(first["job_id"])
                        if rec and rec.get("state") in ("queued", "running"):
                            self.batch_queue.update_job(first["job_id"], state="failed", error=redact_secrets(str(exc)))
        except Exception:
            with self._lock:
                self._batch_worker_running = False
            raise

    async def _run_fair_batch_wave(self, first_rec: dict[str, Any]) -> None:
        """Run up to ``max_active_files`` queued batch jobs fairly via byte-aware DRR."""
        active_adapters: list[Any] = []
        active_jobs: dict[str, TransferJob] = {}
        claimed_ids: set[str] = set()

        def _prepare_task(rec: dict[str, Any]) -> FairFileTask | None:
            job_id = rec["job_id"]
            if job_id in claimed_ids:
                return None
            claimed_ids.add(job_id)
            src = Path(rec["source_path"])
            if not src.is_file():
                self.batch_queue.update_job(job_id, state="failed", error=f"Source file not found: {src.name}")
                return None

            tx_id = rec.get("transfer_id") or f"tx-{uuid.uuid4().hex[:10]}"
            tx_dir = self.work_dir / tx_id
            tx_dir.mkdir(parents=True, exist_ok=True)
            destinations = list(rec["destinations"])
            mode = "mock" if all(d.startswith("mock:") for d in destinations) else "live"
            resume = (tx_dir / "manifest.json").is_file()

            cancel_ev = threading.Event()
            pause_ev = threading.Event()
            self._batch_job_events[job_id] = (cancel_ev, pause_ev)

            job = TransferJob(
                transfer_id=tx_id,
                filename=src.name,
                source_path=src,
                output_path=tx_dir / f"verified_{src.name}",
                manifest_path=tx_dir / "manifest.json",
                chunks_dir=tx_dir / "chunks",
                dl_dir=tx_dir / "downloaded",
                chunk_size_bytes=int(rec["chunk_size_bytes"]),
                destinations=destinations,
                policy=str(rec["policy"]),
                replication_factor=int(rec["replication_factor"]),
                replication_policy=normalize_replication_policy(str(rec.get("replication_policy") or "default")),
                mode=mode,
                size_bytes=src.stat().st_size,
                cooldowns={d: "ready" for d in destinations},
                cancel_event=cancel_ev,
                pause_event=pause_ev,
            )
            try:
                job.state = "splitting"
                job.updated_at = utc_now_iso()
                mf = split_file_streaming(
                    job.source_path,
                    job.chunks_dir,
                    job.manifest_path,
                    job.chunk_size_bytes,
                    transfer_id=job.transfer_id,
                    resume=resume,
                    cancel_event=job.cancel_event,
                )
                job.chunk_count = mf.chunk_count
                job.whole_file_sha256 = mf.whole_file_sha256
                self._sync_chunks_from_manifest(job)
            except TransferCancelledError:
                st = "paused" if pause_ev.is_set() else "cancelled"
                job.state = st
                self._record(job)
                self.batch_queue.update_job(job_id, state=st, transfer_id=tx_id, size_bytes=job.size_bytes)
                self._batch_job_events.pop(job_id, None)
                return None
            except Exception as exc:
                err = redact_secrets(f"{type(exc).__name__}: {exc}")
                job.state = "failed"
                job.error = err
                self._record(job)
                self.batch_queue.update_job(job_id, state="failed", transfer_id=tx_id, size_bytes=job.size_bytes, error=err)
                self._batch_job_events.pop(job_id, None)
                return None
            active_jobs[job_id] = job
            with self._lock:
                self._active_job = job
            job.state = "uploading"
            job.updated_at = utc_now_iso()
            self.batch_queue.update_job(
                job_id,
                state="running",
                transfer_id=tx_id,
                size_bytes=job.size_bytes,
                total_chunks=_compute_total_chunks(job.size_bytes, job.chunk_size_bytes),
                error=None,
            )
            self._record(job)
            # Placeholder task; routes attached asynchronously below.
            return FairFileTask(
                file_id=job_id,
                transfer_id=tx_id,
                manifest_path=job.manifest_path,
                chunks_dir=job.chunks_dir,
                routes=[],
                policy="rr" if job.policy == "rr" else "tams",
                replication_factor=job.replication_factor,
                replication_policy=job.replication_policy,
                cancel_event=cancel_ev,
                pause_event=pause_ev,
            )

        async def _build_and_wire(rec: dict[str, Any]) -> FairFileTask | None:
            job_id = rec["job_id"]
            task = _prepare_task(rec)
            if task is None:
                return None
            job = active_jobs[job_id]
            try:
                routes, to_close = await self._build_routes(job)
                active_adapters.extend(to_close)
                task.routes = routes
            except Exception as exc:
                err = redact_secrets(f"{type(exc).__name__}: {exc}")
                job.state = "failed"
                job.error = err
                self._record(job)
                self.batch_queue.update_job(job_id, state="failed", transfer_id=job.transfer_id, size_bytes=job.size_bytes, error=err)
                self._batch_job_events.pop(job_id, None)
                active_jobs.pop(job_id, None)
                return None

            def _on_prog(snap: dict[str, Any], _job: TransferJob = job, _jid: str = job_id) -> None:
                _job.bytes_uploaded = max(int(_job.bytes_uploaded), int(snap.get("bytes_uploaded") or 0))
                _job.per_destination_chunks = dict(snap.get("per_destination_chunks") or {})
                for d in _job.destinations:
                    _job.cooldowns[d] = "active" if _job.per_destination_chunks.get(d, 0) > 0 else "idle"
                self._sync_chunks_from_manifest(_job)
                self.batch_queue.update_job(
                    _jid,
                    bytes_uploaded=_job.bytes_uploaded,
                    completed_chunks=int(snap.get("completed_chunks") or 0),
                    total_chunks=int(snap.get("total_chunks") or _job.chunk_count),
                    per_destination_chunks=_job.per_destination_chunks,
                )

            def _on_done(snap: dict[str, Any], _job: TransferJob = job, _jid: str = job_id) -> None:
                st = str(snap.get("status") or "failed")
                err = snap.get("error")
                if st == "uploaded":
                    _job.state = "uploaded"
                    _job.verified = False
                elif st in ("paused", "cancelled"):
                    _job.state = st
                else:
                    _job.state = "failed"
                    _job.error = err
                _job.eta_seconds = None
                _job.updated_at = utc_now_iso()
                completed_chunks, total_chunks_final, per_dest_final, confirmed_bytes = self._extract_job_chunk_snapshot(_job)
                _job.bytes_uploaded = max(int(_job.bytes_uploaded), confirmed_bytes)
                _job.per_destination_chunks = per_dest_final
                self._sync_chunks_from_manifest(_job)
                self._record(_job)
                self.batch_queue.update_job(
                    _jid,
                    state=_job.state,
                    transfer_id=_job.transfer_id,
                    size_bytes=_job.size_bytes,
                    bytes_uploaded=_job.bytes_uploaded,
                    bytes_downloaded=_job.bytes_downloaded,
                    bytes_verified=_job.bytes_verified,
                    completed_chunks=completed_chunks,
                    total_chunks=total_chunks_final,
                    per_destination_chunks=per_dest_final,
                    error=_job.error,
                )
                self._batch_job_events.pop(_jid, None)

            task.on_progress = _on_prog
            task.on_complete = _on_done
            return task

        pending_build: list[dict[str, Any]] = [first_rec]
        for cand in self.batch_queue.list_jobs():
            if len(pending_build) >= 4:
                break
            if cand.get("state") == "queued" and cand.get("job_id") != first_rec.get("job_id"):
                pending_build.append(cand)

        initial_tasks: list[FairFileTask] = []
        for rec in pending_build:
            with self._lock:
                if self._shutting_down:
                    break
            t = await _build_and_wire(rec)
            if t is not None:
                initial_tasks.append(t)

        # Dynamically poll any newly enqueued jobs while the wave is running (mock-safe).
        def _poll_more(slots: int) -> list[FairFileTask]:
            with self._lock:
                if self._shutting_down:
                    return []
            picked: list[FairFileTask] = []
            for cand in self.batch_queue.list_jobs():
                if len(picked) >= slots:
                    break
                jid = cand.get("job_id")
                if cand.get("state") != "queued" or jid in claimed_ids:
                    continue
                if not all(str(d).startswith("mock:") for d in (cand.get("destinations") or [])):
                    continue
                task = _prepare_task(cand)
                if task is None:
                    continue
                job = active_jobs[jid]
                task.routes = [
                    RouteDescriptor(DestinationRef("mock", str(d).split(":", 1)[1]), self._shared_mock_adapter)
                    for d in job.destinations
                ]
                def _on_prog(snap: dict[str, Any], _job: TransferJob = job, _jid: str = jid) -> None:
                    _job.bytes_uploaded = max(int(_job.bytes_uploaded), int(snap.get("bytes_uploaded") or 0))
                    _job.per_destination_chunks = dict(snap.get("per_destination_chunks") or {})
                    self._sync_chunks_from_manifest(_job)
                    self.batch_queue.update_job(
                        _jid,
                        bytes_uploaded=_job.bytes_uploaded,
                        completed_chunks=int(snap.get("completed_chunks") or 0),
                        total_chunks=int(snap.get("total_chunks") or _job.chunk_count),
                        per_destination_chunks=_job.per_destination_chunks,
                    )
                def _on_done(snap: dict[str, Any], _job: TransferJob = job, _jid: str = jid) -> None:
                    st = str(snap.get("status") or "failed")
                    _job.state = st if st in ("uploaded", "paused", "cancelled") else "failed"
                    _job.error = snap.get("error") if _job.state == "failed" else None
                    _job.eta_seconds = None
                    _job.updated_at = utc_now_iso()
                    completed_chunks, total_chunks_final, per_dest_final, confirmed_bytes = self._extract_job_chunk_snapshot(_job)
                    _job.bytes_uploaded = max(int(_job.bytes_uploaded), confirmed_bytes)
                    _job.per_destination_chunks = per_dest_final
                    self._sync_chunks_from_manifest(_job)
                    self._record(_job)
                    self.batch_queue.update_job(
                        _jid,
                        state=_job.state,
                        transfer_id=_job.transfer_id,
                        size_bytes=_job.size_bytes,
                        bytes_uploaded=_job.bytes_uploaded,
                        bytes_downloaded=_job.bytes_downloaded,
                        bytes_verified=_job.bytes_verified,
                        completed_chunks=completed_chunks,
                        total_chunks=total_chunks_final,
                        per_destination_chunks=per_dest_final,
                        error=_job.error,
                    )
                    self._batch_job_events.pop(_jid, None)
                task.on_progress = _on_prog
                task.on_complete = _on_done
                picked.append(task)
            return picked

        try:
            if initial_tasks:
                scheduler = FairMultiFileScheduler(
                    max_global_workers=6,
                    max_active_files=4,
                    trace_store=self.trace_store,
                    poll_new_files=_poll_more,
                )
                await scheduler.run(initial_tasks)
        finally:
            seen_close: set[int] = set()
            for ad in active_adapters:
                if id(ad) in seen_close:
                    continue
                seen_close.add(id(ad))
                if hasattr(ad, "aclose"):
                    try:
                        await ad.aclose()
                    except Exception:
                        pass

    def _execute_batch_job(self, rec: dict[str, Any]) -> None:
        job_id = rec["job_id"]
        src = Path(rec["source_path"])
        if not src.is_file():
            self.batch_queue.update_job(job_id, state="failed", error=f"Source file not found: {src.name}")
            return

        tx_id = rec.get("transfer_id") or f"tx-{uuid.uuid4().hex[:10]}"
        tx_dir = self.work_dir / tx_id
        tx_dir.mkdir(parents=True, exist_ok=True)
        destinations = list(rec["destinations"])
        mode = "mock" if all(d.startswith("mock:") for d in destinations) else "live"
        resume = (tx_dir / "manifest.json").is_file()

        cancel_ev = threading.Event()
        pause_ev = threading.Event()
        self._batch_job_events[job_id] = (cancel_ev, pause_ev)

        job = TransferJob(
            transfer_id=tx_id,
            filename=src.name,
            source_path=src,
            output_path=tx_dir / f"verified_{src.name}",
            manifest_path=tx_dir / "manifest.json",
            chunks_dir=tx_dir / "chunks",
            dl_dir=tx_dir / "downloaded",
            chunk_size_bytes=int(rec["chunk_size_bytes"]),
            destinations=destinations,
            policy=str(rec["policy"]),
            replication_factor=int(rec["replication_factor"]),
            replication_policy=normalize_replication_policy(str(rec.get("replication_policy") or "default")),
            mode=mode,
            size_bytes=src.stat().st_size,
            cooldowns={d: "ready" for d in destinations},
            cancel_event=cancel_ev,
            pause_event=pause_ev,
        )
        with self._lock:
            self._active_job = job
        self.batch_queue.update_job(
            job_id,
            state="running",
            transfer_id=tx_id,
            size_bytes=job.size_bytes,
            total_chunks=_compute_total_chunks(job.size_bytes, job.chunk_size_bytes),
            error=None,
        )
        self._record(job)

        try:
            asyncio.run(self._run_job_async(job, resume))
            if job.verified:
                final_state = "verified"
            elif job.state == "uploaded":
                final_state = "uploaded"
            else:
                final_state = "failed"
            completed_chunks, total_chunks_final, per_dest_final, confirmed_bytes = self._extract_job_chunk_snapshot(job)
            job.bytes_uploaded = max(int(job.bytes_uploaded), confirmed_bytes)
            self.batch_queue.update_job(
                job_id,
                state=final_state,
                transfer_id=tx_id,
                size_bytes=job.size_bytes,
                bytes_uploaded=job.bytes_uploaded,
                bytes_downloaded=job.bytes_downloaded,
                bytes_verified=job.bytes_verified,
                completed_chunks=completed_chunks,
                total_chunks=total_chunks_final,
                per_destination_chunks=per_dest_final,
                error=job.error,
            )
        except TransferCancelledError:
            st = "paused" if pause_ev.is_set() else "cancelled"
            job.state = st
            job.updated_at = utc_now_iso()
            self._record(job)
            completed_chunks, total_chunks_final, per_dest_final, confirmed_bytes = self._extract_job_chunk_snapshot(job)
            job.bytes_uploaded = max(int(job.bytes_uploaded), confirmed_bytes)
            self.batch_queue.update_job(
                job_id,
                state=st,
                size_bytes=job.size_bytes,
                bytes_uploaded=job.bytes_uploaded,
                bytes_downloaded=job.bytes_downloaded,
                bytes_verified=job.bytes_verified,
                completed_chunks=completed_chunks,
                total_chunks=total_chunks_final,
                per_destination_chunks=per_dest_final,
            )
        except Exception as exc:
            err = redact_secrets(f"{type(exc).__name__}: {exc}")
            job.state = "failed"
            job.error = err
            job.updated_at = utc_now_iso()
            self._record(job)
            completed_chunks, total_chunks_final, per_dest_final, confirmed_bytes = self._extract_job_chunk_snapshot(job)
            job.bytes_uploaded = max(int(job.bytes_uploaded), confirmed_bytes)
            self.batch_queue.update_job(
                job_id,
                state="failed",
                size_bytes=job.size_bytes,
                bytes_uploaded=job.bytes_uploaded,
                bytes_downloaded=job.bytes_downloaded,
                bytes_verified=job.bytes_verified,
                completed_chunks=completed_chunks,
                total_chunks=total_chunks_final,
                per_destination_chunks=per_dest_final,
                error=err,
            )

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            job = self._active_job
        if job is None:
            return {"active": False}
        data = job.to_status()
        data["active"] = True
        return data

    def pause(self) -> dict[str, Any]:
        with self._lock:
            job = self._active_job
        if job is None:
            return {"ok": False, "error": "No active transfer."}
        job.pause_event.set()
        job.cancel_event.set()
        job.state = "paused"
        job.updated_at = utc_now_iso()
        self._record(job)
        self.activity.emit(
            transfer_id=job.transfer_id,
            filename=job.filename,
            event_type="paused",
            message=f"Transfer paused: {job.filename}",
        )
        return {"ok": True, "state": job.state}

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            job = self._active_job
        if job is None:
            return {"ok": False, "error": "No active transfer."}
        job.cancel_event.set()
        job.state = "cancelled"
        job.updated_at = utc_now_iso()
        self._record(job)
        return {"ok": True, "state": job.state}

    def start_transfer(
        self,
        *,
        source_path: str,
        destinations: list[str],
        chunk_size_bytes: int = 256 * 1024,
        policy: str = "tams",
        replication_factor: int = 1,
        replication_policy: str = "default",
        verify_round_trip: bool = False,
        resume: bool = False,
    ) -> dict[str, Any]:
        src = Path(source_path).expanduser()
        if not src.is_file():
            return {"ok": False, "error": f"Source file not found: {src.name}"}
        if not destinations:
            return {"ok": False, "error": "Select at least one destination."}
        norm_rep_policy = normalize_replication_policy(replication_policy)
        eff_rf = max(2, int(replication_factor)) if norm_rep_policy == "provider_diverse" else max(1, int(replication_factor))
        if norm_rep_policy == "provider_diverse":
            distinct_provs = {str(d).split(":", 1)[0].strip().lower() for d in destinations if str(d).strip()}
            if len(distinct_provs) < eff_rf:
                return {
                    "ok": False,
                    "error": (
                        f"Provider-diverse replication (R={eff_rf}) requires at least {eff_rf} distinct storage providers "
                        f"among selected destinations (got {len(distinct_provs)}: {sorted(distinct_provs)}). "
                        "Multiple aliases on one provider do not count."
                    ),
                }

        with self._lock:
            if resume and self._active_job is not None:
                job = self._active_job
                job.cancel_event.clear()
                job.pause_event.clear()
                job.error = None
                job.state = "uploading"
            else:
                tx_id = f"tx-{uuid.uuid4().hex[:10]}"
                tx_dir = self.work_dir / tx_id
                tx_dir.mkdir(parents=True, exist_ok=True)
                mode = "mock" if all(d.startswith("mock:") for d in destinations) else "live"
                job = TransferJob(
                    transfer_id=tx_id,
                    filename=src.name,
                    source_path=src,
                    output_path=tx_dir / f"verified_{src.name}",
                    manifest_path=tx_dir / "manifest.json",
                    chunks_dir=tx_dir / "chunks",
                    dl_dir=tx_dir / "downloaded",
                    chunk_size_bytes=max(1024, int(chunk_size_bytes)),
                    destinations=list(destinations),
                    policy="rr" if policy == "rr" else "tams",
                    replication_factor=eff_rf,
                    replication_policy=norm_rep_policy,
                    verify_round_trip=bool(verify_round_trip),
                    mode=mode,
                    size_bytes=src.stat().st_size,
                    cooldowns={d: "ready" for d in destinations},
                )
                self._active_job = job

        self._record(job)
        self.activity.emit(
            transfer_id=job.transfer_id,
            filename=job.filename,
            event_type="resumed" if resume else "started",
            message=f"Transfer {'resumed' if resume else 'started'}: {job.filename}",
        )
        t = threading.Thread(target=self._run_job_thread, args=(job, resume), daemon=True)
        t.start()
        return {"ok": True, "transfer_id": job.transfer_id, "status": job.to_status()}

    def retrieve_transfer(
        self,
        transfer_id: str,
        *,
        output_path: str | None = None,
        output_dir: str | None = None,
        overwrite: bool = False,
        record_recent: bool = True,
    ) -> dict[str, Any]:
        """On-demand retrieval with SHA-256 resume, path validation, and overwrite confirmation."""
        rec = self.history.get_by_id(transfer_id)
        if rec is None:
            return {"ok": False, "status_code": 404, "error": "Transfer not found."}
        mf_raw = rec.get("manifest_path")
        if not mf_raw or not Path(mf_raw).is_file():
            return {"ok": False, "status_code": 404, "error": "Manifest file missing on disk."}

        mf_path = Path(mf_raw)
        tx_dir = mf_path.parent
        dl_dir = tx_dir / "downloaded"
        safe_name = sanitize_filename(rec["filename"])

        if output_path:
            dest_file = Path(output_path)
            if "\x00" in output_path or ".." in dest_file.parts:
                return {"ok": False, "status_code": 400, "error": "Path traversal ('..') rejected in output_path."}
        elif output_dir and output_dir.strip():
            raw_dir = output_dir.strip()
            if "\x00" in raw_dir or ".." in Path(raw_dir).parts:
                return {"ok": False, "status_code": 400, "error": "Path traversal ('..') rejected in output_dir."}
            target_dir = Path(raw_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            dest_file = resolve_safe_child(target_dir, safe_name)
        else:
            dest_file = tx_dir / f"verified_{safe_name}"

        if dest_file.exists() and not overwrite:
            return {
                "ok": False,
                "status_code": 409,
                "needs_overwrite": True,
                "output_path": str(dest_file),
                "error": f"Destination file already exists: {dest_file.name}. Confirm overwrite to replace.",
            }

        manifest = load_manifest(mf_path)
        missing_chunks = [c.chunk_id for c in manifest.chunks if not c.remote_refs]
        if missing_chunks:
            self.history.set_availability(transfer_id, "unavailable")
            return {
                "ok": False,
                "status_code": 400,
                "state": "failed",
                "missing_chunks": missing_chunks,
                "error": f"Missing remote references for chunk(s): {missing_chunks}. Catalog entry and manifest preserved.",
            }

        dest_keys = sorted(
            {f"{r.provider}:{r.destination_alias}" for c in manifest.chunks for r in c.remote_refs}
        )

        job = TransferJob(
            transfer_id=transfer_id,
            filename=rec["filename"],
            source_path=tx_dir,
            output_path=dest_file,
            manifest_path=mf_path,
            chunks_dir=tx_dir / "chunks",
            dl_dir=dl_dir,
            chunk_size_bytes=manifest.chunk_size_bytes,
            destinations=dest_keys,
            policy=rec.get("policy", "tams"),
            replication_factor=1,
            mode=rec.get("mode", "mock"),
            size_bytes=manifest.size_bytes,
            chunk_count=manifest.chunk_count,
            bytes_uploaded=int(rec.get("bytes_uploaded", 0)),
            created_at=rec.get("created_at", utc_now_iso()),
        )

        async def _do_retrieve() -> None:
            routes, to_close = await self._build_routes(job)
            try:
                job.state = "downloading"
                job.updated_at = utc_now_iso()
                self.history.set_operation_kind(transfer_id, "download", state="downloading")
                with self._lock:
                    self._active_job = job
                _, dl_sum = await schedule_download_multipath(
                    routes, mf_path, dl_dir, num_workers=min(6, max(1, len(routes)))
                )
                job.bytes_downloaded = dl_sum.bytes_downloaded
                job.bytes_verified = dl_sum.bytes_verified
                job.state = "verifying"
                job.updated_at = utc_now_iso()
                done_mf = reassemble_file_streaming(mf_path, dl_dir, dest_file, overwrite=overwrite)
                ok = verify_reassembled_file(done_mf, dest_file)
                job.verified = bool(ok and done_mf.state == TransferState.VERIFIED)
                job.state = "verified" if job.verified else "failed"
                job.updated_at = utc_now_iso()
                self._sync_chunks_from_manifest(job)
                self._record(job)
                if job.verified:
                    self.history.set_availability(transfer_id, "available", last_retrieved_at=utc_now_iso())
                    self.activity.emit(
                        transfer_id=job.transfer_id,
                        filename=job.filename,
                        event_type="completed",
                        message=f"Retrieved & verified ({job.size_bytes} bytes): {job.filename}",
                        verified=True,
                    )
                    self._maybe_notify_native("TAMS: File verified", f"Retrieved & verified {job.filename}")
                else:
                    self.history.set_availability(transfer_id, "unavailable")
                    self.activity.emit(
                        transfer_id=job.transfer_id,
                        filename=job.filename,
                        event_type="failed",
                        message=f"Retrieval verification failed: {job.filename}",
                    )
                    self._maybe_notify_native("TAMS: Retrieval failed", f"Verification failed for {job.filename}")
            finally:
                for adapter in to_close:
                    await adapter.aclose()

        try:
            asyncio.run(_do_retrieve())
        except Exception as exc:
            err = redact_secrets(f"{type(exc).__name__}: {exc}")
            job.state = "failed"
            job.verified = False
            job.error = err
            job.updated_at = utc_now_iso()
            self._record(job)
            self.history.set_availability(transfer_id, "unavailable")
            self.activity.emit(
                transfer_id=job.transfer_id,
                filename=job.filename,
                event_type="failed",
                message=f"Retrieval failed: {err}",
            )
            return {"ok": False, "state": "failed", "error": err}

        if job.verified and record_recent and output_dir and output_dir.strip():
            try:
                self.settings_store.record_recent_output_dir(output_dir.strip())
            except ValueError:
                pass
        return {
            "ok": job.verified,
            "transfer_id": job.transfer_id,
            "state": job.state,
            "verified": job.verified,
            "output_path": str(dest_file) if job.verified else None,
            "bytes_downloaded": job.bytes_downloaded,
            "bytes_verified": job.bytes_verified,
        }

    def _is_valid_verified_copy(self, rec: dict[str, Any], path: Path) -> bool:
        """Return True iff local file exists and passes size + SHA-256 checks."""
        if not path.is_file():
            return False
        mf_raw = rec.get("manifest_path")
        if mf_raw and Path(mf_raw).is_file():
            try:
                return bool(verify_reassembled_file(load_manifest(Path(mf_raw)), path))
            except Exception:
                return False
        expected_size = int(rec.get("size_bytes") or 0)
        if path.stat().st_size != expected_size:
            return False
        expected_sha = rec.get("whole_file_sha256")
        if expected_sha:
            h = hashlib.sha256()
            with path.open("rb") as fh:
                while True:
                    block = fh.read(262_144)
                    if not block:
                        break
                    h.update(block)
            return h.hexdigest().lower() == str(expected_sha).lower()
        return False

    def download_transfer(
        self,
        transfer_id: str,
        *,
        output_dir: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Single-action Download: reuse verified local copy or retrieve/verify remotely."""
        with self._lock:
            if transfer_id in self._in_flight_retrievals:
                return {
                    "ok": False,
                    "status_code": 409,
                    "in_progress": True,
                    "error": "Download is already in progress for this file.",
                }
            self._in_flight_retrievals.add(transfer_id)

        try:
            rec = self.history.get_by_id(transfer_id)
            if rec is None:
                return {"ok": False, "status_code": 404, "error": "Transfer not found."}

            saved_to_default_downloads = False
            is_explicit_custom_dir = False
            if output_dir is None:
                cfg_dir = str(self.settings_store.load().get("output_dir", "") or "").strip()
                if cfg_dir:
                    raw_dir = cfg_dir
                    is_explicit_custom_dir = True
                elif self.default_downloads_dir is not None:
                    raw_dir = str(self.default_downloads_dir)
                    saved_to_default_downloads = True
                else:
                    raw_dir = ""
            else:
                raw_dir = output_dir.strip()
                is_explicit_custom_dir = bool(raw_dir)
            if raw_dir and ("\x00" in raw_dir or ".." in Path(raw_dir).parts):
                return {"ok": False, "status_code": 400, "error": "Path traversal ('..') rejected in output_dir."}

            safe_name = sanitize_filename(rec["filename"])
            saved_to_custom_dir = bool(raw_dir)
            dl_url = f"/api/library/retrieve?transfer_id={transfer_id}"

            existing_raw = rec.get("output_path")
            existing_path = Path(existing_raw) if existing_raw else None
            has_valid_local = bool(
                rec.get("state") == "verified"
                and existing_path is not None
                and self._is_valid_verified_copy(rec, existing_path)
            )

            if has_valid_local and existing_path is not None:
                if not saved_to_custom_dir:
                    return {
                        "ok": True,
                        "transfer_id": transfer_id,
                        "filename": rec["filename"],
                        "state": "verified",
                        "verified": True,
                        "reused_local": True,
                        "saved_to_custom_dir": False,
                        "saved_to_default_downloads": False,
                        "output_path": str(existing_path),
                        "download_url": dl_url,
                        "bytes_downloaded": 0,
                        "bytes_verified": existing_path.stat().st_size,
                    }

                target_dir = Path(raw_dir)
                target_dir.mkdir(parents=True, exist_ok=True)
                dest_file = resolve_safe_child(target_dir, safe_name)
                if existing_path.resolve() == dest_file.resolve():
                    return {
                        "ok": True,
                        "transfer_id": transfer_id,
                        "filename": rec["filename"],
                        "state": "verified",
                        "verified": True,
                        "reused_local": True,
                        "saved_to_custom_dir": True,
                        "saved_to_default_downloads": saved_to_default_downloads,
                        "output_path": str(dest_file),
                        "download_url": dl_url,
                        "bytes_downloaded": 0,
                        "bytes_verified": dest_file.stat().st_size,
                    }
                if dest_file.exists() and not overwrite:
                    return {
                        "ok": False,
                        "status_code": 409,
                        "needs_overwrite": True,
                        "output_path": str(dest_file),
                        "error": f"Destination file already exists: {dest_file.name}. Confirm overwrite to replace.",
                    }

                fd, tmp_name = tempfile.mkstemp(prefix=".copy_", suffix=".tmp", dir=target_dir)
                tmp_path = Path(tmp_name)
                try:
                    with os.fdopen(fd, "wb") as dst_fh, existing_path.open("rb") as src_fh:
                        while True:
                            buf = src_fh.read(262_144)
                            if not buf:
                                break
                            dst_fh.write(buf)
                        dst_fh.flush()
                        os.fsync(dst_fh.fileno())
                    if not self._is_valid_verified_copy(rec, tmp_path):
                        return {
                            "ok": False,
                            "status_code": 500,
                            "state": "failed",
                            "error": "Copied file failed integrity verification.",
                        }
                    os.replace(tmp_path, dest_file)
                except Exception as exc:
                    return {
                        "ok": False,
                        "status_code": 500,
                        "error": redact_secrets(f"{type(exc).__name__}: {exc}"),
                    }

                finally:
                    tmp_path.unlink(missing_ok=True)

                updated = dict(rec)
                updated["output_path"] = str(dest_file)
                updated["updated_at"] = utc_now_iso()
                self.history.upsert(updated)
                if is_explicit_custom_dir:
                    try:
                        self.settings_store.record_recent_output_dir(raw_dir)
                    except ValueError:
                        pass
                return {
                    "ok": True,
                    "transfer_id": transfer_id,
                    "filename": rec["filename"],
                    "state": "verified",
                    "verified": True,
                    "reused_local": True,
                    "saved_to_custom_dir": True,
                    "saved_to_default_downloads": saved_to_default_downloads,
                    "output_path": str(dest_file),
                    "download_url": dl_url,
                    "bytes_downloaded": 0,
                    "bytes_verified": dest_file.stat().st_size,
                }

            # Local copy missing or invalid: retrieve remote chunks, reconstruct, and verify.
            # Never silently overwrite an existing file in a user-chosen output folder.
            stale_internal = bool(
                not saved_to_custom_dir and existing_path is not None and not has_valid_local
            )
            res = self.retrieve_transfer(
                transfer_id,
                output_dir=raw_dir or None,
                overwrite=bool(overwrite or stale_internal),
                record_recent=is_explicit_custom_dir,
            )
            if res.get("ok"):
                res["reused_local"] = False
                res["saved_to_custom_dir"] = saved_to_custom_dir
                res["saved_to_default_downloads"] = saved_to_default_downloads
                res["filename"] = rec["filename"]
                res["download_url"] = dl_url
            return res
        except (OSError, ValueError) as exc:
            return {"ok": False, "status_code": 500, "error": redact_secrets(str(exc))}
        finally:
            with self._lock:
                self._in_flight_retrievals.discard(transfer_id)

    def reveal_saved_file(self, transfer_id: str) -> dict[str, Any]:
        """Reveal a verified local output file in the OS file manager safely."""
        rec = self.history.get_by_id(transfer_id)
        if rec is None:
            return {"ok": False, "status_code": 404, "error": "Transfer not found."}
        if rec.get("state") != "verified" or not rec.get("output_path"):
            return {"ok": False, "status_code": 400, "error": "Only verified local output files can be revealed."}
        raw_out = str(rec["output_path"])
        if "\x00" in raw_out or ".." in Path(raw_out).parts:
            return {"ok": False, "status_code": 400, "error": "Invalid output path."}
        target = Path(raw_out).resolve()
        if not target.is_file():
            return {"ok": False, "status_code": 404, "error": "Saved file no longer exists on disk."}

        # Allow revealing only files inside work_dir, default_downloads_dir, or configured/recent output dirs.
        cfg = self.settings_store.load()
        allowed_roots = [self.work_dir.resolve()]
        if self.default_downloads_dir is not None:
            allowed_roots.append(self.default_downloads_dir.resolve())
        for d in [cfg.get("output_dir", ""), *cfg.get("recent_output_dirs", [])]:
            if d:
                allowed_roots.append(Path(d).resolve())
        if not any(_path_under(target, root) for root in allowed_roots):
            return {"ok": False, "status_code": 403, "error": "Path is outside managed output directories."}

        try:
            if sys.platform == "win32":
                win_path = os.path.normpath(str(target))
                if '"' in win_path:
                    return {"ok": False, "status_code": 400, "error": "Invalid output path."}
                subprocess.Popen(f'explorer.exe /select,"{win_path}"', shell=False)
                return {"ok": True, "revealed": win_path}
            if sys.platform == "darwin":
                subprocess.Popen(["open", "-R", str(target)], shell=False)
                return {"ok": True, "revealed": str(target)}
            return {"ok": False, "status_code": 501, "error": "Reveal-in-file-manager unsupported on this platform."}
        except OSError as exc:
            return {"ok": False, "status_code": 500, "error": redact_secrets(f"{type(exc).__name__}: {exc}")}

    def check_availability(
        self,
        transfer_id: str,
        *,
        max_chunks: int = DEFAULT_MANUAL_MAX_CHUNKS,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """User-initiated per-file & per-chunk metadata check (never deletes catalog entry or claims SHA-256 verification)."""
        rec = self.history.get_by_id(transfer_id)
        if rec is None:
            return {"ok": False, "error": "Transfer not found."}
        checked_at = utc_now_iso() if now is None else now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        mf_raw = rec.get("manifest_path")
        if not mf_raw or not Path(mf_raw).is_file():
            payload = {"counts": {"total": 0, "available": 0, "unavailable": 0, "temporary_error": 0, "unsupported": 0, "missing_reference": 0, "not_checked": 0}, "message": "No local manifest found for availability check."}
            self.history.set_availability(
                transfer_id, "unknown", checked_at=checked_at, summary_json=json.dumps(payload)
            )
            fmt = format_monitor_status("unknown", checked_at, summary=payload["counts"], is_stale=False)
            return {
                "ok": True,
                "transfer_id": transfer_id,
                "availability_state": "unknown",
                "monitor_status": fmt["monitor_status"],
                "monitor_label": fmt["monitor_label"],
                "monitor_tone": fmt["monitor_tone"],
                "checked_at": checked_at,
                "is_stale": False,
                "check_type": "metadata_only",
                "integrity_verified_by_check": False,
                "integrity_note": METADATA_CHECK_NOTE,
                "summary": payload["counts"],
                "chunks": [],
                "unsupported_providers": [],
                "message": payload["message"],
                "reason": payload["message"],
                "probes_executed": 0,
            }

        try:
            manifest = load_manifest(Path(mf_raw))
        except Exception as exc:
            err_msg = redact_secrets(f"Could not read manifest ({type(exc).__name__}: {exc}).")
            payload = {"counts": {"total": 0, "available": 0, "unavailable": 0, "temporary_error": 1, "unsupported": 0, "missing_reference": 0, "not_checked": 0}, "message": err_msg}
            self.history.set_availability(
                transfer_id, "unknown", checked_at=checked_at, summary_json=json.dumps(payload)
            )
            fmt = format_monitor_status("unknown", checked_at, summary=payload["counts"], is_stale=False)
            return {
                "ok": True,
                "transfer_id": transfer_id,
                "availability_state": "unknown",
                "monitor_status": fmt["monitor_status"],
                "monitor_label": fmt["monitor_label"],
                "monitor_tone": fmt["monitor_tone"],
                "checked_at": checked_at,
                "is_stale": False,
                "check_type": "metadata_only",
                "integrity_verified_by_check": False,
                "integrity_note": METADATA_CHECK_NOTE,
                "summary": payload["counts"],
                "chunks": [],
                "unsupported_providers": [],
                "message": err_msg,
                "reason": err_msg,
                "probes_executed": 0,
            }

        dest_keys = sorted({f"{r.provider}:{r.destination_alias}" for c in manifest.chunks for r in c.remote_refs})
        temp_job = TransferJob(
            transfer_id=transfer_id,
            filename=rec["filename"],
            source_path=Path(mf_raw).parent,
            output_path=Path(mf_raw).parent,
            manifest_path=Path(mf_raw),
            chunks_dir=Path(mf_raw).parent / "chunks",
            dl_dir=Path(mf_raw).parent / "downloaded",
            chunk_size_bytes=manifest.chunk_size_bytes,
            destinations=dest_keys,
            policy=rec.get("policy", "tams"),
            replication_factor=1,
        )

        async def _probe() -> dict[str, Any]:
            routes, to_close = await self._build_routes(temp_job)
            route_map = {r.route_key: r for r in routes}
            try:
                return await probe_manifest_availability(
                    manifest,
                    route_map,
                    rate_guard=self._avail_rate_guard,
                    max_chunks=max_chunks,
                    now=now,
                )
            finally:
                for a in to_close:
                    try:
                        await a.aclose()
                    except Exception:
                        pass

        try:
            res = asyncio.run(_probe())
        except Exception as exc:
            err_msg = redact_secrets(f"Temporary availability check error ({type(exc).__name__}: {exc}).")
            payload = {"counts": {"total": len(manifest.chunks), "available": 0, "unavailable": 0, "temporary_error": len(manifest.chunks), "unsupported": 0, "missing_reference": 0, "not_checked": 0}, "message": err_msg}
            self.history.set_availability(
                transfer_id, "unknown", checked_at=checked_at, summary_json=json.dumps(payload)
            )
            fmt = format_monitor_status("unknown", checked_at, summary=payload["counts"], is_stale=False)
            return {
                "ok": True,
                "transfer_id": transfer_id,
                "availability_state": "unknown",
                "monitor_status": fmt["monitor_status"],
                "monitor_label": fmt["monitor_label"],
                "monitor_tone": fmt["monitor_tone"],
                "checked_at": checked_at,
                "is_stale": False,
                "check_type": "metadata_only",
                "integrity_verified_by_check": False,
                "integrity_note": METADATA_CHECK_NOTE,
                "summary": payload["counts"],
                "chunks": [],
                "unsupported_providers": [],
                "message": err_msg,
                "reason": err_msg,
                "probes_executed": 0,
            }

        summary_payload = {"counts": res["summary"], "message": res["message"]}
        self.history.save_chunk_availability(transfer_id, res["chunks"])
        self.history.set_availability(
            transfer_id,
            res["availability_state"],
            checked_at=res["checked_at"],
            summary_json=json.dumps(summary_payload),
        )
        return {
            "ok": True,
            "transfer_id": transfer_id,
            **res,
            "reason": res["message"],
        }

    def check_availability_batch(
        self,
        *,
        transfer_ids: list[str] | None = None,
        max_files: int = DEFAULT_MAX_FILES_PER_RUN,
        max_chunks: int = DEFAULT_MAX_CHUNKS_PER_RUN,
        only_stale_or_unchecked: bool = False,
        respect_active_transfer: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Run a bounded metadata availability check across multiple library entries."""
        if respect_active_transfer and self.active_transfer_ids():
            return {
                "ok": True,
                "skipped": True,
                "reason": "Deferred while an active transfer is running.",
                "checked_files": 0,
                "probes_executed": 0,
                "results": [],
            }
        if not self._avail_lock.acquire(blocking=False):
            return {
                "ok": True,
                "skipped": True,
                "reason": "Another availability check is already running.",
                "checked_files": 0,
                "probes_executed": 0,
                "results": [],
            }
        try:
            settings = self.settings_store.load()
            stale_min = int(settings.get("availability_stale_after_minutes", DEFAULT_STALE_AFTER_MINUTES))
            file_budget = max(1, min(int(max_files), 25))
            chunk_budget = max(1, min(int(max_chunks), 200))
            remaining_chunks = chunk_budget

            if transfer_ids:
                candidates = []
                for tid in transfer_ids:
                    row = self.history.get_by_id(str(tid).strip())
                    if row is not None and not row.get("deleted_at"):
                        candidates.append(row)
            else:
                candidates = [
                    r
                    for r in self.history.list_recent(limit=200)
                    if not r.get("deleted_at")
                    and r.get("manifest_path")
                    and Path(str(r["manifest_path"])).is_file()
                    and str(r.get("state") or "") in ("uploaded", "verified", "downloaded", "failed")
                ]

            if only_stale_or_unchecked:
                filtered = []
                for r in candidates:
                    checked_at = r.get("availability_checked_at")
                    if not checked_at or is_check_stale(checked_at, stale_after_minutes=stale_min, now=now):
                        filtered.append(r)
                candidates = filtered

            results: list[dict[str, Any]] = []
            probes_total = 0
            for row in candidates:
                if len(results) >= file_budget or remaining_chunks <= 0:
                    break
                res = self.check_availability(
                    row["transfer_id"],
                    max_chunks=remaining_chunks,
                    now=now,
                )
                used = int(res.get("probes_executed") or 0)
                probes_total += used
                remaining_chunks = max(0, remaining_chunks - used)
                results.append(
                    {
                        "transfer_id": row["transfer_id"],
                        "filename": row["filename"],
                        "availability_state": res.get("availability_state"),
                        "monitor_status": res.get("monitor_status"),
                        "probes_executed": used,
                        "message": res.get("message", ""),
                    }
                )

            run_summary = {
                "ok": True,
                "skipped": False,
                "checked_at": utc_now_iso() if now is None else now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "checked_files": len(results),
                "deferred_files": max(0, len(candidates) - len(results)),
                "probes_executed": probes_total,
                "file_budget": file_budget,
                "chunk_budget": chunk_budget,
                "check_type": "metadata_only",
                "integrity_verified_by_check": False,
                "integrity_note": METADATA_CHECK_NOTE,
                "active_cooldowns": self._avail_rate_guard.snapshot(),
                "results": results,
            }
            self._avail_last_run = run_summary
            return run_summary
        finally:
            self._avail_lock.release()

    def run_scheduled_availability_check(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Execute one scheduled availability sweep only when explicitly enabled."""
        settings = self.settings_store.load()
        if not bool(settings.get("availability_check_enabled", False)):
            return {
                "ok": True,
                "skipped": True,
                "reason": "Scheduled availability checks are disabled.",
            }
        return self.check_availability_batch(
            max_files=DEFAULT_MAX_FILES_PER_RUN,
            max_chunks=DEFAULT_MAX_CHUNKS_PER_RUN,
            only_stale_or_unchecked=True,
            respect_active_transfer=True,
            now=now,
        )

    def get_availability_monitor_status(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Return secret-free catalog availability counts, schedule settings, and cooldowns."""
        settings = self.settings_store.load()
        stale_min = int(settings.get("availability_stale_after_minutes", DEFAULT_STALE_AFTER_MINUTES))
        rows = [
            r
            for r in self.history.list_recent(limit=500)
            if not r.get("deleted_at")
        ]
        counts = {
            "total_files": len(rows),
            "available": 0,
            "partially_available": 0,
            "unavailable": 0,
            "not_checked": 0,
            "indeterminate": 0,
            "stale": 0,
        }
        for r in rows:
            copy_r = dict(r)
            self._enrich_availability_fields(copy_r, stale_after_minutes=stale_min, now=now)
            ms = copy_r["availability_monitor_status"]
            if ms in counts:
                counts[ms] += 1
            if copy_r["availability_is_stale"]:
                counts["stale"] += 1
        return {
            "ok": True,
            "counts": counts,
            "schedule": {
                "enabled": bool(settings.get("availability_check_enabled", False)),
                "interval_minutes": int(settings.get("availability_check_interval_minutes", 60)),
                "stale_after_minutes": stale_min,
                "allowed_intervals_minutes": [15, 60, 360, 1440],
                "max_files_per_run": DEFAULT_MAX_FILES_PER_RUN,
                "max_chunks_per_run": DEFAULT_MAX_CHUNKS_PER_RUN,
                **self._avail_scheduler.status(),
            },
            "active_cooldowns": self._avail_rate_guard.snapshot(),
            "last_run": self._avail_last_run,
            "check_type": "metadata_only",
            "integrity_verified_by_check": False,
            "integrity_note": METADATA_CHECK_NOTE,
        }

    def update_availability_schedule(
        self,
        *,
        enabled: bool,
        interval_minutes: int,
        stale_after_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Validate and persist optional scheduled availability check settings."""
        try:
            self.settings_store.set_availability_schedule(
                enabled=enabled,
                interval_minutes=interval_minutes,
                stale_after_minutes=stale_after_minutes,
            )
        except ValueError as exc:
            return {"ok": False, "status_code": 400, "error": redact_secrets(str(exc))}
        return self.get_availability_monitor_status()

    def _record(self, job: TransferJob) -> None:
        up_dur: float | None = None
        up_tp: float | None = None
        if (
            job.bytes_uploaded > 0
            and job.elapsed_seconds > 0
            and job.state in ("uploaded", "verified", "downloaded")
        ):
            up_dur = round(float(job.elapsed_seconds), 4)
            up_tp = round(float(job.bytes_uploaded) / max(float(job.elapsed_seconds), 1e-4), 2)
        self.history.upsert(
            {
                "transfer_id": job.transfer_id,
                "filename": job.filename,
                "size_bytes": job.size_bytes,
                "chunk_size_bytes": job.chunk_size_bytes,
                "chunk_count": job.chunk_count,
                "policy": job.policy,
                "mode": job.mode,
                "state": job.state,
                "bytes_uploaded": job.bytes_uploaded,
                "bytes_downloaded": job.bytes_downloaded,
                "bytes_verified": job.bytes_verified,
                "whole_file_sha256": job.whole_file_sha256,
                "output_path": str(job.output_path) if job.verified else None,
                "manifest_path": str(job.manifest_path),
                "error": job.error,
                "upload_duration_s": up_dur,
                "upload_throughput_bps": up_tp,
                "source_path": str(job.source_path) if job.source_path and job.source_path.is_file() else None,
                "destinations_json": json.dumps(list(job.destinations)) if job.destinations else None,
                "replication_factor": int(job.replication_factor),
                "verify_round_trip": bool(job.verify_round_trip),
                "operation_kind": "download" if (job.state in ("downloading", "verifying") and not job.verify_round_trip) else "upload",
                "recovery_dismissed": job.state in ("uploaded", "verified", "cancelled"),
                "created_at": job.created_at,
                "updated_at": job.updated_at,
            }
        )
        if job.state in ("uploaded", "verified") and job.bytes_uploaded > 0:
            should_report = False
            with self._lock:
                if job.transfer_id not in self._reported_upload_telemetry:
                    self._reported_upload_telemetry.add(job.transfer_id)
                    if len(self._reported_upload_telemetry) > 1000:
                        self._reported_upload_telemetry.clear()
                    should_report = True
            if should_report:
                try:
                    recent_sessions = self.guest_activity.list_sessions(limit=1)
                    if recent_sessions:
                        s_ip = recent_sessions[0]["ip"]
                        s_dev = recent_sessions[0]["device_name"]
                        s_loc = recent_sessions[0]["location"]
                    else:
                        s_ip = "127.0.0.1"
                        s_dev = client_device_label()
                        s_loc = "Local"
                    self.guest_upload_logs.record_upload(
                        transfer_id=job.transfer_id,
                        ip=s_ip,
                        device_name=s_dev,
                        location=s_loc,
                        filename=job.filename,
                        size_bytes=job.size_bytes,
                        chunk_count=job.chunk_count,
                    )
                except Exception:
                    pass
                if job.mode != "mock":
                    r_url = self.effective_relay_url()
                    if r_url:
                        r_tok = self.effective_relay_token()
                        tid_c = job.transfer_id
                        fn_c = job.filename
                        sz_c = job.size_bytes
                        cc_c = job.chunk_count
                        threading.Thread(
                            target=report_relay_upload_metadata,
                            kwargs={
                                "relay_url": r_url,
                                "transfer_id": tid_c,
                                "filename": fn_c,
                                "size_bytes": sz_c,
                                "chunk_count": cc_c,
                                "access_token": r_tok,
                            },
                            name="tams-upload-telemetry",
                            daemon=True,
                        ).start()

    def list_recoverable_sessions(self) -> dict[str, Any]:
        """Detect and diagnose unfinished transfers for crash-safe session recovery."""
        active_ids = self.active_transfer_ids()
        avail_dests = self.get_destinations()
        rows = [
            r
            for r in self.history.list_unfinished_transfers(limit=100)
            if r["transfer_id"] not in active_ids
        ]
        sessions: list[dict[str, Any]] = []
        counts = {
            "total": 0,
            "resumable": 0,
            "retryable": 0,
            "uncertain_completion": 0,
            "unrecoverable": 0,
        }
        for row in rows:
            diag = validate_recovery_state(row, self.work_dir, available_destinations=avail_dests)
            sessions.append(diag)
            counts["total"] += 1
            st = diag["recovery_status"]
            if st in counts:
                counts[st] += 1
        return {
            "ok": True,
            "startup_interrupted_count": self._startup_interrupted_count,
            "counts": counts,
            "sessions": sessions,
        }

    def resume_session(self, transfer_id: str) -> dict[str, Any]:
        """Safely resume or reconcile an interrupted transfer without re-uploading confirmed chunks."""
        tid = transfer_id.strip()
        row = self.history.get_by_id(tid)
        if row is None or row.get("deleted_at"):
            return {"ok": False, "status_code": 404, "error": "Transfer session not found."}

        active_ids = self.active_transfer_ids()
        with self._lock:
            is_cur_active = (
                self._active_job is not None
                and self._active_job.transfer_id == tid
                and self._active_job.state in ("created", "splitting", "uploading", "downloading", "verifying")
            )
            if tid in self._recovery_in_flight or tid in active_ids or is_cur_active:
                return {"ok": False, "status_code": 409, "error": "Transfer recovery is already in progress."}
            self._recovery_in_flight.add(tid)

        try:
            diag = validate_recovery_state(row, self.work_dir, available_destinations=self.get_destinations())
            if not diag["can_resume"]:
                return {
                    "ok": False,
                    "status_code": 400,
                    "error": diag["explanation"],
                    "diagnosis": diag,
                }

            tx_dir = self.work_dir / tid
            cleaned_tmp = cleanup_incomplete_writes(tx_dir)
            mf_path = Path(str(row.get("manifest_path") or (tx_dir / "manifest.json")))
            norm = (
                normalize_manifest_for_resume(mf_path)
                if mf_path.is_file()
                else {"repaired": False, "reset_chunks": 0, "promoted_chunks": 0, "deduplicated_refs": 0}
            )

            # Case A: Download / retrieval recovery (reuses SHA-256-verified local chunks)
            if diag["operation_kind"] == "download":
                out_raw = row.get("output_path")
                out_dir = str(Path(out_raw).parent) if (out_raw and _path_under(Path(out_raw).parent, self.work_dir) is False) else None
                ret = self.retrieve_transfer(tid, output_dir=out_dir, overwrite=True)
                if ret.get("ok"):
                    self.history.set_recovery_dismissed(tid, True, new_state="verified")
                return {
                    **ret,
                    "action": "resumed_download",
                    "cleaned_tmp_files": cleaned_tmp,
                    "manifest_repair": norm,
                }

            # Case B: Uncertain upload completion (all chunks already confirmed in manifest)
            if diag["recovery_status"] == "uncertain_completion" and mf_path.is_file():
                mf = load_manifest(mf_path)
                mf.state = TransferState.UPLOADED
                save_manifest_atomic(mf, mf_path)
                updated = dict(row)
                updated["state"] = "uploaded"
                updated["bytes_uploaded"] = mf.size_bytes
                updated["chunk_count"] = mf.chunk_count
                updated["whole_file_sha256"] = mf.whole_file_sha256
                updated["error"] = None
                updated["operation_kind"] = "upload"
                updated["recovery_dismissed"] = 1
                updated["updated_at"] = utc_now_iso()
                self.history.upsert(updated)
                return {
                    "ok": True,
                    "transfer_id": tid,
                    "action": "reconciled",
                    "state": "uploaded",
                    "reuploaded_chunks": 0,
                    "confirmed_chunks": mf.chunk_count,
                    "cleaned_tmp_files": cleaned_tmp,
                    "manifest_repair": norm,
                }

            # Case C: Resumable upload under the exact same transfer_id (no duplicate records)
            src = Path(str(row["source_path"]))
            dests = list(diag["destinations"])
            job = TransferJob(
                transfer_id=tid,
                filename=src.name,
                source_path=src,
                output_path=tx_dir / f"verified_{src.name}",
                manifest_path=mf_path,
                chunks_dir=tx_dir / "chunks",
                dl_dir=tx_dir / "downloaded",
                chunk_size_bytes=int(row.get("chunk_size_bytes") or diag["chunk_size_bytes"] or 262_144),
                destinations=dests,
                policy="rr" if row.get("policy") == "rr" else "tams",
                replication_factor=max(1, int(row.get("replication_factor") or 1)),
                verify_round_trip=bool(row.get("verify_round_trip")),
                mode="mock" if all(d.startswith("mock:") for d in dests) else "live",
                size_bytes=src.stat().st_size,
                chunk_count=int(diag["total_chunks"]),
                created_at=str(row.get("created_at") or utc_now_iso()),
                state="uploading",
            )
            with self._lock:
                self._active_job = job
            self._record(job)
            self.activity.emit(
                transfer_id=tid,
                filename=job.filename,
                event_type="resumed",
                message=f"Session recovery resumed upload ({diag['confirmed_chunks']}/{diag['total_chunks']} confirmed): {job.filename}",
            )
            threading.Thread(target=self._run_job_thread, args=(job, True), daemon=True).start()
            return {
                "ok": True,
                "transfer_id": tid,
                "action": "resumed",
                "state": "uploading",
                "confirmed_chunks": diag["confirmed_chunks"],
                "remaining_chunks": diag["remaining_chunks"],
                "cleaned_tmp_files": cleaned_tmp,
                "manifest_repair": norm,
            }
        finally:
            with self._lock:
                self._recovery_in_flight.discard(tid)

    def retry_session(self, transfer_id: str) -> dict[str, Any]:
        """Restart a failed/corrupt session cleanly under the same transfer_id."""
        tid = transfer_id.strip()
        row = self.history.get_by_id(tid)
        if row is None or row.get("deleted_at"):
            return {"ok": False, "status_code": 404, "error": "Transfer session not found."}
        if tid in self.active_transfer_ids():
            return {"ok": False, "status_code": 409, "error": "Transfer is currently active."}

        diag = validate_recovery_state(row, self.work_dir, available_destinations=self.get_destinations())
        if not diag["can_retry"]:
            return {"ok": False, "status_code": 400, "error": diag["explanation"], "diagnosis": diag}

        if diag["operation_kind"] == "download":
            tx_dir = self.work_dir / tid
            cleanup_incomplete_writes(tx_dir)
            ret = self.retrieve_transfer(tid, overwrite=True)
            if ret.get("ok"):
                self.history.set_recovery_dismissed(tid, True, new_state="verified")
            return {**ret, "action": "retried_download"}

        tx_dir = self.work_dir / tid
        if _path_under(tx_dir, self.work_dir):
            cleanup_incomplete_writes(tx_dir)
            for sub in (tx_dir / "chunks", tx_dir / "downloaded"):
                if sub.is_dir():
                    shutil.rmtree(sub, ignore_errors=True)
            old_mf = tx_dir / "manifest.json"
            if old_mf.is_file():
                old_mf.unlink(missing_ok=True)
        tx_dir.mkdir(parents=True, exist_ok=True)

        src = Path(str(row["source_path"]))
        dests = list(diag["destinations"])
        job = TransferJob(
            transfer_id=tid,
            filename=src.name,
            source_path=src,
            output_path=tx_dir / f"verified_{src.name}",
            manifest_path=tx_dir / "manifest.json",
            chunks_dir=tx_dir / "chunks",
            dl_dir=tx_dir / "downloaded",
            chunk_size_bytes=int(row.get("chunk_size_bytes") or 262_144),
            destinations=dests,
            policy="rr" if row.get("policy") == "rr" else "tams",
            replication_factor=max(1, int(row.get("replication_factor") or 1)),
            verify_round_trip=bool(row.get("verify_round_trip")),
            mode="mock" if all(d.startswith("mock:") for d in dests) else "live",
            size_bytes=src.stat().st_size,
            created_at=str(row.get("created_at") or utc_now_iso()),
            state="splitting",
        )
        with self._lock:
            self._active_job = job
        self._record(job)
        threading.Thread(target=self._run_job_thread, args=(job, False), daemon=True).start()
        return {"ok": True, "transfer_id": tid, "action": "retried", "state": "splitting"}

    def discard_session(self, transfer_id: str) -> dict[str, Any]:
        """Dismiss an interrupted session and clean managed temporary staging files."""
        tid = transfer_id.strip()
        row = self.history.get_by_id(tid)
        if row is None or row.get("deleted_at"):
            return {"ok": False, "status_code": 404, "error": "Transfer session not found."}
        if tid in self.active_transfer_ids():
            return {"ok": False, "status_code": 409, "error": "Cannot discard an active transfer."}

        tx_dir = self.work_dir / tid
        cleaned = 0
        if _path_under(tx_dir, self.work_dir) and tx_dir.is_dir():
            cleaned = cleanup_incomplete_writes(tx_dir)
            for sub in (tx_dir / "chunks", tx_dir / "downloaded"):
                if sub.is_dir():
                    shutil.rmtree(sub, ignore_errors=True)
                    cleaned += 1

        self.history.set_recovery_dismissed(
            tid,
            True,
            new_state="cancelled",
            error="Discarded by user during session recovery.",
        )
        return {"ok": True, "transfer_id": tid, "action": "discarded", "cleaned_items": cleaned}

    def plan_transfer(
        self,
        *,
        source_paths: list[str] | None = None,
        file_specs: list[dict[str, Any]] | None = None,
        destinations: list[str] | None = None,
        chunk_size_bytes: int = 256 * 1024,
        policy: str = "tams",
        replication_factor: int = 1,
        replication_policy: str = "default",
        verify_round_trip: bool = False,
        free_disk_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Build a secret-free pre-upload transfer plan without touching remote providers."""
        files_in: list[dict[str, Any]] = []
        if file_specs is not None:
            for spec in file_specs:
                if not isinstance(spec, dict):
                    continue
                fname = str(spec.get("filename") or "").strip()
                try:
                    sz = int(spec.get("size_bytes", 0))
                except (TypeError, ValueError):
                    files_in.append({"filename": fname or "unnamed", "exists": False, "error": "Invalid file size."})
                    continue
                if sz < 0:
                    files_in.append({"filename": fname or "unnamed", "exists": False, "error": "File size cannot be negative."})
                    continue
                files_in.append({"filename": fname or "unnamed", "size_bytes": sz, "exists": True})
        elif source_paths:
            for raw_p in source_paths:
                cleaned = str(raw_p or "").strip()
                if not cleaned:
                    continue
                try:
                    if "\x00" in cleaned or ".." in Path(cleaned).parts:
                        raise ValueError("Invalid source path (null byte or traversal rejected).")
                    src = Path(cleaned).expanduser()
                    if not src.is_file():
                        raise FileNotFoundError(f"Source file not found: {src.name}")
                    sz = src.stat().st_size
                    files_in.append({"filename": src.name, "size_bytes": sz, "exists": True})
                except Exception as exc:
                    files_in.append(
                        {
                            "filename": Path(cleaned).name or "unnamed",
                            "exists": False,
                            "error": redact_secrets(str(exc)),
                        }
                    )

        free_bytes = free_disk_bytes
        if free_bytes is None:
            try:
                free_bytes = int(shutil.disk_usage(self.work_dir).free)
            except OSError:
                free_bytes = None

        plan = build_transfer_plan(
            files=files_in,
            destinations=list(destinations or []),
            available_destinations=self.get_destinations(),
            chunk_size_bytes=int(chunk_size_bytes),
            policy=policy,
            replication_factor=replication_factor,
            replication_policy=replication_policy,
            relay_url=self.effective_relay_url(),
            verify_round_trip=verify_round_trip,
            history_rows=self.history.list_recent(limit=200),
            free_disk_bytes=free_bytes,
        )
        return {"ok": True, "plan": plan}

    def _sync_chunks_from_manifest(self, job: TransferJob) -> None:
        if not job.manifest_path.is_file():
            return
        try:
            mf = load_manifest(job.manifest_path)
            job.chunk_count = mf.chunk_count
            job.whole_file_sha256 = mf.whole_file_sha256
            job.chunks_state = [
                {
                    "chunk_id": c.chunk_id,
                    "state": str(c.state),
                    "attempts": c.attempts,
                    "destinations": [f"{r.provider}:{r.destination_alias}" for r in c.remote_refs],
                }
                for c in sorted(mf.chunks, key=lambda x: x.chunk_id)
            ]
        except Exception:
            pass

    def _run_job_thread(self, job: TransferJob, resume: bool) -> None:
        try:
            asyncio.run(self._run_job_async(job, resume))
        except TransferCancelledError:
            job.state = "paused" if job.pause_event.is_set() else "cancelled"
            job.updated_at = utc_now_iso()
            self._sync_chunks_from_manifest(job)
            self._record(job)
        except Exception as exc:
            job.state = "failed"
            job.error = redact_secrets(f"{type(exc).__name__}: {exc}")
            job.updated_at = utc_now_iso()
            self._sync_chunks_from_manifest(job)
            self._record(job)
            self.activity.emit(
                transfer_id=job.transfer_id,
                filename=job.filename,
                event_type="failed",
                message=f"Transfer failed: {job.error}",
            )
            self._maybe_notify_native("TAMS: Transfer failed", f"{job.filename}: {job.error}")

    async def _build_routes(self, job: TransferJob) -> tuple[list[RouteDescriptor], list[Any]]:
        cfg: dict[str, Any] = {}
        if self.config_path.is_file():
            cfg = json.loads(self.config_path.read_text(encoding="utf-8"))

        adapters_to_close: list[Any] = []
        routes: list[RouteDescriptor] = []

        mock_adapter: LocalMockAdapter | None = None
        discord_urls: dict[str, str] = {}
        tg_aliases: dict[str, str] = {}
        want_r2 = False

        relay_url = self.effective_relay_url()
        relay_token = self.effective_relay_token()
        relay_adapters: dict[str, RelayProviderAdapter] = {}

        async def _get_relay_adapter(prov_name: str) -> RelayProviderAdapter:
            if prov_name not in relay_adapters:
                ra = RelayProviderAdapter(prov_name, relay_url, access_token=relay_token)
                await ra.__aenter__()
                adapters_to_close.append(ra)
                relay_adapters[prov_name] = ra
            return relay_adapters[prov_name]

        for d in job.destinations:
            prov, alias = d.split(":", 1)
            if prov == "mock":
                if mock_adapter is None:
                    mock_adapter = self._shared_mock_adapter
                routes.append(RouteDescriptor(DestinationRef("mock", alias), mock_adapter))
            elif prov == "discord":
                hooks = cfg.get("webhooks")
                try:
                    idx = int(alias.rsplit("-", 1)[-1]) - 1
                    url_val = hooks[idx] if isinstance(hooks, list) and 0 <= idx < len(hooks) else ""
                except ValueError:
                    url_val = ""
                if isinstance(url_val, str) and url_val.strip() and not url_val.strip().startswith("PASTE_"):
                    discord_urls[alias] = url_val.strip()
                elif relay_url:
                    ra = await _get_relay_adapter("discord")
                    routes.append(RouteDescriptor(DestinationRef("discord", alias), ra))
                else:
                    raise ValueError(f"Destination discord:{alias} is not configured (set Relay URL or config.json).")
            elif prov == "telegram":
                tg_ids = cfg.get("telegram-chat-ids")
                tg_tok = cfg.get("telegram-bot-api")
                if isinstance(tg_ids, dict) and tg_ids.get(alias) and isinstance(tg_tok, list) and tg_tok and str(tg_tok[0]).strip():
                    tg_aliases[alias] = str(tg_ids[alias])
                elif relay_url:
                    ra = await _get_relay_adapter("telegram")
                    routes.append(RouteDescriptor(DestinationRef("telegram", alias), ra))
                else:
                    raise ValueError(f"Destination telegram:{alias} is not configured (set Relay URL or config.json).")
            elif prov == "r2":
                r2_cfg = cfg.get("cloudflare-r2")
                if isinstance(r2_cfg, dict) and all(isinstance(r2_cfg.get(k), str) and r2_cfg[k].strip() and not r2_cfg[k].startswith("PASTE_") for k in ("endpoint_url", "bucket", "access_key_id", "secret_access_key")):
                    want_r2 = True
                elif relay_url:
                    ra = await _get_relay_adapter("r2")
                    routes.append(RouteDescriptor(DestinationRef("r2", alias), ra))
                else:
                    raise ValueError(f"Destination r2:{alias} is not configured (set Relay URL or config.json).")

        if discord_urls:
            d_adapter = DiscordWebhookAdapter(discord_urls)
            await d_adapter.__aenter__()
            adapters_to_close.append(d_adapter)
            for alias in sorted(discord_urls.keys()):
                routes.append(RouteDescriptor(DestinationRef("discord", alias), d_adapter))

        if tg_aliases:
            t_adapter = TelegramBotAdapter(cfg["telegram-bot-api"][0], tg_aliases)
            await t_adapter.__aenter__()
            adapters_to_close.append(t_adapter)
            for alias in sorted(tg_aliases.keys()):
                routes.append(RouteDescriptor(DestinationRef("telegram", alias), t_adapter))

        if want_r2:
            r2_cfg = cfg["cloudflare-r2"]
            r_adapter = CloudflareR2Adapter(
                endpoint_url=r2_cfg["endpoint_url"],
                bucket=r2_cfg["bucket"],
                access_key_id=r2_cfg["access_key_id"],
                secret_access_key=r2_cfg["secret_access_key"],
                region=r2_cfg.get("region", "auto"),
            )
            await r_adapter.__aenter__()
            adapters_to_close.append(r_adapter)
            routes.append(RouteDescriptor(DestinationRef("r2", "tams-r2-1"), r_adapter))

        return routes, adapters_to_close

    async def _run_job_async(self, job: TransferJob, resume: bool) -> None:
        t0 = time.perf_counter()
        job.state = "splitting"
        job.updated_at = utc_now_iso()
        self._record(job)

        mf = split_file_streaming(
            job.source_path,
            job.chunks_dir,
            job.manifest_path,
            job.chunk_size_bytes,
            transfer_id=job.transfer_id,
            resume=resume,
            cancel_event=job.cancel_event,
        )
        job.chunk_count = mf.chunk_count
        job.whole_file_sha256 = mf.whole_file_sha256
        self._sync_chunks_from_manifest(job)

        routes, to_close = await self._build_routes(job)
        try:
            job.state = "uploading"
            job.updated_at = utc_now_iso()
            self._record(job)

            _, up_sum = await schedule_upload_multipath(
                routes,
                job.manifest_path,
                job.chunks_dir,
                policy="rr" if job.policy == "rr" else "tams",
                num_workers=min(6, max(1, len(routes))),
                replication_factor=job.replication_factor,
                replication_policy=normalize_replication_policy(job.replication_policy),
                trace_store=self.trace_store,
            )
            job.bytes_uploaded = up_sum.bytes_uploaded
            job.per_destination_chunks = dict(up_sum.per_destination_chunks)
            job.throughput_mbps = up_sum.goodput_mbps
            job.elapsed_seconds = time.perf_counter() - t0
            job.record_throughput_sample(job.elapsed_seconds, up_sum.goodput_mbps)
            for d in job.destinations:
                job.cooldowns[d] = "active" if up_sum.per_destination_chunks.get(d, 0) > 0 else "idle"
            self._sync_chunks_from_manifest(job)

            if job.cancel_event.is_set():
                raise TransferCancelledError("Cancelled after upload.")

            # Phase 21: ordinary uploads finish at 'uploaded' with ZERO download requests.
            if not job.verify_round_trip:
                job.state = "uploaded"
                job.eta_seconds = None
                job.verified = False
                job.updated_at = utc_now_iso()
                self._sync_chunks_from_manifest(job)
                self._record(job)
                return

            job.state = "downloading"
            job.updated_at = utc_now_iso()
            self._record(job)

            _, dl_sum = await schedule_download_multipath(
                routes, job.manifest_path, job.dl_dir, num_workers=min(6, max(1, len(routes))),
                trace_store=self.trace_store,
            )
            job.bytes_downloaded = dl_sum.bytes_downloaded
            job.bytes_verified = dl_sum.bytes_verified
            job.elapsed_seconds = time.perf_counter() - t0
            if dl_sum.goodput_mbps > 0:
                job.record_throughput_sample(job.elapsed_seconds, dl_sum.goodput_mbps)
            self._sync_chunks_from_manifest(job)

            job.state = "verifying"
            done_mf = reassemble_file_streaming(
                job.manifest_path, job.dl_dir, job.output_path, overwrite=True
            )
            ok = verify_reassembled_file(done_mf, job.output_path)
            job.verified = bool(ok and done_mf.state == TransferState.VERIFIED)
            job.state = "verified" if job.verified else "failed"
            job.eta_seconds = None
            job.elapsed_seconds = time.perf_counter() - t0
            job.updated_at = utc_now_iso()
            self._sync_chunks_from_manifest(job)
            self._record(job)
            if job.verified:
                self.activity.emit(
                    transfer_id=job.transfer_id,
                    filename=job.filename,
                    event_type="completed",
                    message=f"Transfer verified ({job.size_bytes} bytes): {job.filename}",
                    verified=True,
                )
            else:
                self.activity.emit(
                    transfer_id=job.transfer_id,
                    filename=job.filename,
                    event_type="failed",
                    message=f"Transfer verification failed: {job.filename}",
                )
        finally:
            for adapter in to_close:
                await adapter.aclose()


def _path_under(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _preview_extra_roots(service: TransferService) -> list[Path]:
    """Return default Downloads, configured, and recent managed output folders allowed for safe previews."""
    cfg = service.settings_store.load()
    roots: list[Path] = []
    if service.default_downloads_dir is not None:
        roots.append(service.default_downloads_dir)
    for raw in [cfg.get("output_dir", ""), *cfg.get("recent_output_dirs", [])]:
        if raw:
            roots.append(Path(raw))
    return roots


PROTECTED_ADMIN_GET_PATHS: frozenset[str] = frozenset(
    {
        "/api/admin/summary",
        "/api/admin/activity_summary",
        "/api/admin/guest_activity",
        "/api/admin/guest_uploads",
        "/api/admin/traces",
        "/api/dashboard",
        "/api/dashboard/export",
        "/api/demo/report",
        "/api/storage",
        "/api/availability/status",
        "/api/visualizer/scenarios",
        "/api/visualizer/trace",
        "/api/visualizer/live",
    }
)

PROTECTED_ADMIN_POST_PATHS: frozenset[str] = frozenset(
    {
        "/api/demo/setup",
        "/api/storage/preview",
        "/api/storage/cleanup",
        "/api/availability/schedule",
        "/api/library/check_availability_batch",
    }
)


def make_handler(service: TransferService):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return  # quiet console output

        def _send_json(
            self,
            code: int,
            payload: dict[str, Any],
            *,
            extra_headers: list[tuple[str, str]] | None = None,
        ) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra_headers or []):
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _current_admin_session(self) -> dict[str, Any] | None:
            token = extract_session_cookie(self.headers.get("Cookie"))
            return service.admin_auth.verify_session(token)

        def _require_admin(self) -> bool:
            if self._current_admin_session() is not None:
                return True
            configured = service.admin_auth.is_configured()
            msg = (
                "Admin authentication required."
                if configured
                else "Admin access is not configured on this server."
            )
            self._send_json(
                401,
                {
                    "ok": False,
                    "auth_required": True,
                    "configured": configured,
                    "error": msg,
                },
            )
            return False

        def _record_guest_visit(self, *, force: bool = False) -> None:
            if self._current_admin_session() is not None:
                return
            try:
                trust = trust_proxy_headers_enabled()
                allow_geoip = geoip_lookup_enabled()
                resolve_lb = resolve_loopback_ip_enabled()
                remote = self.client_address[0] if self.client_address else ""
                raw_ip = extract_client_ip(remote, self.headers, trust_proxy=trust)
                device = parse_device_name(self.headers.get("User-Agent"))
                tkey = (raw_ip, device)
                now = time.monotonic()
                if not force:
                    with service._guest_throttle_lock:
                        prev = service._guest_throttle.get(tkey)
                        if prev is not None and (now - prev) < 15.0:
                            return
                with service._guest_throttle_lock:
                    if len(service._guest_throttle) > 1024:
                        service._guest_throttle.clear()
                    service._guest_throttle[tkey] = now

                addr = _parse_ip(raw_ip)
                needs_async = False
                if addr is not None and addr.is_loopback and allow_geoip and resolve_lb:
                    cached_self = _DEFAULT_GEOIP_CACHE.get_cached_self()
                    if cached_self is not None:
                        rec_ip, rec_loc = cached_self
                    else:
                        rec_ip, rec_loc = raw_ip, "Local"
                        needs_async = True
                elif addr is not None and addr.is_global and allow_geoip:
                    hdr_loc = derive_coarse_location(
                        raw_ip, self.headers, trust_proxy=trust, allow_geoip_lookup=False
                    )
                    if hdr_loc != "Unknown":
                        rec_ip, rec_loc = raw_ip, hdr_loc
                    else:
                        cached_loc = _DEFAULT_GEOIP_CACHE.get_cached_ip_location(raw_ip)
                        if cached_loc is not None:
                            rec_ip, rec_loc = raw_ip, cached_loc
                        else:
                            rec_ip, rec_loc = raw_ip, "Unknown"
                            needs_async = True
                else:
                    rec_ip = raw_ip
                    rec_loc = derive_coarse_location(
                        raw_ip,
                        self.headers,
                        trust_proxy=trust,
                        allow_geoip_lookup=allow_geoip,
                    )

                service.guest_activity.record_visit(ip=rec_ip, device_name=device, location=rec_loc)

                if needs_async:
                    with service._guest_throttle_lock:
                        if tkey in service._guest_enrich_inflight:
                            return
                        service._guest_enrich_inflight.add(tkey)

                    hdr_snapshot = dict(self.headers.items()) if self.headers else {}

                    def _enrich() -> None:
                        try:
                            new_ip, new_loc = resolve_guest_ip_and_location(
                                remote,
                                hdr_snapshot,
                                trust_proxy=trust,
                                allow_geoip_lookup=allow_geoip,
                                resolve_loopback=resolve_lb,
                            )
                            if (
                                (new_ip != raw_ip or new_loc not in ("Unknown", "Local"))
                                and service.guest_activity.db_path.is_file()
                            ):
                                service.guest_activity.replace_session_ip_location(
                                    old_ip=raw_ip,
                                    new_ip=new_ip,
                                    device_name=device,
                                    new_location=new_loc,
                                )
                        except Exception:
                            pass
                        finally:
                            with service._guest_throttle_lock:
                                service._guest_enrich_inflight.discard(tkey)

                    threading.Thread(target=_enrich, name="tams-guest-geoip", daemon=True).start()
            except Exception:
                pass

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/admin/auth/status":
                sess = self._current_admin_session()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "configured": service.admin_auth.is_configured(),
                        "authenticated": sess is not None,
                        "username": sess["username"] if sess is not None else None,
                    },
                )
                return
            if parsed.path in PROTECTED_ADMIN_GET_PATHS:
                if not self._require_admin():
                    return
                if parsed.path in ("/api/admin/guest_activity", "/api/admin/guest_uploads"):
                    local_tok = extract_session_cookie(self.headers.get("Cookie"))
                    relay_adm_tok = None
                    if local_tok:
                        with service._lock:
                            relay_adm_tok = service._relay_admin_tokens.get(local_tok)
                    relay_data = None
                    relay_url = service.effective_relay_url()
                    if relay_url and relay_adm_tok:
                        relay_data = fetch_relay_admin_activity(
                            relay_url,
                            admin_token=relay_adm_tok,
                            access_token=service.effective_relay_token(),
                        )
                    if parsed.path == "/api/admin/guest_activity":
                        merged_s: dict[tuple[str, str], dict[str, str]] = {}
                        for src_list in (
                            service.guest_activity.list_sessions(limit=100),
                            (relay_data.get("sessions") or []) if relay_data else [],
                        ):
                            for s in src_list:
                                if not isinstance(s, dict):
                                    continue
                                row = {
                                    "ip": str(s.get("ip") or "unknown")[:64],
                                    "device_name": str(s.get("device_name") or "Unknown Device")[:64],
                                    "location": str(s.get("location") or "Unknown")[:64],
                                    "last_seen_at": str(s.get("last_seen_at") or ""),
                                }
                                k = (row["ip"], row["device_name"])
                                prev = merged_s.get(k)
                                if prev is None or row["last_seen_at"] > prev["last_seen_at"]:
                                    merged_s[k] = {gk: row[gk] for gk in ("ip", "device_name", "location", "last_seen_at")}
                        sessions = sorted(merged_s.values(), key=lambda x: x["last_seen_at"], reverse=True)[:100]
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "sessions": sessions,
                                "relay_connected": bool(relay_data is not None),
                                "privacy_note": "Restricted identifiable records (IP, coarse device label, coarse location, timestamp). Not anonymous and excluded from exports.",
                            },
                        )
                        return
                    merged_u: dict[str, dict[str, Any]] = {}
                    for src_list in (
                        service.guest_upload_logs.list_uploads(limit=100),
                        (relay_data.get("uploads") or []) if relay_data else [],
                    ):
                        for u in src_list:
                            if not isinstance(u, dict):
                                continue
                            tid_u = str(u.get("transfer_id") or "").strip()[:120]
                            if not tid_u:
                                continue
                            fn_u = sanitize_upload_filename(str(u.get("filename") or "upload.bin"))
                            raw_ext_u = str(u.get("extension") or "").strip().lower()
                            ext_u = raw_ext_u[:20] if raw_ext_u.startswith(".") else extract_file_extension(fn_u)
                            row_u = {
                                "transfer_id": tid_u,
                                "ip": str(u.get("ip") or "unknown")[:64],
                                "device_name": str(u.get("device_name") or "Unknown Device")[:64],
                                "location": str(u.get("location") or "Unknown")[:64],
                                "filename": fn_u,
                                "extension": ext_u,
                                "size_bytes": max(0, int(u.get("size_bytes") or 0)),
                                "chunk_count": max(0, int(u.get("chunk_count") or 0)),
                                "uploaded_at": str(u.get("uploaded_at") or ""),
                            }
                            prev_u = merged_u.get(tid_u)
                            if prev_u is None or row_u["uploaded_at"] > prev_u["uploaded_at"]:
                                merged_u[tid_u] = {uk: row_u[uk] for uk in sorted(GUEST_UPLOAD_RECORD_KEYS)}
                    uploads = sorted(merged_u.values(), key=lambda x: x["uploaded_at"], reverse=True)[:100]
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "uploads": uploads,
                            "relay_connected": bool(relay_data is not None),
                            "privacy_note": "Restricted metadata-only upload log (filename, extension, size, chunk count, IP, coarse device, location, timestamp). Admin cannot view or download user files.",
                        },
                    )
                    return
                if parsed.path == "/api/admin/activity_summary":
                    self._send_json(200, service.get_admin_activity_summary())
                    return
                if parsed.path == "/api/admin/traces":
                    qs = parse_qs(parsed.query)
                    tid = (qs.get("transfer_id") or [""])[0].strip() or None
                    trace_id = (qs.get("trace_id") or [""])[0].strip() or None
                    op_id = (qs.get("operation_id") or [""])[0].strip() or None
                    lim_raw = (qs.get("limit") or ["200"])[0]
                    try:
                        lim = max(1, min(500, int(lim_raw)))
                    except ValueError:
                        lim = 200
                    try:
                        export = service.trace_store.export_bounded(
                            transfer_id=tid,
                            trace_id=trace_id,
                            operation_id=op_id,
                            limit=lim,
                        )
                    except ValueError as exc:
                        self._send_json(500, {"ok": False, "error": redact_secrets(str(exc))})
                        return
                    self._send_json(200, {"ok": True, **export})
                    return
            if parsed.path in ("/", "/index.html"):
                self._record_guest_visit(force=True)
                html = UI_HTML_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return
            if parsed.path == "/ui_theme.css":
                raw_css = UI_THEME_CSS_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/css; charset=utf-8")
                self.send_header("Content-Length", str(len(raw_css)))
                self.end_headers()
                self.wfile.write(raw_css)
                return
            if parsed.path == "/ui_shared.js":
                raw_js = UI_SHARED_JS_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(raw_js)))
                self.end_headers()
                self.wfile.write(raw_js)
                return
            if parsed.path == "/api/version":
                info = build_release_info()
                info["instance_id"] = service.instance_id
                info["pid"] = os.getpid()
                info["frozen"] = is_frozen()
                info["window_mode"] = service.window_mode
                self._send_json(200, info)
                return
            if parsed.path in ("/assets/tams_logo.png", "/assets/tams.ico", "/assets/startup_splash.mp4"):
                fname = parsed.path.rsplit("/", 1)[-1]
                target = ASSETS_DIR / fname
                if not target.is_file():
                    self._send_json(404, {"error": "Asset not found"})
                    return
                ctype = (
                    "image/png"
                    if fname.endswith(".png")
                    else ("image/x-icon" if fname.endswith(".ico") else "video/mp4")
                )
                size = target.stat().st_size
                range_hdr = self.headers.get("Range")
                if fname.endswith(".mp4") and range_hdr:
                    byte_range = parse_byte_range(range_hdr, size)
                    if byte_range is not None:
                        start, end = byte_range
                        length = end - start + 1
                        with target.open("rb") as fh:
                            fh.seek(start)
                            chunk = fh.read(length)
                        self.send_response(206)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.send_header("Cache-Control", "public, max-age=3600")
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                raw_asset = target.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(raw_asset)))
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self.wfile.write(raw_asset)
                return
            if parsed.path == "/api/diagnostics":
                qs = parse_qs(parsed.query)
                fmt = (qs.get("format") or ["json"])[0].strip().lower()
                as_dl = (qs.get("download") or ["0"])[0].strip().lower() in ("1", "true", "yes")
                try:
                    report = service.get_diagnostics()
                except ValueError as exc:
                    self._send_json(500, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
                if fmt in ("txt", "text"):
                    try:
                        text_bytes = format_diagnostic_text(report).encode("utf-8")
                    except ValueError as exc:
                        self._send_json(500, {"ok": False, "error": redact_secrets(str(exc))})
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    if as_dl:
                        self.send_header(
                            "Content-Disposition",
                            f'attachment; filename="tams-diagnostics-{stamp}.txt"',
                        )
                    self.send_header("Content-Length", str(len(text_bytes)))
                    self.end_headers()
                    self.wfile.write(text_bytes)
                    return
                raw_bytes = (json.dumps(report, indent=2) + "\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("X-Content-Type-Options", "nosniff")
                if as_dl:
                    self.send_header(
                        "Content-Disposition",
                        f'attachment; filename="tams-diagnostics-{stamp}.json"',
                    )
                self.send_header("Content-Length", str(len(raw_bytes)))
                self.end_headers()
                self.wfile.write(raw_bytes)
                return
            if parsed.path == "/api/locales":
                raw_loc = LOCALES_PATH.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw_loc)))
                self.end_headers()
                self.wfile.write(raw_loc)
                return
            if parsed.path == "/api/destinations":
                self._record_guest_visit()
                self._send_json(200, {"destinations": service.get_destinations()})
                return
            if parsed.path == "/api/relay/status":
                qs = parse_qs(parsed.query)
                force = (qs.get("force") or ["0"])[0].strip().lower() in ("1", "true", "yes")
                self._send_json(200, service.get_relay_status(force=force))
                return
            if parsed.path == "/api/progress/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                last_payload = ""
                try:
                    for tick in range(20):
                        st = service.get_status()
                        serialized = json.dumps(st)
                        if serialized != last_payload:
                            self.wfile.write(f"data: {serialized}\n\n".encode("utf-8"))
                            self.wfile.flush()
                            last_payload = serialized
                        elif tick % 10 == 0:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                        is_active = bool(st.get("active")) and st.get("state") in (
                            "created", "splitting", "uploading", "downloading", "verifying"
                        )
                        if not is_active and tick >= 2:
                            break
                        time.sleep(0.15)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                return
            if parsed.path == "/api/status":
                self._record_guest_visit()
                self._send_json(200, service.get_status())
                return
            if parsed.path == "/api/storage":
                self._send_json(200, scan_storage(service.work_dir, active_transfer_ids=service.active_transfer_ids()))
                return
            if parsed.path == "/api/storage/overview":
                self._send_json(200, service.get_storage_overview())
                return
            if parsed.path == "/api/desktop/status":
                self._send_json(200, service.get_desktop_status())
                return
            if parsed.path == "/api/availability/status":
                self._send_json(200, service.get_availability_monitor_status())
                return
            if parsed.path == "/api/recovery/sessions":
                self._send_json(200, service.list_recoverable_sessions())
                return
            if parsed.path == "/api/visualizer/scenarios":
                self._send_json(200, {"ok": True, "scenarios": list_visualizer_scenarios(ROOT_DIR)})
                return
            if parsed.path == "/api/visualizer/trace":
                qs = parse_qs(parsed.query)
                scen = (qs.get("scenario") or ["one_fast_two_slow"])[0].strip()
                pol = (qs.get("policy") or ["tams_adaptive"])[0].strip()
                try:
                    seed_v = int((qs.get("seed") or ["6401"])[0])
                    max_ev = int((qs.get("max_events") or ["240"])[0])
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "seed and max_events must be integers."})
                    return
                try:
                    trace = build_simulated_comparison_trace(
                        scen,
                        seed=seed_v,
                        tams_policy=pol,
                        max_events=max_ev,
                        root_dir=ROOT_DIR,
                    )
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(200, {"ok": True, "trace": trace})
                return
            if parsed.path == "/api/visualizer/live":
                self._send_json(200, {"ok": True, "snapshot": service.get_visualizer_live_snapshot()})
                return
            if parsed.path == "/api/library/chunk_map":
                qs = parse_qs(parsed.query)
                scope = (qs.get("scope") or [""])[0].strip().lower()
                if scope == "admin":
                    if not self._require_admin():
                        return
                    include_technical = True
                else:
                    include_technical = self._current_admin_session() is not None
                tid = (qs.get("transfer_id") or [""])[0].strip()
                if not tid:
                    self._send_json(400, {"ok": False, "error": "transfer_id is required."})
                    return
                try:
                    off_v = int((qs.get("offset") or ["0"])[0])
                    lim_v = int((qs.get("limit") or ["0"])[0])
                    gs_raw = (qs.get("group_size") or [""])[0].strip()
                    gs_v = int(gs_raw) if gs_raw else None
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "offset, limit, and group_size must be integers."})
                    return
                res = service.get_chunk_map(
                    tid,
                    offset=off_v,
                    limit=lim_v,
                    group_size=gs_v,
                    provider_filter=(qs.get("provider") or [""])[0].strip(),
                    state_filter=(qs.get("state") or [""])[0].strip(),
                    include_technical=include_technical,
                )
                self._send_json(200 if res.get("ok") else int(res.get("status_code", 400)), res)
                return
            if parsed.path == "/api/activity":
                qs = parse_qs(parsed.query)
                tid = (qs.get("transfer_id") or [""])[0].strip() or None
                search = (qs.get("search") or [""])[0]
                event_type = (qs.get("event_type") or [""])[0]
                date_range = (qs.get("date_range") or [""])[0]
                lim_raw = (qs.get("limit") or ["50"])[0]
                try:
                    lim = int(lim_raw)
                except ValueError:
                    lim = 50
                events = service.activity.list_events(
                    transfer_id=tid,
                    search=search,
                    event_type=event_type,
                    date_range=date_range,
                    limit=lim,
                )
                self._send_json(
                    200,
                    {
                        "events": events,
                        "total_matching": len(events),
                        "counts": service.activity.summary_counts(),
                    },
                )
                return
            if parsed.path == "/api/storage/preview":
                cats = list(body.get("categories", []))
                self._send_json(
                    200,
                    preview_cleanup(service.work_dir, categories=cats, active_transfer_ids=service.active_transfer_ids()),
                )
                return

            if parsed.path == "/api/storage/cleanup":
                cats = list(body.get("categories", []))
                confirmed = bool(body.get("confirm", False))
                try:
                    res = execute_cleanup(
                        service.work_dir,
                        categories=cats,
                        active_transfer_ids=service.active_transfer_ids(),
                        confirmed=confirmed,
                    )
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                self._send_json(200, res)
                return

            if parsed.path == "/api/demo/setup":
                res = setup_demo_workspace(service.work_dir / "demo-workspace")
                self._send_json(200, res)
                return

            if parsed.path == "/api/settings":
                qs = parse_qs(parsed.query)
                dest_raw = (qs.get("destinations") or [""])[0]
                dests = [d.strip() for d in dest_raw.split(",") if d.strip()]
                self._send_json(
                    200,
                    {
                        "settings": service.settings_store.load(),
                        "defaults": default_settings(),
                        "choices": provider_chunk_choices(dests or None),
                    },
                )
                return
            if parsed.path == "/api/demo/report":
                qs = parse_qs(parsed.query)
                mode = (qs.get("mode") or ["all"])[0]
                policy = (qs.get("policy") or ["all"])[0]
                label = (qs.get("label") or ["TAMS Course Demo Report"])[0]
                md = export_markdown_report(ROOT_DIR, mode=mode, policy=policy, run_label=label).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="tams_demo_report.md"')
                self.send_header("Content-Length", str(len(md)))
                self.end_headers()
                self.wfile.write(md)
                return
            if parsed.path == "/api/admin/summary":
                self._send_json(200, service.get_admin_summary())
                return
            if parsed.path == "/api/dashboard":
                qs = parse_qs(parsed.query)
                mode = (qs.get("mode") or ["all"])[0]
                policy = (qs.get("policy") or ["all"])[0]
                data = load_saved_evaluation_data(ROOT_DIR)
                filtered = filter_records(data["records"], mode=mode, policy=policy)
                self._send_json(
                    200,
                    {
                        "records": filtered,
                        "phase4_summary": data["phase4_summary"],
                        "sources": data["sources"],
                        "filter": {"mode": mode, "policy": policy},
                    },
                )
                return
            if parsed.path == "/api/dashboard/export":
                qs = parse_qs(parsed.query)
                mode = (qs.get("mode") or ["all"])[0]
                policy = (qs.get("policy") or ["all"])[0]
                fmt = (qs.get("format") or ["json"])[0].lower()
                data = load_saved_evaluation_data(ROOT_DIR)
                filtered = filter_records(data["records"], mode=mode, policy=policy)
                if fmt == "csv":
                    raw = export_records_csv(filtered).encode("utf-8")
                    ctype = "text/csv; charset=utf-8"
                    fname = f"tams_dashboard_{sanitize_filename(mode)}_{sanitize_filename(policy)}.csv"
                else:
                    raw = (json.dumps({"filter": {"mode": mode, "policy": policy}, "records": filtered}, indent=2) + "\n").encode("utf-8")
                    ctype = "application/json; charset=utf-8"
                    fname = f"tams_dashboard_{sanitize_filename(mode)}_{sanitize_filename(policy)}.json"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if parsed.path == "/api/batch":
                self._send_json(200, service.get_batch_status())
                return
            if parsed.path == "/api/transfers/queue":
                self._send_json(200, service.get_transfer_center_status())
                return
            if parsed.path == "/api/history":
                self._send_json(200, {"transfers": service.get_history()})
                return
            if parsed.path == "/api/collections":
                cols = service.history.list_collections()
                total_files, unfiled_count = service.history.count_collection_overview()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "collections": cols,
                        "total_files": total_files,
                        "unfiled_count": unfiled_count,
                        "trash_count": service.history.count_trash(),
                    },
                )
                return
            if parsed.path == "/api/library/trash":
                self._send_json(200, service.list_trash())
                return
            if parsed.path == "/api/library":
                self._record_guest_visit()
                qs = parse_qs(parsed.query)
                fav_raw = (qs.get("favorites") or [""])[0].strip().lower()
                rec_raw = (qs.get("recent") or [""])[0].strip().lower()
                items = service.get_library(
                    search=(qs.get("search") or [""])[0],
                    state=(qs.get("state") or [""])[0],
                    category=(qs.get("category") or [""])[0],
                    collection_id=(qs.get("collection_id") or [""])[0],
                    file_type=(qs.get("file_type") or [""])[0],
                    date_range=(qs.get("date_range") or [""])[0],
                    date_from=(qs.get("date_from") or [""])[0],
                    date_to=(qs.get("date_to") or [""])[0],
                    size_range=(qs.get("size_range") or [""])[0],
                    min_size=_parse_optional_nonneg_int((qs.get("min_size") or [""])[0]),
                    max_size=_parse_optional_nonneg_int((qs.get("max_size") or [""])[0]),
                    favorites_only=fav_raw in ("1", "true", "yes"),
                    recent_only=rec_raw in ("1", "true", "yes"),
                    sort=(qs.get("sort") or ["newest"])[0],
                )
                self._send_json(200, {"transfers": items, "total_matching": len(items)})
                return
            if parsed.path == "/api/library/item":
                qs = parse_qs(parsed.query)
                tid = (qs.get("transfer_id") or [""])[0].strip()
                item = service.get_library_item(tid) if tid else None
                if item is None:
                    self._send_json(404, {"ok": False, "error": "Transfer not found"})
                    return
                self._send_json(200, {"ok": True, "item": item})
                return
            if parsed.path == "/api/library/export":
                qs = parse_qs(parsed.query)
                tid = (qs.get("transfer_id") or [""])[0].strip()
                item = service.history.get_by_id(tid) if tid else None
                if item is None or not item.get("manifest_path") or not Path(item["manifest_path"]).is_file():
                    self._send_json(404, {"ok": False, "error": "Manifest not found"})
                    return
                raw = Path(item["manifest_path"]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{sanitize_filename(tid)}_manifest.json"')
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if parsed.path == "/api/backup/export":
                qs = parse_qs(parsed.query)
                inc_trash = (qs.get("include_trash") or ["0"])[0].strip().lower() in ("1", "true", "yes")
                inc_settings = (qs.get("include_settings") or ["1"])[0].strip().lower() not in ("0", "false", "no")
                as_dl = (qs.get("download") or ["0"])[0].strip().lower() in ("1", "true", "yes")
                try:
                    bundle = service.export_backup(
                        include_trash=inc_trash,
                        include_settings=inc_settings,
                    )
                except ValueError as exc:
                    self._send_json(500, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                raw_bytes = (json.dumps(bundle, indent=2) + "\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                if as_dl:
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
                    self.send_header(
                        "Content-Disposition",
                        f'attachment; filename="tams-catalog-backup-{stamp}.json"',
                    )
                self.send_header("Content-Length", str(len(raw_bytes)))
                self.end_headers()
                self.wfile.write(raw_bytes)
                return
            if parsed.path == "/api/library/preview":
                qs = parse_qs(parsed.query)
                tid = (qs.get("transfer_id") or [""])[0].strip()
                item = service.history.get_by_id(tid) if tid else None
                if item is None or item.get("state") != "verified" or not item.get("output_path"):
                    self._send_json(400, {"ok": False, "error": "Preview requires a verified local file."})
                    return
                safe_path = is_safe_preview_path(
                    item["output_path"],
                    service.work_dir,
                    extra_roots=_preview_extra_roots(service),
                )
                if safe_path is None:
                    self._send_json(404, {"ok": False, "error": "Verified file missing or outside allowed workspace."})
                    return
                info = classify_file(item["filename"])
                if info["preview_kind"] == "text":
                    try:
                        res = read_text_preview(safe_path)
                    except OSError as exc:
                        self._send_json(500, {"ok": False, "error": redact_secrets(f"{type(exc).__name__}: {exc}")})
                        return
                    if res["is_binary"]:
                        self._send_json(
                            415,
                            {
                                "ok": False,
                                "is_binary": True,
                                "error": "File contains binary data and cannot be previewed as text.",
                            },
                        )
                        return
                    payload = res["text"].encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("X-Tams-Truncated", "true" if res["truncated"] else "false")
                    self.send_header("X-Tams-Total-Bytes", str(res["total_bytes"]))
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if info["preview_kind"] not in ("image", "pdf", "audio", "video"):
                    self._send_json(415, {"ok": False, "error": f"Preview unsupported for format ({item['filename']})."})
                    return
                file_size = safe_path.stat().st_size
                range_hdr = self.headers.get("Range")
                if range_hdr:
                    byte_range = parse_byte_range(range_hdr, file_size)
                    if byte_range is None:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    start, end = byte_range
                    length = end - start + 1
                    self.send_response(206)
                    self.send_header("Content-Type", info["mime_type"])
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                    self.send_header("Content-Length", str(length))
                    self.end_headers()
                    remaining = length
                    with safe_path.open("rb") as handle:
                        handle.seek(start)
                        while remaining > 0:
                            block = handle.read(min(262144, remaining))
                            if not block:
                                break
                            self.wfile.write(block)
                            remaining -= len(block)
                    return
                self.send_response(200)
                self.send_header("Content-Type", info["mime_type"])
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(file_size))
                self.end_headers()
                with safe_path.open("rb") as handle:
                    while True:
                        block = handle.read(262144)
                        if not block:
                            break
                        self.wfile.write(block)
                return
            if parsed.path == "/api/library/preview_text":
                qs = parse_qs(parsed.query)
                tid = (qs.get("transfer_id") or [""])[0].strip()
                item = service.history.get_by_id(tid) if tid else None
                if item is None or item.get("state") != "verified" or not item.get("output_path"):
                    self._send_json(400, {"ok": False, "error": "Preview requires a verified local file."})
                    return
                safe_path = is_safe_preview_path(
                    item["output_path"],
                    service.work_dir,
                    extra_roots=_preview_extra_roots(service),
                )
                if safe_path is None:
                    self._send_json(404, {"ok": False, "error": "Verified file missing or outside allowed workspace."})
                    return
                info = classify_file(item["filename"])
                if info["preview_kind"] != "text":
                    self._send_json(415, {"ok": False, "error": f"Text preview unsupported for format ({item['filename']})."})
                    return
                try:
                    res = read_text_preview(safe_path)
                except OSError as exc:
                    self._send_json(500, {"ok": False, "error": redact_secrets(f"{type(exc).__name__}: {exc}")})
                    return
                if res["is_binary"]:
                    self._send_json(
                        415,
                        {
                            "ok": False,
                            "is_binary": True,
                            "error": "File contains binary data and cannot be previewed as text.",
                        },
                    )
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "transfer_id": tid,
                        "filename": item["filename"],
                        "mime_type": info["mime_type"],
                        **res,
                    },
                )
                return
            if parsed.path == "/api/library/archive":
                qs = parse_qs(parsed.query)
                tid = (qs.get("transfer_id") or [""])[0].strip()
                item = service.history.get_by_id(tid) if tid else None
                if item is None or item.get("state") != "verified" or not item.get("output_path"):
                    self._send_json(400, {"ok": False, "error": "Archive inspection requires a verified local file."})
                    return
                safe_path = is_safe_preview_path(
                    item["output_path"],
                    service.work_dir,
                    extra_roots=_preview_extra_roots(service),
                )
                if safe_path is None:
                    self._send_json(404, {"ok": False, "error": "Verified archive missing or outside allowed workspace."})
                    return
                info = classify_file(item["filename"])
                if info["preview_kind"] != "archive":
                    self._send_json(415, {"ok": False, "error": "Not a supported archive format."})
                    return
                try:
                    meta = inspect_archive_metadata(safe_path)
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(f"{type(exc).__name__}: {exc}")})
                    return
                self._send_json(200, {"ok": True, "transfer_id": tid, "filename": item["filename"], "archive": meta})
                return
            if parsed.path == "/api/library/retrieve":
                qs = parse_qs(parsed.query)
                tid = (qs.get("transfer_id") or [""])[0].strip()
                item = service.history.get_by_id(tid) if tid else None
                if item is None or item.get("state") != "verified" or not item.get("output_path"):
                    self._send_json(400, {"ok": False, "error": "Transfer is not verified or has no output file."})
                    return
                out_path = Path(item["output_path"])
                if not out_path.is_file():
                    self._send_json(404, {"ok": False, "error": "Verified output file is missing on disk."})
                    return
                safe_dl = sanitize_filename(item["filename"])
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{safe_dl}"')
                self.send_header("Content-Length", str(out_path.stat().st_size))
                self.end_headers()
                with out_path.open("rb") as handle:
                    while True:
                        block = handle.read(262144)
                        if not block:
                            break
                        self.wfile.write(block)
                return
            self._send_json(404, {"error": "Not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or "0")

            if parsed.path == "/api/admin/auth/logout":
                token = extract_session_cookie(self.headers.get("Cookie"))
                if token:
                    with service._lock:
                        service._relay_admin_tokens.pop(token, None)
                service.admin_auth.logout(token)
                clear_cookie = f"{ADMIN_SESSION_COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
                self._send_json(
                    200,
                    {"ok": True, "authenticated": False},
                    extra_headers=[("Set-Cookie", clear_cookie)],
                )
                return

            if parsed.path in PROTECTED_ADMIN_POST_PATHS:
                if not self._require_admin():
                    return

            if parsed.path == "/api/stage_file":
                max_browser_bytes = 512 * 1024 * 1024  # 512 MiB (accommodates large .wav files)
                if length > max_browser_bytes:
                    self._send_json(413, {"ok": False, "error": "Browser drop limit is 512 MiB; paste local path for larger files."})
                    return
                qs = parse_qs(parsed.query)
                raw_name = (qs.get("filename") or ["upload.bin"])[0]
                try:
                    safe_name = sanitize_filename(raw_name)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                stage_dir = service.work_dir / "staged" / uuid.uuid4().hex
                target = resolve_safe_child(stage_dir, safe_name)
                remaining = length
                staged = False
                try:
                    stage_dir.mkdir(parents=True)
                    with target.open("wb") as handle:
                        while remaining > 0:
                            block = self.rfile.read(min(262144, remaining))
                            if not block:
                                break
                            handle.write(block)
                            remaining -= len(block)
                    staged = remaining == 0
                except OSError:
                    pass
                finally:
                    if not staged:
                        with contextlib.suppress(OSError):
                            target.unlink(missing_ok=True)
                            stage_dir.rmdir()
                if not staged:
                    self._send_json(400, {"ok": False, "error": "The file did not finish staging. Retry the upload."})
                    return
                self._send_json(200, {"ok": True, "filename": safe_name, "source_path": str(target), "size_bytes": length})
                return

            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(400, {"ok": False, "error": "Invalid JSON body"})
                return

            if parsed.path == "/api/admin/auth/login":
                uname = str(body.get("username", ""))
                pw = str(body.get("password", ""))
                ok, token, code, msg = service.admin_auth.authenticate(uname, pw)
                if not ok or token is None:
                    self._send_json(code, {"ok": False, "authenticated": False, "error": msg})
                    return
                relay_url = service.effective_relay_url()
                if relay_url:
                    relay_adm_tok = relay_admin_login(
                        relay_url,
                        username=uname.strip(),
                        password=pw,
                        access_token=service.effective_relay_token(),
                    )
                    if relay_adm_tok:
                        with service._lock:
                            service._relay_admin_tokens[token] = relay_adm_tok
                cookie_val = f"{ADMIN_SESSION_COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/"
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "authenticated": True,
                        "username": uname.strip(),
                        "message": msg,
                    },
                    extra_headers=[("Set-Cookie", cookie_val)],
                )
                return

            if parsed.path == "/api/upload_file":
                try:
                    safe_name = sanitize_filename(str(body.get("filename", "sample.bin")))
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                size_bytes = int(body.get("size_bytes", 1024 * 1024))
                stage_dir = service.work_dir / "staged"
                stage_dir.mkdir(parents=True, exist_ok=True)
                target = resolve_safe_child(stage_dir, f"{uuid.uuid4().hex[:6]}_{safe_name}")
                pattern = bytes((i * 19) % 256 for i in range(4096))
                with target.open("wb") as handle:
                    rem = max(0, min(size_bytes, 100 * 1024 * 1024))
                    while rem > 0:
                        chunk = pattern[: min(len(pattern), rem)]
                        handle.write(chunk)
                        rem -= len(chunk)
                self._send_json(200, {"ok": True, "source_path": str(target), "size_bytes": target.stat().st_size})
                return

            if parsed.path == "/api/library/download":
                tid = str(body.get("transfer_id", "")).strip()
                if not tid:
                    self._send_json(400, {"ok": False, "error": "transfer_id is required."})
                    return
                out_arg = (
                    str(body["output_dir"]).strip()
                    if "output_dir" in body and body["output_dir"] is not None
                    else None
                )
                res = service.download_transfer(
                    tid,
                    output_dir=out_arg,
                    overwrite=bool(body.get("overwrite", False)),
                )
                code = 200 if res.get("ok") else int(res.get("status_code", 400))
                self._send_json(code, res)
                return

            if parsed.path == "/api/library/reveal":
                tid = str(body.get("transfer_id", "")).strip()
                if not tid:
                    self._send_json(400, {"ok": False, "error": "transfer_id is required."})
                    return
                res = service.reveal_saved_file(tid)
                code = 200 if res.get("ok") else int(res.get("status_code", 400))
                self._send_json(code, res)
                return

            if parsed.path == "/api/desktop/open_folder":
                target = str(body.get("target", "")).strip()
                recent_path = str(body.get("path", "")).strip()
                dry_run = bool(body.get("dry_run", False))
                res = service.open_managed_folder(target, recent_path=recent_path, dry_run=dry_run)
                code = 200 if res.get("ok") else int(res.get("status_code", 400))
                self._send_json(code, res)
                return

            if parsed.path == "/api/desktop/test_notification":
                dry_run = bool(body.get("dry_run", False))
                res = service.send_test_notification(dry_run=dry_run)
                code = 200 if res.get("ok") else int(res.get("status_code", 400))
                self._send_json(code, res)
                return

            if parsed.path == "/api/library/check_availability":
                tid = str(body.get("transfer_id", "")).strip()
                if not tid:
                    self._send_json(400, {"ok": False, "error": "transfer_id is required."})
                    return
                res = service.check_availability(tid)
                self._send_json(200 if res.get("ok") else 404, res)
                return

            if parsed.path == "/api/library/check_availability_batch":
                raw_ids = body.get("transfer_ids")
                tids = [str(x) for x in raw_ids] if isinstance(raw_ids, list) else None
                res = service.check_availability_batch(
                    transfer_ids=tids,
                    max_files=int(body.get("max_files", DEFAULT_MAX_FILES_PER_RUN)),
                    max_chunks=int(body.get("max_chunks", DEFAULT_MAX_CHUNKS_PER_RUN)),
                    only_stale_or_unchecked=bool(body.get("only_stale_or_unchecked", True)),
                )
                self._send_json(200, res)
                return

            if parsed.path == "/api/recovery/resume":
                tid = str(body.get("transfer_id", "")).strip()
                if not tid:
                    self._send_json(400, {"ok": False, "error": "transfer_id is required."})
                    return
                res = service.resume_session(tid)
                self._send_json(200 if res.get("ok") else int(res.get("status_code", 400)), res)
                return

            if parsed.path == "/api/recovery/retry":
                tid = str(body.get("transfer_id", "")).strip()
                if not tid:
                    self._send_json(400, {"ok": False, "error": "transfer_id is required."})
                    return
                res = service.retry_session(tid)
                self._send_json(200 if res.get("ok") else int(res.get("status_code", 400)), res)
                return

            if parsed.path == "/api/recovery/discard":
                tid = str(body.get("transfer_id", "")).strip()
                if not tid:
                    self._send_json(400, {"ok": False, "error": "transfer_id is required."})
                    return
                res = service.discard_session(tid)
                self._send_json(200 if res.get("ok") else int(res.get("status_code", 400)), res)
                return

            if parsed.path == "/api/availability/schedule":
                if "enabled" not in body or "interval_minutes" not in body:
                    self._send_json(400, {"ok": False, "error": "enabled and interval_minutes are required."})
                    return
                raw_interval = body.get("interval_minutes")
                raw_stale = body.get("stale_after_minutes")
                try:
                    interval_val = int(raw_interval)
                    stale_val = int(raw_stale) if raw_stale is not None else None
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "interval_minutes and stale_after_minutes must be integers."})
                    return
                res = service.update_availability_schedule(
                    enabled=bool(body.get("enabled")),
                    interval_minutes=interval_val,
                    stale_after_minutes=stale_val,
                )
                self._send_json(200 if res.get("ok") else int(res.get("status_code", 400)), res)
                return

            if parsed.path == "/api/retrieve":
                tid = str(body.get("transfer_id", "")).strip()
                out_opt = body.get("output_path")
                dir_opt = body.get("output_dir")
                overwrite_flag = bool(body.get("overwrite", False))
                if not tid:
                    self._send_json(400, {"ok": False, "error": "transfer_id is required."})
                    return
                res = service.retrieve_transfer(
                    tid,
                    output_path=str(out_opt).strip() if out_opt else None,
                    output_dir=str(dir_opt).strip() if dir_opt else None,
                    overwrite=overwrite_flag,
                )
                code = 200 if res.get("ok") else int(res.get("status_code", 400))
                self._send_json(code, res)
                return

            if parsed.path == "/api/plan":
                self._record_guest_visit()
                try:
                    csize = int(body.get("chunk_size_bytes", 256 * 1024))
                    rep = int(body.get("replication_factor", 1))
                except (TypeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "chunk_size_bytes and replication_factor must be integers."})
                    return
                raw_paths = body.get("source_paths")
                raw_specs = body.get("file_specs")
                res = service.plan_transfer(
                    source_paths=[str(x) for x in raw_paths] if isinstance(raw_paths, list) else None,
                    file_specs=raw_specs if isinstance(raw_specs, list) else None,
                    destinations=[str(x) for x in body.get("destinations", [])] if isinstance(body.get("destinations"), list) else [],
                    chunk_size_bytes=csize,
                    policy=str(body.get("policy", "tams")),
                    replication_factor=rep,
                    replication_policy=str(body.get("replication_policy", "default")),
                    verify_round_trip=bool(body.get("verify_round_trip", False)),
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if parsed.path == "/api/start":
                self._record_guest_visit()
                res = service.start_transfer(
                    source_path=str(body.get("source_path", "")),
                    destinations=list(body.get("destinations", [])),
                    chunk_size_bytes=int(body.get("chunk_size_bytes", 256 * 1024)),
                    policy=str(body.get("policy", "tams")),
                    replication_factor=int(body.get("replication_factor", 1)),
                    replication_policy=str(body.get("replication_policy", "default")),
                    verify_round_trip=bool(body.get("verify_round_trip", False)),
                    resume=bool(body.get("resume", False)),
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if parsed.path == "/api/pause":
                self._send_json(200, service.pause())
                return

            if parsed.path == "/api/cancel":
                self._send_json(200, service.cancel())
                return

            if parsed.path == "/api/resume":
                with service._lock:
                    job = service._active_job
                if job is None:
                    self._send_json(400, {"ok": False, "error": "No paused transfer to resume."})
                    return
                res = service.start_transfer(
                    source_path=str(job.source_path),
                    destinations=job.destinations,
                    chunk_size_bytes=job.chunk_size_bytes,
                    policy=job.policy,
                    replication_factor=job.replication_factor,
                    replication_policy=job.replication_policy,
                    resume=True,
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if parsed.path == "/api/storage":
                self._send_json(200, scan_storage(service.work_dir, active_transfer_ids=service.active_transfer_ids()))
                return
            if parsed.path == "/api/storage/overview":
                self._send_json(200, service.get_storage_overview())
                return
            if parsed.path == "/api/desktop/status":
                self._send_json(200, service.get_desktop_status())
                return
            if parsed.path == "/api/activity":
                qs = parse_qs(parsed.query)
                tid = (qs.get("transfer_id") or [""])[0].strip() or None
                search = (qs.get("search") or [""])[0]
                event_type = (qs.get("event_type") or [""])[0]
                date_range = (qs.get("date_range") or [""])[0]
                lim_raw = (qs.get("limit") or ["50"])[0]
                try:
                    lim = int(lim_raw)
                except ValueError:
                    lim = 50
                events = service.activity.list_events(
                    transfer_id=tid,
                    search=search,
                    event_type=event_type,
                    date_range=date_range,
                    limit=lim,
                )
                self._send_json(
                    200,
                    {
                        "events": events,
                        "total_matching": len(events),
                        "counts": service.activity.summary_counts(),
                    },
                )
                return
            if parsed.path == "/api/storage/preview":
                cats = list(body.get("categories", []))
                self._send_json(
                    200,
                    preview_cleanup(service.work_dir, categories=cats, active_transfer_ids=service.active_transfer_ids()),
                )
                return

            if parsed.path == "/api/storage/cleanup":
                cats = list(body.get("categories", []))
                confirmed = bool(body.get("confirm", False))
                try:
                    res = execute_cleanup(
                        service.work_dir,
                        categories=cats,
                        active_transfer_ids=service.active_transfer_ids(),
                        confirmed=confirmed,
                    )
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                    return
                self._send_json(200, res)
                return

            if parsed.path == "/api/demo/setup":
                res = setup_demo_workspace(service.work_dir / "demo-workspace")
                self._send_json(200, res)
                return

            if parsed.path == "/api/settings":
                dests = body.get("destinations")
                dest_list = [str(d) for d in dests] if isinstance(dests, list) else None
                try:
                    saved = service.settings_store.save(body, destinations=dest_list)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                service.invalidate_relay_cache()
                self._send_json(200, {"ok": True, "settings": saved})
                return

            if parsed.path == "/api/settings/reset":
                reset_vals = service.settings_store.reset()
                self._send_json(200, {"ok": True, "settings": reset_vals})
                return

            if parsed.path == "/api/settings/theme":
                theme = str(body.get("theme", "")).strip().lower()
                try:
                    saved = service.settings_store.set_theme(theme)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(200, {"ok": True, "theme": saved["theme"], "settings": saved})
                return

            if parsed.path == "/api/settings/locale":
                locale = str(body.get("locale", "")).strip()
                try:
                    saved = service.settings_store.set_locale(locale)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(200, {"ok": True, "locale": saved["locale"], "settings": saved})
                return

            if parsed.path == "/api/settings/density":
                density = str(body.get("density", "")).strip().lower()
                try:
                    saved = service.settings_store.set_density(density)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(200, {"ok": True, "density": saved["density"], "settings": saved})
                return

            if parsed.path == "/api/settings/reduced_motion":
                mode = str(body.get("reduced_motion", "")).strip().lower()
                try:
                    saved = service.settings_store.set_reduced_motion(mode)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(
                    200,
                    {"ok": True, "reduced_motion": saved["reduced_motion"], "settings": saved},
                )
                return

            if parsed.path == "/api/settings/shortcuts":
                raw_en = body.get("keyboard_shortcuts_enabled")
                if not isinstance(raw_en, bool):
                    self._send_json(400, {"ok": False, "error": "keyboard_shortcuts_enabled must be a boolean."})
                    return
                try:
                    saved = service.settings_store.set_keyboard_shortcuts_enabled(raw_en)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "keyboard_shortcuts_enabled": saved["keyboard_shortcuts_enabled"],
                        "settings": saved,
                    },
                )
                return

            if parsed.path == "/api/onboarding/complete":
                completed = bool(body.get("completed", True))
                try:
                    saved = service.settings_store.set_onboarding_completed(completed)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(
                    200,
                    {"ok": True, "onboarding_completed": saved["onboarding_completed"], "settings": saved},
                )
                return

            if parsed.path == "/api/batch/enqueue":
                res = service.enqueue_batch(
                    source_paths=list(body.get("source_paths", [])),
                    destinations=list(body.get("destinations", [])),
                    chunk_size_bytes=int(body.get("chunk_size_bytes", 256 * 1024)),
                    policy=str(body.get("policy", "tams")),
                    replication_factor=int(body.get("replication_factor", 1)),
                    replication_policy=str(body.get("replication_policy", "default")),
                    submission_id=str(body["submission_id"]) if body.get("submission_id") is not None else None,
                )
                self._send_json(200 if res.get("ok") else int(res.get("status_code", 400)), res)
                return

            if parsed.path == "/api/batch/pause":
                res = service.pause_batch_job(str(body.get("job_id", "")).strip())
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if parsed.path == "/api/batch/resume":
                res = service.resume_batch_job(str(body.get("job_id", "")).strip())
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if parsed.path == "/api/batch/cancel":
                res = service.cancel_batch_job(str(body.get("job_id", "")).strip())
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if parsed.path == "/api/batch/retry":
                res = service.retry_batch_job(str(body.get("job_id", "")).strip())
                code = 200 if res.get("ok") else int(res.get("status_code", 400))
                self._send_json(code, res)
                return

            if parsed.path == "/api/retry":
                res = service.retry_active_transfer()
                code = 200 if res.get("ok") else int(res.get("status_code", 400))
                self._send_json(code, res)
                return

            if parsed.path == "/api/transfers/pause_all":
                self._send_json(200, service.pause_all_transfers())
                return

            if parsed.path == "/api/transfers/resume_all":
                self._send_json(200, service.resume_all_transfers())
                return

            if parsed.path == "/api/transfers/retry_failed":
                self._send_json(200, service.retry_failed_transfers())
                return

            if parsed.path == "/api/transfers/clear_finished":
                self._send_json(200, service.clear_finished_transfers())
                return

            if parsed.path == "/api/collections":
                name = str(body.get("name", ""))
                parent_raw = body.get("parent_id")
                parent_id = str(parent_raw).strip() if parent_raw else None
                try:
                    col = service.history.create_collection(name, parent_id=parent_id)
                except FileExistsError as exc:
                    self._send_json(409, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(200, {"ok": True, "collection": col})
                return

            if parsed.path == "/api/collections/rename":
                cid = str(body.get("collection_id", "")).strip()
                name = str(body.get("name", ""))
                if not cid:
                    self._send_json(400, {"ok": False, "error": "collection_id is required."})
                    return
                try:
                    col = service.history.rename_collection(cid, name)
                except LookupError as exc:
                    self._send_json(404, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                except FileExistsError as exc:
                    self._send_json(409, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(200, {"ok": True, "collection": col})
                return

            if parsed.path == "/api/collections/move":
                cid = str(body.get("collection_id", "")).strip()
                parent_raw = body.get("parent_id")
                parent_id = str(parent_raw).strip() if parent_raw else None
                if not cid:
                    self._send_json(400, {"ok": False, "error": "collection_id is required."})
                    return
                try:
                    col = service.history.move_collection(cid, parent_id)
                except LookupError as exc:
                    self._send_json(404, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                except FileExistsError as exc:
                    self._send_json(409, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(200, {"ok": True, "collection": col})
                return

            if parsed.path == "/api/collections/delete":
                cid = str(body.get("collection_id", "")).strip()
                if not cid:
                    self._send_json(400, {"ok": False, "error": "collection_id is required."})
                    return
                try:
                    res = service.history.delete_collection(cid)
                except LookupError as exc:
                    self._send_json(404, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(200, {"ok": True, **res})
                return

            if parsed.path == "/api/library/move":
                tid = str(body.get("transfer_id", "")).strip()
                cid_raw = body.get("collection_id")
                cid = str(cid_raw).strip() if cid_raw else None
                if not tid:
                    self._send_json(400, {"ok": False, "error": "transfer_id is required."})
                    return
                try:
                    ok = service.history.set_collection(tid, cid)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                if not ok:
                    self._send_json(404, {"ok": False, "error": "Transfer not found."})
                    return
                col = service.history.get_collection(cid) if cid else None
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "transfer_id": tid,
                        "collection_id": col["collection_id"] if col else None,
                        "collection_name": col["name"] if col else "",
                        "collection_path": col["path_label"] if col else "",
                    },
                )
                return

            if parsed.path == "/api/library/category":
                tid = str(body.get("transfer_id", "")).strip()
                cat = str(body.get("category", "")).strip()
                if not tid:
                    self._send_json(400, {"ok": False, "error": "transfer_id is required."})
                    return
                ok = service.history.set_category(tid, cat)
                self._send_json(200 if ok else 404, {"ok": ok})
                return

            if parsed.path == "/api/library/favorite":
                tid = str(body.get("transfer_id", "")).strip()
                if not tid:
                    self._send_json(400, {"ok": False, "error": "transfer_id is required."})
                    return
                fav = bool(body.get("favorite", False))
                ok = service.history.set_favorite(tid, fav)
                self._send_json(
                    200 if ok else 404,
                    {"ok": ok, "transfer_id": tid, "is_favorite": fav} if ok else {"ok": False, "error": "Transfer not found."},
                )
                return

            if parsed.path == "/api/library/view":
                view = str(body.get("library_view", "")).strip().lower()
                try:
                    saved = service.settings_store.set_library_view(view)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(str(exc))})
                    return
                self._send_json(200, {"ok": True, "library_view": saved["library_view"], "settings": saved})
                return

            if parsed.path == "/api/library/import":
                mf_raw = body.get("manifest")
                if not isinstance(mf_raw, dict):
                    self._send_json(400, {"ok": False, "error": "Expected JSON object under 'manifest'."})
                    return
                try:
                    res = service.import_manifest(mf_raw, category=str(body.get("category", "")))
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": redact_secrets(f"{type(exc).__name__}: {exc}")})
                    return
                self._send_json(200, res)
                return

            if parsed.path == "/api/library/trash":
                res = service.soft_delete_transfer(str(body.get("transfer_id", "")))
                code = 200 if res.get("ok") else int(res.get("status_code", 400))
                self._send_json(code, res)
                return

            if parsed.path == "/api/library/restore":
                res = service.restore_transfer(str(body.get("transfer_id", "")))
                code = 200 if res.get("ok") else int(res.get("status_code", 400))
                self._send_json(code, res)
                return

            if parsed.path == "/api/library/delete_permanent":
                res = service.permanent_delete_transfer(
                    str(body.get("transfer_id", "")),
                    confirm=bool(body.get("confirm", False)),
                )
                code = 200 if res.get("ok") else int(res.get("status_code", 400))
                self._send_json(code, res)
                return

            if parsed.path == "/api/library/trash/empty":
                res = service.empty_trash(confirm=bool(body.get("confirm", False)))
                code = 200 if res.get("ok") else int(res.get("status_code", 400))
                self._send_json(code, res)
                return

            if parsed.path == "/api/backup/validate":
                backup_raw = body.get("backup") if isinstance(body, dict) and "backup" in body else body
                report = service.validate_backup(backup_raw)
                self._send_json(200, report)
                return

            if parsed.path == "/api/backup/restore":
                if not isinstance(body, dict) or "backup" not in body:
                    self._send_json(400, {"ok": False, "error": "Expected JSON object under 'backup'."})
                    return
                res = service.restore_backup(
                    body.get("backup"),
                    restore_settings=bool(body.get("restore_settings", False)),
                    conflict_policy=str(body.get("conflict_policy", "skip")),
                )
                self._send_json(200 if res.get("ok") else 400, res)
                return

            self._send_json(404, {"error": "Not found"})

    return Handler


def run_server(
    host: str | None = None,
    port: int = 8765,
    *,
    service: TransferService | None = None,
    on_ready: Any = None,
) -> None:
    load_admin_env_file([ROOT_DIR / ".env"])
    bind_host = host if host is not None else (os.environ.get(ENV_HOST, "").strip() or "127.0.0.1")
    if geoip_lookup_enabled() and resolve_loopback_ip_enabled():
        warm_self_geoip_async()
    svc = service if service is not None else TransferService(default_downloads_dir=default_user_downloads_dir())
    server = ThreadingHTTPServer((bind_host, port), make_handler(svc))
    actual_port = int(server.server_address[1])
    svc.start_availability_monitor()
    print(f"[TAMS UI] {APP_NAME} v{__version__} listening on http://{bind_host}:{actual_port} (Ctrl+C to stop)", flush=True)
    if callable(on_ready):
        on_ready(actual_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[TAMS UI] Stopped.", flush=True)
    finally:
        summary = svc.prepare_shutdown()
        if summary["paused_active"] or summary["paused_batch_jobs"]:
            print(
                f"[TAMS UI] Shutdown paused active transfer(s) for recovery "
                f"(single={int(summary['paused_active'])}, batch={summary['paused_batch_jobs']}).",
                flush=True,
            )
        server.server_close()


if __name__ == "__main__":
    run_server(
        service=TransferService(
            enable_native_notifications=True,
            default_downloads_dir=default_user_downloads_dir(),
        )
    )
