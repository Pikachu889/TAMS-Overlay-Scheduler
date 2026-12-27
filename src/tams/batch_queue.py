"""Persistent per-file batch transfer queue for TAMS Phase 13.

Stored in the existing SQLite history database (``batch_jobs`` table) with zero
credentials or file contents. Supports crash-safe restart recovery: jobs left
in ``running`` are downgraded to ``paused`` on restart, while ``verified`` jobs
remain complete.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

from tams.manifest import utc_now_iso
from tams.security import redact_secrets

VALID_BATCH_STATES: frozenset[str] = frozenset(
    {"queued", "running", "paused", "cancelled", "uploaded", "verified", "failed"}
)


def _compute_total_chunks(size_bytes: int, chunk_size_bytes: int) -> int:
    if size_bytes <= 0 or chunk_size_bytes <= 0:
        return 0
    return math.ceil(size_bytes / chunk_size_bytes)


class BatchQueueStore:
    """SQLite-backed per-file batch job persistence (zero secrets)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS batch_jobs (
                    job_id TEXT PRIMARY KEY,
                    source_path TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    chunk_size_bytes INTEGER NOT NULL,
                    destinations_json TEXT NOT NULL,
                    policy TEXT NOT NULL,
                    replication_factor INTEGER NOT NULL DEFAULT 1,
                    replication_policy TEXT NOT NULL DEFAULT 'default',
                    state TEXT NOT NULL,
                    transfer_id TEXT,
                    bytes_uploaded INTEGER NOT NULL DEFAULT 0,
                    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
                    bytes_verified INTEGER NOT NULL DEFAULT 0,
                    completed_chunks INTEGER NOT NULL DEFAULT 0,
                    total_chunks INTEGER NOT NULL DEFAULT 0,
                    per_destination_json TEXT NOT NULL DEFAULT '{}',
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            # Non-destructive migration for pre-Phase 29 databases
            cols = {row[1] for row in conn.execute("PRAGMA table_info(batch_jobs)").fetchall()}
            if "completed_chunks" not in cols:
                conn.execute("ALTER TABLE batch_jobs ADD COLUMN completed_chunks INTEGER NOT NULL DEFAULT 0")
            if "total_chunks" not in cols:
                conn.execute("ALTER TABLE batch_jobs ADD COLUMN total_chunks INTEGER NOT NULL DEFAULT 0")
            if "per_destination_json" not in cols:
                conn.execute("ALTER TABLE batch_jobs ADD COLUMN per_destination_json TEXT NOT NULL DEFAULT '{}'")
            if "batch_id" not in cols:
                conn.execute("ALTER TABLE batch_jobs ADD COLUMN batch_id TEXT")
            if "replication_policy" not in cols:
                conn.execute("ALTER TABLE batch_jobs ADD COLUMN replication_policy TEXT NOT NULL DEFAULT 'default'")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS batch_submissions (
                    submission_id TEXT PRIMARY KEY,
                    request_digest TEXT NOT NULL,
                    job_ids_json TEXT NOT NULL
                )"""
            )
            conn.commit()
        self.recover_after_restart()

    def recover_after_restart(self) -> int:
        """Downgrade any interrupted ``running`` jobs to ``paused`` on startup."""
        now = utc_now_iso()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            cur = conn.execute(
                """
                UPDATE batch_jobs
                SET state = 'paused',
                    error = COALESCE(error, 'Interrupted by service restart; ready to resume.'),
                    updated_at = ?
                WHERE state = 'running'
                """,
                (now,),
            )
            conn.commit()
            return int(cur.rowcount)

    def enqueue(
        self,
        *,
        source_path: str,
        destinations: list[str],
        chunk_size_bytes: int = 256 * 1024,
        policy: str = "tams",
        replication_factor: int = 1,
        replication_policy: str = "default",
    ) -> dict[str, Any]:
        return self.enqueue_many(
            source_paths=[source_path],
            destinations=destinations,
            chunk_size_bytes=chunk_size_bytes,
            policy=policy,
            replication_factor=replication_factor,
            replication_policy=replication_policy,
        )[0]

    def enqueue_many(
        self,
        *,
        source_paths: list[str],
        destinations: list[str],
        chunk_size_bytes: int,
        policy: str,
        replication_factor: int,
        replication_policy: str = "default",
        submission_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Commit one upload selection atomically and replay an acknowledged submission."""
        now = utc_now_iso()
        pol = "rr" if policy == "rr" else "tams"
        rep_policy = "provider_diverse" if str(replication_policy or "").strip().lower() == "provider_diverse" else "default"
        eff_chunk = max(1024, int(chunk_size_bytes))
        replicas = max(2 if rep_policy == "provider_diverse" else 1, int(replication_factor))
        sources = [Path(path).expanduser() for path in source_paths]
        request = json.dumps([[str(src) for src in sources], destinations, eff_chunk, pol, replicas, rep_policy])
        digest = hashlib.sha256(request.encode("utf-8")).hexdigest()
        destinations_json = json.dumps(destinations)

        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            if submission_id:
                prior = conn.execute(
                    "SELECT request_digest, job_ids_json FROM batch_submissions WHERE submission_id = ?",
                    (submission_id,),
                ).fetchone()
                if prior is not None:
                    if prior["request_digest"] != digest:
                        raise ValueError("This upload submission already has a different selection.")
                    return self._submission_jobs(conn, json.loads(prior["job_ids_json"]))

            batch_id = submission_id or f"batch-{uuid.uuid4().hex[:10]}"
            records = []
            for src in sources:
                try:
                    size = src.stat().st_size if src.is_file() else None
                except OSError:
                    size = None
                records.append((
                    f"job-{uuid.uuid4().hex[:10]}", batch_id, str(src), src.name, size or 0, eff_chunk,
                    destinations_json, pol, replicas, rep_policy, "queued" if size is not None else "failed",
                    _compute_total_chunks(size or 0, eff_chunk),
                    None if size is not None else f"Source file not found: {src.name}", now, now,
                ))
            conn.executemany(
                """
                INSERT INTO batch_jobs (
                    job_id, batch_id, source_path, filename, size_bytes, chunk_size_bytes,
                    destinations_json, policy, replication_factor, replication_policy, state,
                    transfer_id, bytes_uploaded, bytes_downloaded, bytes_verified,
                    completed_chunks, total_chunks, per_destination_json,
                    error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, 0, 0, 0, ?, '{}', ?, ?, ?)
                """,
                records,
            )
            job_ids = [record[0] for record in records]
            if submission_id:
                conn.execute(
                    "INSERT INTO batch_submissions VALUES (?, ?, ?)",
                    (submission_id, digest, json.dumps(job_ids)),
                )
            return self._submission_jobs(conn, job_ids)

    def _submission_jobs(self, conn: sqlite3.Connection, job_ids: list[str]) -> list[dict[str, Any]]:
        jobs = []
        for job_id in job_ids:
            row = conn.execute("SELECT * FROM batch_jobs WHERE job_id = ?", (job_id,)).fetchone()
            jobs.append(self._decode(row) if row is not None else {"job_id": job_id, "state": "removed"})
        return jobs

    def _decode(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["destinations"] = json.loads(d.pop("destinations_json"))
        raw_pd = d.pop("per_destination_json", "{}")
        d["per_destination_chunks"] = json.loads(raw_pd) if raw_pd else {}
        d["replication_policy"] = str(d.get("replication_policy") or "default")
        return d

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM batch_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._decode(row) if row is not None else None

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM batch_jobs ORDER BY created_at ASC, rowid ASC").fetchall()
            return [self._decode(r) for r in rows]

    def next_queued_job(self) -> dict[str, Any] | None:
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM batch_jobs WHERE state = 'queued' ORDER BY created_at ASC, rowid ASC LIMIT 1"
            ).fetchone()
            return self._decode(row) if row is not None else None

    def update_job(
        self,
        job_id: str,
        *,
        state: str | None = None,
        transfer_id: str | None = None,
        size_bytes: int | None = None,
        bytes_uploaded: int | None = None,
        bytes_downloaded: int | None = None,
        bytes_verified: int | None = None,
        completed_chunks: int | None = None,
        total_chunks: int | None = None,
        per_destination_chunks: dict[str, int] | None = None,
        error: str | None = ...,  # type: ignore[assignment]
    ) -> bool:
        fields: list[str] = []
        params: list[Any] = []
        if state is not None:
            if state not in VALID_BATCH_STATES:
                raise ValueError(f"Invalid batch job state: {state!r}")
            fields.append("state = ?")
            params.append(state)
        if transfer_id is not None:
            fields.append("transfer_id = ?")
            params.append(transfer_id)
        if size_bytes is not None:
            fields.append("size_bytes = ?")
            params.append(max(0, int(size_bytes)))
        if bytes_uploaded is not None:
            fields.append("bytes_uploaded = ?")
            params.append(int(bytes_uploaded))
        if bytes_downloaded is not None:
            fields.append("bytes_downloaded = ?")
            params.append(int(bytes_downloaded))
        if bytes_verified is not None:
            fields.append("bytes_verified = ?")
            params.append(int(bytes_verified))
        if completed_chunks is not None:
            fields.append("completed_chunks = ?")
            params.append(int(completed_chunks))
        if total_chunks is not None:
            fields.append("total_chunks = ?")
            params.append(int(total_chunks))
        if per_destination_chunks is not None:
            fields.append("per_destination_json = ?")
            params.append(json.dumps(dict(per_destination_chunks), sort_keys=True))
        if error is not ...:
            fields.append("error = ?")
            params.append(redact_secrets(str(error)) if error is not None else None)
        fields.append("updated_at = ?")
        params.append(utc_now_iso())
        params.append(job_id)

        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            cur = conn.execute(
                f"UPDATE batch_jobs SET {', '.join(fields)} WHERE job_id = ?",
                params,
            )
            conn.commit()
            return cur.rowcount > 0

    def clear_finished(self) -> int:
        """Delete only finished queue records (uploaded, verified, cancelled).

        Leaves active (queued/running), paused, and failed jobs intact and never
        modifies transfer history, manifests, or files on disk.
        """
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            cur = conn.execute(
                "DELETE FROM batch_jobs WHERE state IN ('uploaded', 'verified', 'cancelled')"
            )
            conn.commit()
            return int(cur.rowcount)

    def aggregate_summary(self, jobs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if jobs is None:
            jobs = self.list_jobs()
        counts = {s: 0 for s in VALID_BATCH_STATES}
        total_bytes = 0
        uploaded = 0
        downloaded = 0
        verified = 0
        completed_chunks = 0
        total_chunks = 0
        per_dest_total: dict[str, int] = {}
        for j in jobs:
            st = j["state"]
            if st in counts:
                counts[st] += 1
            total_bytes += int(j["size_bytes"])
            uploaded += int(j["bytes_uploaded"])
            downloaded += int(j["bytes_downloaded"])
            verified += int(j["bytes_verified"])
            completed_chunks += int(j.get("completed_chunks") or 0)
            total_chunks += int(j.get("total_chunks") or 0)
            for dk, cnt in (j.get("per_destination_chunks") or {}).items():
                per_dest_total[dk] = per_dest_total.get(dk, 0) + int(cnt)
        uploaded_pct = round((uploaded / total_bytes) * 100.0, 1) if total_bytes > 0 else (
            100.0 if jobs and counts["uploaded"] + counts["verified"] == len(jobs) else 0.0
        )
        pct = round((verified / total_bytes) * 100.0, 1) if total_bytes > 0 else (
            100.0 if jobs and counts["verified"] == len(jobs) else 0.0
        )
        return {
            "total_jobs": len(jobs),
            "counts": counts,
            "total_bytes": total_bytes,
            "bytes_uploaded": uploaded,
            "bytes_downloaded": downloaded,
            "bytes_verified": verified,
            "completed_chunks": completed_chunks,
            "total_chunks": total_chunks,
            "uploaded_percent": uploaded_pct,
            "verified_percent": pct,
            "per_destination_chunks": per_dest_total,
        }

    def group_batches(self, jobs: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        """Group jobs by persisted ``batch_id`` without losing per-file distinctions."""
        if jobs is None:
            jobs = self.list_jobs()
        buckets: dict[str, list[dict[str, Any]]] = {}
        order: list[str] = []
        for j in jobs:
            bid = str(j.get("batch_id") or f"single-{j['job_id']}")
            if bid not in buckets:
                buckets[bid] = []
                order.append(bid)
            buckets[bid].append(j)

        grouped: list[dict[str, Any]] = []
        for bid in order:
            items = buckets[bid]
            counts = {"active": 0, "queued": 0, "paused": 0, "failed": 0, "completed": 0, "total": len(items)}
            total_bytes = 0
            uploaded = 0
            downloaded = 0
            verified = 0
            completed_chunks = 0
            total_chunks = 0
            per_dest: dict[str, int] = {}
            max_mbps = 0.0
            for j in items:
                st = str(j.get("state") or "")
                if st == "running":
                    counts["active"] += 1
                elif st == "queued":
                    counts["queued"] += 1
                elif st == "paused":
                    counts["paused"] += 1
                elif st in ("failed", "cancelled"):
                    counts["failed"] += 1
                elif st in ("uploaded", "verified"):
                    counts["completed"] += 1
                total_bytes += int(j.get("size_bytes") or 0)
                uploaded += int(j.get("bytes_uploaded") or 0)
                downloaded += int(j.get("bytes_downloaded") or 0)
                verified += int(j.get("bytes_verified") or 0)
                completed_chunks += int(j.get("completed_chunks") or 0)
                total_chunks += int(j.get("total_chunks") or 0)
                mbps = float(j.get("throughput_mbps") or 0.0)
                if mbps > max_mbps:
                    max_mbps = mbps
                for dk, cnt in (j.get("per_destination_chunks") or {}).items():
                    per_dest[dk] = per_dest.get(dk, 0) + int(cnt)

            has_active = (counts["active"] + counts["queued"]) > 0
            if total_bytes > 0:
                pct: float | None = min(100.0, round((uploaded / total_bytes) * 100.0, 1))
            elif counts["completed"] == len(items) and items:
                pct = 100.0
            elif has_active:
                pct = None
            else:
                pct = 0.0

            remaining = max(0, total_bytes - uploaded)
            if max_mbps > 0 and remaining > 0:
                rate_bps = (max_mbps * 1_000_000.0) / 8.0
                eta: float | None = round(remaining / rate_bps, 1) if rate_bps > 0 else None
            else:
                eta = None

            grouped.append(
                {
                    "batch_id": bid,
                    "created_at": str(items[0].get("created_at") or ""),
                    "job_count": len(items),
                    "is_multi_file": len(items) > 1,
                    "counts": counts,
                    "total_bytes": total_bytes,
                    "bytes_uploaded": uploaded,
                    "bytes_downloaded": downloaded,
                    "bytes_verified": verified,
                    "completed_chunks": completed_chunks,
                    "total_chunks": total_chunks,
                    "percent": pct,
                    "throughput_mbps": round(max_mbps, 2),
                    "eta_seconds": eta,
                    "per_destination_chunks": per_dest,
                    "job_ids": [str(j["job_id"]) for j in items],
                }
            )
        return grouped
