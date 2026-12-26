"""Rate-limit-aware remote file & chunk availability monitor (Phase 66).

Tracks per-file and per-chunk metadata existence using existing manifests
without downloading full file bytes or falsely claiming SHA-256 verification.

Status taxonomy:
  - File ``availability_state`` (DB column, backward compatible):
      ``"available"`` | ``"partially_available"`` | ``"unavailable"`` | ``"unknown"``
  - File ``monitor_status`` (user-facing status):
      ``"available"`` | ``"partially_available"`` | ``"unavailable"``
      | ``"not_checked"`` | ``"indeterminate"``
  - Chunk ``status``:
      ``"available"`` | ``"unavailable"`` | ``"temporary_error"``
      | ``"unsupported"`` | ``"missing_reference"`` | ``"not_checked"``

All outputs are strictly secret-free (redacted via ``tams.security``).
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

from tams.contracts import ProviderErrorCode, ProviderResult, RateLimitScope
from tams.manifest import TransferManifest
from tams.security import redact_secrets

ALLOWED_FILE_AVAILABILITY_STATES: tuple[str, ...] = (
    "available",
    "partially_available",
    "unavailable",
    "unknown",
)
ALLOWED_MONITOR_STATUSES: tuple[str, ...] = (
    "available",
    "partially_available",
    "unavailable",
    "not_checked",
    "indeterminate",
)
ALLOWED_CHUNK_AVAILABILITY_STATUSES: tuple[str, ...] = (
    "available",
    "unavailable",
    "temporary_error",
    "unsupported",
    "missing_reference",
    "not_checked",
)
ALLOWED_SCHEDULE_INTERVAL_MINUTES: tuple[int, ...] = (15, 60, 360, 1440)
DEFAULT_STALE_AFTER_MINUTES = 1440
DEFAULT_MAX_FILES_PER_RUN = 5
DEFAULT_MAX_CHUNKS_PER_RUN = 40
DEFAULT_MANUAL_MAX_CHUNKS = 256
DEFAULT_RATE_LIMIT_COOLDOWN_S = 15.0

METADATA_CHECK_NOTE = (
    "Metadata check only — confirms remote object existence where supported; "
    "does not download bytes or verify SHA-256 integrity."
)


def utc_now_iso(now: datetime | None = None) -> str:
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso_utc(ts: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp string safely, returning ``None`` on bad input."""
    if not ts or not isinstance(ts, str):
        return None
    raw = ts.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_check_stale(
    checked_at: str | None,
    *,
    stale_after_minutes: int = DEFAULT_STALE_AFTER_MINUTES,
    now: datetime | None = None,
) -> bool:
    """Return ``True`` when a previous availability check has aged past the threshold.

    Unchecked files (``checked_at is None``) return ``False`` because they are
    represented as ``"not_checked"`` rather than stale.
    """
    parsed = parse_iso_utc(checked_at)
    if parsed is None:
        return False
    ref = now if now is not None else datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    else:
        ref = ref.astimezone(timezone.utc)
    threshold_s = max(1, int(stale_after_minutes)) * 60.0
    return (ref - parsed).total_seconds() >= threshold_s


def format_monitor_status(
    availability_state: str,
    checked_at: str | None,
    *,
    summary: dict[str, Any] | None = None,
    is_stale: bool = False,
) -> dict[str, Any]:
    """Return consistent user-facing monitor status fields for a library entry."""
    av = str(availability_state or "unknown").strip().lower()
    summ = summary if isinstance(summary, dict) else {}

    if not checked_at and av == "unknown":
        monitor_status = "not_checked"
        label = "Not Yet Checked"
        tone = ""
    elif av == "available":
        monitor_status = "available"
        label = "Available"
        tone = "warn" if is_stale else "ok"
    elif av == "partially_available":
        monitor_status = "partially_available"
        label = "Partially Available"
        tone = "warn"
    elif av == "unavailable":
        monitor_status = "unavailable"
        label = "Unavailable"
        tone = "err"
    else:
        monitor_status = "indeterminate"
        unsupported_n = int(summ.get("unsupported") or 0)
        temp_err_n = int(summ.get("temporary_error") or 0)
        if unsupported_n > 0 and temp_err_n == 0:
            label = "Metadata Check Unsupported"
        else:
            label = "Temporarily Unverifiable"
        tone = "warn"

    return {
        "monitor_status": monitor_status,
        "monitor_label": label,
        "monitor_tone": tone,
        "is_stale": bool(is_stale),
        "check_type": "metadata_only" if checked_at else None,
        "integrity_verified_by_check": False,
        "integrity_note": METADATA_CHECK_NOTE,
    }


def explain_probe_error(result: ProviderResult) -> tuple[str, str, str]:
    """Map a failed lookup ``ProviderResult`` to ``(chunk_status, error_code, friendly_message)``."""
    err = result.error
    code = err.code if err is not None else ProviderErrorCode.UNKNOWN
    code_str = code.value if hasattr(code, "value") else str(code)

    retry_after: float | None = None
    if result.rate_limit is not None and result.rate_limit.retry_after is not None:
        retry_after = max(0.0, float(result.rate_limit.retry_after))
    elif err is not None and err.retry_after is not None:
        retry_after = max(0.0, float(err.retry_after))

    if code == ProviderErrorCode.NOT_FOUND or result.status_code == 404:
        return (
            "unavailable",
            "not_found",
            "Remote chunk not found on provider (deleted or expired).",
        )
    if code == ProviderErrorCode.RATE_LIMITED or result.status_code == 429:
        wait_s = retry_after if retry_after is not None else DEFAULT_RATE_LIMIT_COOLDOWN_S
        return (
            "temporary_error",
            "rate_limited",
            f"Provider rate limit reached; respecting waiting period ({wait_s:.1f}s).",
        )
    if code in (
        ProviderErrorCode.TIMEOUT,
        ProviderErrorCode.NETWORK_ERROR,
        ProviderErrorCode.SERVER_ERROR,
    ):
        return (
            "temporary_error",
            code_str,
            "Temporary provider or network failure — try checking again later.",
        )
    if code == ProviderErrorCode.AUTH_ERROR:
        return (
            "temporary_error",
            "auth_error",
            "Provider credentials missing or unauthorized for lookup.",
        )
    if code == ProviderErrorCode.UNSUPPORTED:
        return (
            "unsupported",
            "unsupported",
            "Provider does not support metadata lookup without downloading.",
        )
    detail = redact_secrets(err.message) if (err is not None and err.message) else ""
    msg = (
        f"Temporary provider check error ({detail})."
        if detail
        else "Temporary provider check error — try again later."
    )
    return ("temporary_error", code_str, msg)


def aggregate_chunk_results(
    chunk_results: list[dict[str, Any]],
    *,
    total_chunks: int,
) -> tuple[str, str, dict[str, Any], str]:
    """Aggregate per-chunk probe rows into file-level status, summary, and message."""
    counts = {
        "total": int(total_chunks),
        "available": 0,
        "unavailable": 0,
        "temporary_error": 0,
        "unsupported": 0,
        "missing_reference": 0,
        "not_checked": 0,
    }
    for row in chunk_results:
        st = str(row.get("status") or "not_checked")
        if st not in counts:
            st = "not_checked"
        counts[st] += 1

    if total_chunks <= 0:
        return (
            "unavailable",
            "unavailable",
            counts,
            "Manifest contains no chunks.",
        )

    av = counts["available"]
    unavail = counts["unavailable"]
    missing = counts["missing_reference"]
    temp_err = counts["temporary_error"]
    unsup = counts["unsupported"]
    deferred = counts["not_checked"]
    absent = unavail + missing

    if av == total_chunks:
        return (
            "available",
            "available",
            counts,
            f"All {total_chunks}/{total_chunks} chunks responded to metadata check (not SHA-256 verified).",
        )
    if av > 0 and absent > 0:
        return (
            "partially_available",
            "partially_available",
            counts,
            f"{av}/{total_chunks} chunks available; {absent} unavailable or missing references.",
        )
    if av > 0 and (temp_err > 0 or unsup > 0 or deferred > 0):
        return (
            "partially_available",
            "partially_available",
            counts,
            f"{av}/{total_chunks} chunks confirmed available; remaining chunks had temporary, unsupported, or deferred checks.",
        )
    if av == 0 and absent > 0 and temp_err == 0:
        return (
            "unavailable",
            "unavailable",
            counts,
            f"0/{total_chunks} chunks available ({absent} missing or unavailable).",
        )
    if av == 0 and absent > 0 and temp_err > 0:
        return (
            "unavailable",
            "unavailable",
            counts,
            f"No chunks confirmed available ({absent} unavailable, {temp_err} temporary errors).",
        )
    parts: list[str] = []
    if temp_err:
        parts.append(f"{temp_err} temporary error(s)")
    if unsup:
        parts.append(f"{unsup} unsupported provider lookup(s)")
    if deferred:
        parts.append(f"{deferred} deferred chunk(s)")
    reason_str = ", ".join(parts) if parts else "no chunks probed"
    return (
        "unknown",
        "indeterminate",
        counts,
        f"Metadata availability could not be determined ({reason_str}).",
    )


class ProviderRateGuard:
    """Thread-safe per-destination and provider-global cooldown guard for probes."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._dest_until: dict[str, float] = {}
        self._global_until: dict[str, float] = {}
        self._dest_next_ok: dict[str, float] = {}

    def remaining_wait(self, provider: str, alias: str) -> float:
        prov = str(provider or "").strip().lower()
        dest_key = f"{prov}:{alias}"
        now = self._clock()
        with self._lock:
            until = max(
                self._dest_until.get(dest_key, 0.0),
                self._global_until.get(prov, 0.0),
                self._dest_next_ok.get(dest_key, 0.0),
            )
            return max(0.0, until - now)

    def record_rate_limit(
        self,
        provider: str,
        alias: str,
        retry_after: float | None,
        scope: RateLimitScope = RateLimitScope.PER_DESTINATION,
    ) -> float:
        prov = str(provider or "").strip().lower()
        dest_key = f"{prov}:{alias}"
        delay = (
            max(0.1, float(retry_after))
            if retry_after is not None and float(retry_after) > 0
            else DEFAULT_RATE_LIMIT_COOLDOWN_S
        )
        until = self._clock() + delay
        with self._lock:
            if scope == RateLimitScope.GLOBAL:
                self._global_until[prov] = max(self._global_until.get(prov, 0.0), until)
            else:
                self._dest_until[dest_key] = max(self._dest_until.get(dest_key, 0.0), until)
        return delay

    def record_probe(self, provider: str, alias: str, min_spacing_s: float = 0.0) -> None:
        if min_spacing_s <= 0:
            return
        prov = str(provider or "").strip().lower()
        dest_key = f"{prov}:{alias}"
        until = self._clock() + float(min_spacing_s)
        with self._lock:
            self._dest_next_ok[dest_key] = max(self._dest_next_ok.get(dest_key, 0.0), until)

    def snapshot(self) -> list[dict[str, Any]]:
        """Return secret-free list of currently active provider/destination cooldowns."""
        now = self._clock()
        active: list[dict[str, Any]] = []
        with self._lock:
            for prov, until in sorted(self._global_until.items()):
                rem = until - now
                if rem > 0.01:
                    active.append(
                        {
                            "scope": "global",
                            "provider": prov,
                            "destination": f"{prov}:*",
                            "remaining_seconds": round(rem, 1),
                        }
                    )
            for dest_key, until in sorted(self._dest_until.items()):
                rem = until - now
                if rem > 0.01:
                    prov = dest_key.split(":", 1)[0]
                    active.append(
                        {
                            "scope": "per_destination",
                            "provider": prov,
                            "destination": dest_key,
                            "remaining_seconds": round(rem, 1),
                        }
                    )
        return active


async def probe_manifest_availability(
    manifest: TransferManifest,
    route_map: dict[str, Any],
    *,
    rate_guard: ProviderRateGuard | None = None,
    max_chunks: int = DEFAULT_MANUAL_MAX_CHUNKS,
    min_spacing_s: float = 0.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Probe recorded remote chunk references using metadata lookup only.

    Never downloads payload bytes, never modifies the manifest, and never
    claims SHA-256 verification. Respects ``rate_guard`` cooldowns and stops
    probing once ``max_chunks`` requests have been executed.
    """
    guard = rate_guard or ProviderRateGuard()
    checked_at = utc_now_iso(now)
    budget = max(0, int(max_chunks))
    probes_executed = 0
    unsupported_provs: set[str] = set()
    chunk_results: list[dict[str, Any]] = []

    for chunk in manifest.chunks:
        cid = int(chunk.chunk_id)
        if not chunk.remote_refs:
            chunk_results.append(
                {
                    "chunk_id": cid,
                    "status": "missing_reference",
                    "provider": "",
                    "destination_alias": "",
                    "message": "Chunk has no recorded remote reference in manifest.",
                    "error_code": "missing_reference",
                    "checked_at": checked_at,
                }
            )
            continue

        if probes_executed >= budget:
            last_ref = chunk.remote_refs[-1]
            chunk_results.append(
                {
                    "chunk_id": cid,
                    "status": "not_checked",
                    "provider": str(last_ref.provider or "").lower(),
                    "destination_alias": str(last_ref.destination_alias or ""),
                    "message": "Deferred to stay within bounded provider request budget.",
                    "error_code": "budget_deferred",
                    "checked_at": checked_at,
                }
            )
            continue

        chunk_row: dict[str, Any] | None = None
        for ref in reversed(chunk.remote_refs):
            prov = str(ref.provider or "").strip().lower()
            alias = str(ref.destination_alias or "").strip()
            rk = f"{prov}:{alias}"
            route = route_map.get(rk)
            if route is None:
                cand = {
                    "chunk_id": cid,
                    "status": "temporary_error",
                    "provider": prov,
                    "destination_alias": alias,
                    "message": "Provider route is not currently configured.",
                    "error_code": "route_unavailable",
                    "checked_at": checked_at,
                }
                if chunk_row is None or chunk_row["status"] == "unsupported":
                    chunk_row = cand
                continue

            if not getattr(route.adapter.capabilities, "supports_lookup", False):
                unsupported_provs.add(prov)
                cand = {
                    "chunk_id": cid,
                    "status": "unsupported",
                    "provider": prov,
                    "destination_alias": alias,
                    "message": "Provider does not support metadata lookup without downloading.",
                    "error_code": "unsupported",
                    "checked_at": checked_at,
                }
                if chunk_row is None:
                    chunk_row = cand
                continue

            wait_s = guard.remaining_wait(prov, alias)
            if wait_s > 0.0:
                cand = {
                    "chunk_id": cid,
                    "status": "temporary_error",
                    "provider": prov,
                    "destination_alias": alias,
                    "message": f"Skipped during active provider cooldown ({wait_s:.1f}s remaining).",
                    "error_code": "rate_limit_cooldown",
                    "checked_at": checked_at,
                }
                if chunk_row is None or chunk_row["status"] in ("unsupported", "unavailable"):
                    chunk_row = cand
                continue

            if probes_executed >= budget:
                cand = {
                    "chunk_id": cid,
                    "status": "not_checked",
                    "provider": prov,
                    "destination_alias": alias,
                    "message": "Deferred to stay within bounded provider request budget.",
                    "error_code": "budget_deferred",
                    "checked_at": checked_at,
                }
                if chunk_row is None:
                    chunk_row = cand
                break

            probes_executed += 1
            try:
                res = await route.adapter.lookup(route.destination, ref.remote_id)
                guard.record_probe(prov, alias, min_spacing_s=min_spacing_s)
            except Exception as exc:
                safe_err = redact_secrets(f"{type(exc).__name__}: {exc}")
                cand = {
                    "chunk_id": cid,
                    "status": "temporary_error",
                    "provider": prov,
                    "destination_alias": alias,
                    "message": f"Temporary provider or network failure ({safe_err}).",
                    "error_code": "exception",
                    "checked_at": checked_at,
                }
                if chunk_row is None or chunk_row["status"] in ("unsupported", "unavailable"):
                    chunk_row = cand
                continue

            if res.ok:
                chunk_row = {
                    "chunk_id": cid,
                    "status": "available",
                    "provider": prov,
                    "destination_alias": alias,
                    "message": "Metadata object exists on provider (not SHA-256 verified).",
                    "error_code": "",
                    "checked_at": checked_at,
                }
                break

            if (res.rate_limit is not None and res.rate_limit.retry_after is not None) or (
                res.error is not None and res.error.code == ProviderErrorCode.RATE_LIMITED
            ) or res.status_code == 429:
                rl = res.rate_limit
                retry_after = (
                    rl.retry_after
                    if (rl is not None and rl.retry_after is not None)
                    else (res.error.retry_after if res.error is not None else None)
                )
                scope = rl.scope if (rl is not None and rl.scope is not None) else RateLimitScope.PER_DESTINATION
                guard.record_rate_limit(prov, alias, retry_after, scope)

            st, err_code, friendly_msg = explain_probe_error(res)
            if st == "unsupported":
                unsupported_provs.add(prov)
            cand = {
                "chunk_id": cid,
                "status": st,
                "provider": prov,
                "destination_alias": alias,
                "message": friendly_msg,
                "error_code": err_code,
                "checked_at": checked_at,
            }
            if chunk_row is None or (
                chunk_row["status"] == "unsupported" and st != "unsupported"
            ) or (chunk_row["status"] == "unavailable" and st == "temporary_error"):
                chunk_row = cand

        if chunk_row is None:
            chunk_row = {
                "chunk_id": cid,
                "status": "not_checked",
                "provider": "",
                "destination_alias": "",
                "message": "Chunk could not be checked.",
                "error_code": "not_checked",
                "checked_at": checked_at,
            }
        chunk_results.append(chunk_row)

    avail_state, monitor_status, summary, message = aggregate_chunk_results(
        chunk_results, total_chunks=len(manifest.chunks)
    )
    fmt = format_monitor_status(
        avail_state, checked_at, summary=summary, is_stale=False
    )
    return {
        "availability_state": avail_state,
        "monitor_status": monitor_status,
        "monitor_label": fmt["monitor_label"],
        "monitor_tone": fmt["monitor_tone"],
        "checked_at": checked_at,
        "is_stale": False,
        "check_type": "metadata_only",
        "integrity_verified_by_check": False,
        "integrity_note": METADATA_CHECK_NOTE,
        "summary": summary,
        "chunks": chunk_results,
        "unsupported_providers": sorted(unsupported_provs),
        "message": redact_secrets(message),
        "probes_executed": probes_executed,
    }


class AvailabilityMonitorScheduler:
    """Optional background daemon thread running bounded scheduled checks."""

    def __init__(
        self,
        *,
        get_config: Callable[[], dict[str, Any]],
        run_cycle: Callable[[], dict[str, Any]],
        poll_interval_s: float = 30.0,
    ) -> None:
        self._get_config = get_config
        self._run_cycle = run_cycle
        self._poll_interval_s = max(0.05, float(poll_interval_s))
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running = False
        self._last_run_at: str | None = None
        self._last_cycle_mono: float = 0.0
        self._last_result: dict[str, Any] | None = None

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop,
                name="tams-availability-monitor",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        self._stop_event.set()
        with self._lock:
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=timeout_s)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                cfg = self._get_config()
                enabled = bool(cfg.get("availability_check_enabled", False))
                interval_s = max(60.0, float(cfg.get("availability_check_interval_minutes", 60)) * 60.0)
                now_mono = time.monotonic()
                if enabled and (self._last_cycle_mono == 0.0 or (now_mono - self._last_cycle_mono) >= interval_s):
                    self.run_once()
            except Exception:
                pass
            self._stop_event.wait(self._poll_interval_s)

    def run_once(self) -> dict[str, Any]:
        with self._lock:
            if self._running:
                return {"ok": True, "skipped": True, "reason": "Availability check already in progress."}
            self._running = True
        try:
            res = self._run_cycle()
            with self._lock:
                self._last_cycle_mono = time.monotonic()
                self._last_run_at = utc_now_iso()
                self._last_result = res
            return res
        finally:
            with self._lock:
                self._running = False

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "scheduler_active": bool(self._thread is not None and self._thread.is_alive()),
                "check_in_progress": bool(self._running),
                "last_scheduled_run_at": self._last_run_at,
            }
