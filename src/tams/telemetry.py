"""SQLite telemetry logger and CSV exporter for TAMS experiments.

Schema Notes:
    The base specification lists:
        run_id, scheduler, chunk_id, endpoint_id, status_code, bytes_sent,
        dispatch_time, completion_time, latency_ms, retry_after.

    To preserve all telemetry collected by ``endpoints.py`` without data loss,
    this module also records:
        - ratelimit_limit (int | None): from ``X-RateLimit-Limit``
        - ratelimit_remaining (int | None): from ``X-RateLimit-Remaining``
        - ratelimit_reset_after (float | None): from ``X-RateLimit-Reset-After``
        - reroute_latency_ms (float | None): TAMS 429-to-redispatch delay
        - error (str | None): exception class name on transport failures

    Any unavailable value (e.g., missing rate-limit headers on a transport
    timeout, or ``retry_after`` on a 204 success) is stored as ``NULL`` in
    SQLite and exported as an empty field (``""`` / ``NaN`` in pandas) in CSV.
"""

from __future__ import annotations

import csv
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from tams.endpoints import UploadResult

EXPORT_COLUMNS: tuple[str, ...] = (
    "run_id",
    "scheduler",
    "chunk_id",
    "endpoint_id",
    "status_code",
    "bytes_sent",
    "dispatch_time",
    "completion_time",
    "latency_ms",
    "retry_after",
    "ratelimit_limit",
    "ratelimit_remaining",
    "ratelimit_reset_after",
    "reroute_latency_ms",
    "error",
)

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS request_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    scheduler TEXT NOT NULL,
    chunk_id INTEGER NOT NULL,
    endpoint_id TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    bytes_sent INTEGER NOT NULL,
    dispatch_time REAL NOT NULL,
    completion_time REAL NOT NULL,
    latency_ms REAL NOT NULL,
    retry_after REAL,
    ratelimit_limit INTEGER,
    ratelimit_remaining INTEGER,
    ratelimit_reset_after REAL,
    reroute_latency_ms REAL,
    error TEXT
);
"""

_CREATE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_request_events_scheduler_run
ON request_events (scheduler, run_id);
"""

_INSERT_SQL = """
INSERT INTO request_events (
    run_id,
    scheduler,
    chunk_id,
    endpoint_id,
    status_code,
    bytes_sent,
    dispatch_time,
    completion_time,
    latency_ms,
    retry_after,
    ratelimit_limit,
    ratelimit_remaining,
    ratelimit_reset_after,
    reroute_latency_ms,
    error
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""


class TelemetryLogger:
    """Persists per-request upload telemetry to SQLite and exports CSV reports."""

    def __init__(self, db_path: str | Path = "telemetry.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(_CREATE_TABLE_SQL)
        self._conn.execute(_CREATE_INDEX_SQL)
        self._conn.commit()

    def __enter__(self) -> TelemetryLogger:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def _to_row_tuple(
        self,
        run_id: str,
        scheduler: str,
        result: UploadResult,
        reroute_latency_ms: float | None = None,
    ) -> tuple[Any, ...]:
        return (
            run_id,
            scheduler,
            result.chunk_id,
            result.endpoint_id,
            result.status_code,
            result.bytes_sent,
            result.dispatch_ts,
            result.complete_ts,
            result.latency_ms,
            result.retry_after,
            result.ratelimit_limit,
            result.ratelimit_remaining,
            result.ratelimit_reset_after,
            reroute_latency_ms,
            result.error,
        )

    def log_attempt(
        self,
        run_id: str,
        scheduler: str,
        result: UploadResult,
        *,
        reroute_latency_ms: float | None = None,
        commit: bool = True,
    ) -> None:
        """Write a single HTTP request attempt (2xx, 429, or transport error)."""
        self._conn.execute(
            _INSERT_SQL,
            self._to_row_tuple(run_id, scheduler, result, reroute_latency_ms),
        )
        if commit:
            self._conn.commit()

    def log_attempts(
        self,
        run_id: str,
        scheduler: str,
        results: Iterable[UploadResult],
    ) -> None:
        """Batch-write multiple HTTP request attempts in a single transaction."""
        rows = [self._to_row_tuple(run_id, scheduler, res) for res in results]
        if not rows:
            return
        self._conn.executemany(_INSERT_SQL, rows)
        self._conn.commit()

    def _build_query(
        self,
        *,
        scheduler: str | None = None,
        run_id: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if scheduler is not None:
            clauses.append("scheduler = ?")
            params.append(scheduler)
        if run_id is not None:
            clauses.append("run_id = ?")
            params.append(run_id)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cols_sql = ", ".join(EXPORT_COLUMNS)
        sql = f"SELECT {cols_sql} FROM request_events {where_sql} ORDER BY id ASC;"
        return sql, params

    def fetch_events(
        self,
        *,
        scheduler: str | None = None,
        run_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return recorded events as dictionaries ordered by insertion."""
        sql, params = self._build_query(scheduler=scheduler, run_id=run_id)
        cursor = self._conn.execute(sql, params)
        return [dict(row) for row in cursor.fetchall()]

    def export_csv(
        self,
        output_path: str | Path,
        *,
        scheduler: str | None = None,
        run_id: str | None = None,
    ) -> Path:
        """Export recorded SQLite events to a CSV file."""
        dest = Path(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)

        sql, params = self._build_query(scheduler=scheduler, run_id=run_id)
        cursor = self._conn.execute(sql, params)

        with dest.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(EXPORT_COLUMNS)
            for row in cursor:
                writer.writerow(
                    ["" if row[col] is None else row[col] for col in EXPORT_COLUMNS]
                )
        return dest


def _run_local_verification() -> None:
    """Verify SQLite logging and CSV export with synthetic UploadResult records."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        db_file = tmp_path / "telemetry.db"
        rr_csv = tmp_path / "results_rr.csv"
        tams_csv = tmp_path / "results_tams.csv"

        with TelemetryLogger(db_file) as logger:
            logger.log_attempt(
                run_id="run-001",
                scheduler="baseline_rr",
                result=UploadResult(
                    endpoint_id="endpoint-1",
                    chunk_id=0,
                    dispatch_ts=1000.0,
                    complete_ts=1000.12,
                    status_code=204,
                    bytes_sent=524288,
                    latency_ms=120.0,
                    ratelimit_limit=5,
                    ratelimit_remaining=4,
                    ratelimit_reset_after=2.0,
                    retry_after=None,
                ),
            )
            logger.log_attempt(
                run_id="run-001",
                scheduler="baseline_rr",
                result=UploadResult(
                    endpoint_id="endpoint-2",
                    chunk_id=1,
                    dispatch_ts=1000.2,
                    complete_ts=1000.28,
                    status_code=429,
                    bytes_sent=524288,
                    latency_ms=80.0,
                    ratelimit_limit=5,
                    ratelimit_remaining=0,
                    ratelimit_reset_after=1.85,
                    retry_after=1.85,
                ),
            )
            logger.log_attempt(
                run_id="run-001",
                scheduler="tams",
                result=UploadResult(
                    endpoint_id="endpoint-3",
                    chunk_id=1,
                    dispatch_ts=1000.3,
                    complete_ts=1000.45,
                    status_code=204,
                    bytes_sent=524288,
                    latency_ms=150.0,
                    ratelimit_limit=5,
                    ratelimit_remaining=4,
                    ratelimit_reset_after=2.0,
                    retry_after=None,
                ),
                reroute_latency_ms=20.0,
            )
            logger.log_attempt(
                run_id="run-001",
                scheduler="tams",
                result=UploadResult(
                    endpoint_id="endpoint-1",
                    chunk_id=2,
                    dispatch_ts=1000.5,
                    complete_ts=1001.5,
                    status_code=0,
                    bytes_sent=524288,
                    latency_ms=1000.0,
                    ratelimit_limit=None,
                    ratelimit_remaining=None,
                    ratelimit_reset_after=None,
                    retry_after=None,
                    error="ConnectTimeout",
                ),
            )

            logger.export_csv(rr_csv, scheduler="baseline_rr")
            logger.export_csv(tams_csv, scheduler="tams")

            all_events = logger.fetch_events()
            assert len(all_events) == 4

        with rr_csv.open("r", encoding="utf-8", newline="") as f:
            rr_rows = list(csv.DictReader(f))
        assert len(rr_rows) == 2
        assert rr_rows[0]["status_code"] == "204"
        assert rr_rows[0]["retry_after"] == ""
        assert rr_rows[1]["status_code"] == "429"
        assert rr_rows[1]["retry_after"] == "1.85"

        with tams_csv.open("r", encoding="utf-8", newline="") as f:
            tams_rows = list(csv.DictReader(f))
        assert len(tams_rows) == 2
        assert tams_rows[0]["reroute_latency_ms"] == "20.0"
        assert tams_rows[1]["status_code"] == "0"
        assert tams_rows[1]["error"] == "ConnectTimeout"
        assert tams_rows[1]["ratelimit_remaining"] == ""

    print("[PASS] telemetry.py SQLite logging, NULL handling, and CSV export")


if __name__ == "__main__":
    _run_local_verification()
