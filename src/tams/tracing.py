"""Structured, bounded, secret-free request tracing for TAMS (Item 7).

Correlates desktop scheduling events, relay handling, and provider attempts
using a parent ``trace_id`` (one logical chunk operation) and distinct
``attempt_id`` values (one per HTTP/adapter attempt).

Design rules:
  - ``trace_id`` is strictly separate from ``operation_id`` (deduplication key).
  - All local durations are measured with monotonic clocks (never subtract
    wall-clock timestamps from different machines to infer one-way latency).
  - Credentials, Authorization/Token headers, full URLs, local filesystem
    paths, and raw file contents are stripped/rejected before storage or export.
  - Storage is bounded via a ring buffer so traces cannot grow without limit.
"""

from __future__ import annotations

import random
import re
import threading
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any

from tams.manifest import utc_now_iso
from tams.security import redact_secrets

HEADER_TRACE_ID = "X-TAMS-Trace-Id"
HEADER_ATTEMPT_ID = "X-TAMS-Attempt-Id"
HEADER_RELAY_DURATION_MS = "X-TAMS-Relay-Duration-Ms"
HEADER_UPSTREAM_DURATION_MS = "X-TAMS-Upstream-Duration-Ms"
HEADER_REPLAY = "X-TAMS-Replay"

DEFAULT_MAX_TRACE_ENTRIES = 500

_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s'\"<>]+")
_POSIX_PATH_RE = re.compile(r"(?:/Users/|/home/|/var/|/tmp/)[^\s'\"<>]+")

_FORBIDDEN_EXPORT_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "secret",
        "password",
        "authorization",
        "webhook",
        "api_key",
        "access_key",
        "cookie",
        "url",
        "local_path",
    }
)


def new_trace_id() -> str:
    """Create a parent trace ID representing one logical chunk operation."""
    return f"tr-{uuid.uuid4().hex[:16]}"


def new_attempt_id() -> str:
    """Create a distinct attempt ID representing one request dispatch."""
    return f"att-{uuid.uuid4().hex[:12]}"


def sanitize_trace_text(raw: str | None) -> str | None:
    """Strip credentials, full URLs, and local filesystem paths from trace strings."""
    if raw is None:
        return None
    text = redact_secrets(str(raw))
    text = _URL_RE.sub("<URL_OMITTED>", text)
    text = _WIN_PATH_RE.sub("<PATH_OMITTED>", text)
    text = _POSIX_PATH_RE.sub("<PATH_OMITTED>", text)
    return text[:240]


def _round_opt(val: float | None) -> float | None:
    if val is None:
        return None
    return round(max(0.0, float(val)), 3)


@dataclass(slots=True)
class AttemptTraceRecord:
    """One sanitized request attempt inside a logical chunk operation trace."""

    trace_id: str
    attempt_id: str
    transfer_id: str
    chunk_id: int
    operation: str
    provider: str
    destination_alias: str
    transport_path: str
    attempt_number: int
    outcome: str
    bytes_transferred: int = 0
    operation_id: str | None = None
    status_code: int | None = None
    retry_reason: str | None = None
    cooldown_reason: str | None = None
    retry_after_s: float | None = None
    queue_wait_ms: float | None = None
    client_duration_ms: float | None = None
    relay_duration_ms: float | None = None
    upstream_duration_ms: float | None = None
    relay_timing_available: bool = False
    missing_measurements: list[str] = field(default_factory=list)
    recorded_at: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        self.trace_id = sanitize_trace_text(self.trace_id) or new_trace_id()
        self.attempt_id = sanitize_trace_text(self.attempt_id) or new_attempt_id()
        self.operation_id = sanitize_trace_text(self.operation_id)
        self.transfer_id = sanitize_trace_text(self.transfer_id) or "unknown"
        self.operation = (self.operation or "upload").strip().lower()
        self.provider = (self.provider or "unknown").strip().lower()
        self.destination_alias = sanitize_trace_text(self.destination_alias) or "unknown"
        self.transport_path = "relay" if str(self.transport_path).lower() == "relay" else "direct"
        self.outcome = (self.outcome or "error").strip().lower()
        self.retry_reason = sanitize_trace_text(self.retry_reason)
        self.cooldown_reason = sanitize_trace_text(self.cooldown_reason)
        self.retry_after_s = _round_opt(self.retry_after_s)
        self.queue_wait_ms = _round_opt(self.queue_wait_ms)
        self.client_duration_ms = _round_opt(self.client_duration_ms)
        self.relay_duration_ms = _round_opt(self.relay_duration_ms)
        self.upstream_duration_ms = _round_opt(self.upstream_duration_ms)
        self.relay_timing_available = bool(
            self.transport_path == "relay"
            and (self.relay_duration_ms is not None or self.upstream_duration_ms is not None)
        )
        missing = list(self.missing_measurements)
        if self.queue_wait_ms is None and "queue_wait_ms" not in missing:
            missing.append("queue_wait_ms")
        if self.client_duration_ms is None and "client_duration_ms" not in missing:
            missing.append("client_duration_ms")
        if self.transport_path == "relay":
            if self.relay_duration_ms is None and "relay_duration_ms" not in missing:
                missing.append("relay_duration_ms")
            if self.upstream_duration_ms is None and "upstream_duration_ms" not in missing:
                missing.append("upstream_duration_ms")
        self.missing_measurements = missing

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def assert_trace_export_clean(obj: Any, path: str = "trace_export") -> None:
    """Recursively verify exported traces contain no secrets, URLs, or local paths."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            for bad in _FORBIDDEN_EXPORT_KEYS:
                if kl == bad or bad in kl.split("_"):
                    raise ValueError(f"Forbidden key {k!r} found in trace export at {path}.")
            assert_trace_export_clean(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            assert_trace_export_clean(item, f"{path}[{idx}]")
    elif isinstance(obj, str):
        if redact_secrets(obj) != obj:
            raise ValueError(f"Credential pattern detected in trace export at {path}.")
        if _URL_RE.search(obj):
            raise ValueError(f"Raw URL detected in trace export at {path}.")
        if _WIN_PATH_RE.search(obj) or _POSIX_PATH_RE.search(obj):
            raise ValueError(f"Local filesystem path detected in trace export at {path}.")


class TraceStore:
    """Thread-safe bounded ring buffer for sanitized request attempt traces."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_TRACE_ENTRIES,
        sample_rate: float = 1.0,
        seed: int | None = None,
    ) -> None:
        self.max_entries = max(1, int(max_entries))
        self.sample_rate = max(0.0, min(1.0, float(sample_rate)))
        self._rng = random.Random(seed)
        self._lock = threading.Lock()
        self._entries: deque[dict[str, Any]] = deque(maxlen=self.max_entries)
        self._recorded_total = 0
        self._evicted_count = 0
        self._sampled_out_count = 0

    def record(self, entry: AttemptTraceRecord) -> bool:
        """Record a sanitized attempt trace; non-``ok`` outcomes are always kept."""
        with self._lock:
            if entry.outcome == "ok" and self.sample_rate < 1.0:
                if self._rng.random() > self.sample_rate:
                    self._sampled_out_count += 1
                    return False
            if len(self._entries) >= self.max_entries:
                self._evicted_count += 1
            self._entries.append(entry.to_dict())
            self._recorded_total += 1
            return True

    def query(
        self,
        *,
        transfer_id: str | None = None,
        trace_id: str | None = None,
        operation_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return matching trace records (newest-last ordering preserved)."""
        clamped = max(1, min(self.max_entries, int(limit or 100)))
        with self._lock:
            rows = list(self._entries)
        out: list[dict[str, Any]] = []
        for row in rows:
            if transfer_id and row.get("transfer_id") != transfer_id:
                continue
            if trace_id and row.get("trace_id") != trace_id:
                continue
            if operation_id and row.get("operation_id") != operation_id:
                continue
            out.append(dict(row))
        return out[-clamped:]

    def summary(self) -> dict[str, Any]:
        """Return secret-free bounded counters suitable for diagnostics summaries."""
        with self._lock:
            rows = list(self._entries)
            evicted = self._evicted_count
            recorded = self._recorded_total
            sampled_out = self._sampled_out_count
        by_outcome: dict[str, int] = {}
        by_path: dict[str, int] = {}
        missing_relay_timing = 0
        for row in rows:
            outc = str(row.get("outcome") or "unknown")
            by_outcome[outc] = by_outcome.get(outc, 0) + 1
            tp = str(row.get("transport_path") or "direct")
            by_path[tp] = by_path.get(tp, 0) + 1
            if tp == "relay" and not row.get("relay_timing_available"):
                missing_relay_timing += 1
        return {
            "buffered_entries": len(rows),
            "max_entries": self.max_entries,
            "recorded_total": recorded,
            "evicted_count": evicted,
            "sampled_out_count": sampled_out,
            "sample_rate": self.sample_rate,
            "by_outcome": by_outcome,
            "by_path": by_path,
            "missing_relay_timing_count": missing_relay_timing,
        }

    def export_bounded(
        self,
        *,
        transfer_id: str | None = None,
        trace_id: str | None = None,
        operation_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        """Build a bounded, validated, secret-free trace export payload."""
        traces = self.query(
            transfer_id=transfer_id,
            trace_id=trace_id,
            operation_id=operation_id,
            limit=limit,
        )
        payload: dict[str, Any] = {
            "schema_version": "1.0",
            "clock_note": "All durations use local monotonic clocks; cross-machine timestamps are never subtracted.",
            "summary": self.summary(),
            "returned_count": len(traces),
            "traces": traces,
        }
        assert_trace_export_clean(payload)
        return payload
