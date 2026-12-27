"""Multi-provider, multi-destination TAMS and Round-Robin scheduler (Phase 5).

Schedules chunk uploads across heterogeneous providers and destinations using:
  - declared route capabilities (``max_chunk_bytes``)
  - per-destination token state and cooldowns
  - provider-level global cooldowns when ``RateLimitScope.GLOBAL`` is reported
  - route health (disabling ``AUTH_ERROR`` routes so healthy paths take over)
  - optional replication factor for outage-resilient retrieval failover

Treats HTTP 429 cooldowns and rerouting to another authorized destination as
normal transport behavior, not an exception path.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import os
import tempfile
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from tams.completion_scheduler import CompletionTimeConfig, CompletionTimePool, classify_failure
from tams.contracts import (
    DestinationRef,
    ProviderError,
    ProviderErrorCode,
    ProviderOperation,
    ProviderResult,
    RateLimitScope,
    RemoteObjectRef,
    StorageProviderAdapter,
)
from tams.idempotency import compute_upload_operation_id
from tams.local_store import (
    IntegrityError,
    chunk_filename,
    load_manifest,
    save_manifest_atomic,
)
from tams.manifest import ChunkRecord, ChunkState, TransferManifest, TransferState, utc_now_iso
from tams.security import MAX_GLOBAL_WORKERS, MAX_PER_PROVIDER_WORKERS, clamp_workers, redact_secrets
from tams.tracing import (
    AttemptTraceRecord,
    TraceStore,
    new_attempt_id,
    new_trace_id,
)


def _transport_path_for(adapter: Any) -> str:
    cls_name = type(adapter).__name__.lower()
    if getattr(adapter, "relay_url", None) or "relay" in cls_name:
        return "relay"
    return "direct"


def _trace_outcome(result: ProviderResult[Any]) -> str:
    if result.ok:
        return "replayed" if result.replayed else "ok"
    if result.is_rate_limited:
        return "rate_limited"
    if result.error is not None:
        code = result.error.code
        if code == ProviderErrorCode.CONFLICT:
            return "conflict"
        if code == ProviderErrorCode.UNCERTAIN_WRITE or result.uncertain:
            return "uncertain"
        if code == ProviderErrorCode.TIMEOUT:
            return "timeout"
        if code == ProviderErrorCode.NETWORK_ERROR:
            return "network_error"
        if code == ProviderErrorCode.SERVER_ERROR:
            return "server_error"
    return "uncertain" if result.uncertain else "error"


def _invoke_with_supported_kwargs(fn: Callable[..., Any], *args: Any, optional_kwargs: dict[str, Any], required_kwargs: dict[str, Any] | None = None) -> Any:
    kw = dict(required_kwargs or {})
    try:
        params = inspect.signature(fn).parameters
        for k, v in optional_kwargs.items():
            if v is not None and k in params:
                kw[k] = v
    except (TypeError, ValueError):
        pass
    return fn(*args, **kw)


def _supports_idempotent_retry(adapter: Any) -> bool:
    return bool(getattr(adapter, "supports_idempotent_retry", False))


def _is_uncertain_upload_result(result: ProviderResult[Any]) -> bool:
    if result.ok:
        return False
    if result.uncertain:
        return True
    if result.error is not None and result.error.code == ProviderErrorCode.UNCERTAIN_WRITE:
        return True
    return False


def _classify_retrieval_failure(result: ProviderResult[bytes]) -> str:
    err = result.error
    if err is None:
        return "missing_object" if result.status_code == 404 else "provider_error"
    if err.code == ProviderErrorCode.NOT_FOUND or result.status_code == 404:
        return "missing_object"
    if err.code == ProviderErrorCode.CHECKSUM_MISMATCH:
        return "checksum_mismatch"
    if err.code in (
        ProviderErrorCode.TIMEOUT,
        ProviderErrorCode.NETWORK_ERROR,
        ProviderErrorCode.SERVER_ERROR,
        ProviderErrorCode.RATE_LIMITED,
    ):
        return "transport_failure"
    if err.code == ProviderErrorCode.AUTH_ERROR:
        return "auth_error"
    return "provider_error"

SchedulerPolicy = Literal[
    "tams",
    "tams_original",
    "tams_completion",
    "tams_ema",
    "tams_reliability",
    "tams_adaptive",
    "rr",
]
_VALID_POLICIES: frozenset[str] = frozenset(
    {
        "tams",
        "tams_original",
        "tams_completion",
        "tams_ema",
        "tams_reliability",
        "tams_adaptive",
        "rr",
    }
)
_COMPLETION_POLICIES: frozenset[str] = frozenset(
    {"tams", "tams_completion", "tams_ema", "tams_reliability", "tams_adaptive"}
)
_UPLOADED_STATES: frozenset[ChunkState] = frozenset(
    {ChunkState.UPLOADED, ChunkState.DOWNLOADED, ChunkState.VERIFIED}
)


@dataclass(frozen=True, slots=True)
class RouteDescriptor:
    """Pairs a secret-free ``DestinationRef`` with its provider adapter."""

    destination: DestinationRef
    adapter: StorageProviderAdapter

    @property
    def route_key(self) -> str:
        return f"{self.destination.provider}:{self.destination.alias}"


@dataclass(slots=True)
class RouteHealth:
    """Mutable per-route rate-limit, health, and usage state."""

    route: RouteDescriptor
    index: int
    limit: int | None = None
    remaining_tokens: int | None = None
    reset_at_mono: float | None = None
    dormant_until_mono: float = 0.0
    in_flight: int = 0
    successes: int = 0
    rate_limits: int = 0
    errors: int = 0
    disabled: bool = False

    def supports_size(self, size_bytes: int) -> bool:
        caps = getattr(self.route.adapter, "capabilities", None)
        cap = getattr(caps, "max_chunk_bytes", None) if caps is not None else None
        return cap is None or size_bytes <= cap


@dataclass(slots=True)
class _QueuedWork:
    chunk_id: int
    size_bytes: int
    replica_index: int = 0
    attempt: int = 0
    last_429_mono: float | None = None
    last_route_key: str | None = None
    exclude_routes: set[str] = field(default_factory=set)
    trace_id: str = field(default_factory=new_trace_id)
    enqueued_mono: float = field(default_factory=time.perf_counter)
    retry_reason: str | None = None
    cooldown_reason: str | None = None
    pinned_route_key: str | None = None
    pinned_op_id: str | None = None
    ready_at_mono: float = 0.0


class _WorkDeque:
    """Asyncio-safe work queue supporting front-of-queue requeuing on 429."""

    def __init__(self, items: list[_QueuedWork]) -> None:
        self._items: deque[_QueuedWork] = deque(items)
        self._in_flight: int = 0
        self._cond = asyncio.Condition()

    async def get(self) -> _QueuedWork | None:
        async with self._cond:
            while not self._items and self._in_flight > 0:
                await self._cond.wait()
            if not self._items and self._in_flight == 0:
                return None
            item = self._items.popleft()
            self._in_flight += 1
            return item

    async def requeue_front(self, item: _QueuedWork) -> None:
        async with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._items.appendleft(item)
            self._cond.notify_all()

    async def mark_done(self) -> None:
        async with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._cond.notify_all()


class MultipathPool:
    """Coordinates route selection, per-destination cooldowns, and global limits."""

    def __init__(
        self,
        routes: list[RouteDescriptor],
        *,
        default_retry_delay: float = 0.5,
        transient_backoff_s: float = 0.15,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not routes:
            raise ValueError("MultipathPool requires at least one route.")
        self._states = [RouteHealth(route=r, index=i) for i, r in enumerate(routes)]
        self._by_key = {s.route.route_key: s for s in self._states}
        self._provider_dormant_until: dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._default_retry_delay = default_retry_delay
        self._transient_backoff_s = transient_backoff_s
        self._clock = clock

    def eligible_count(self, size_bytes: int, exclude: set[str]) -> int:
        return sum(
            1
            for s in self._states
            if not s.disabled
            and s.supports_size(size_bytes)
            and s.route.route_key not in exclude
        )

    async def acquire_route(
        self,
        size_bytes: int,
        *,
        exclude_routes: set[str] | None = None,
        exclude_providers: set[str] | None = None,
    ) -> tuple[RouteHealth | None, float, bool]:
        """Return ``(chosen_route, sleep_seconds, has_any_capable_route)``."""
        excluded = exclude_routes or set()
        excl_provs = {p.lower() for p in (exclude_providers or set())}
        async with self._lock:
            now = self._clock()
            capable = [
                s
                for s in self._states
                if not s.disabled
                and s.supports_size(size_bytes)
                and s.route.route_key not in excluded
                and s.route.destination.provider.lower() not in excl_provs
            ]
            if not capable:
                return None, 0.0, False

            eligible_known: list[RouteHealth] = []
            eligible_unknown: list[RouteHealth] = []
            next_wake: float | None = None

            for state in capable:
                provider = state.route.destination.provider
                prov_wake = self._provider_dormant_until.get(provider, 0.0)
                effective_dormant = max(state.dormant_until_mono, prov_wake)

                if (
                    state.reset_at_mono is not None
                    and now >= state.reset_at_mono
                    and effective_dormant <= now
                ):
                    state.remaining_tokens = state.limit
                    state.reset_at_mono = None

                if now < effective_dormant:
                    if next_wake is None or effective_dormant < next_wake:
                        next_wake = effective_dormant
                    continue

                if state.remaining_tokens is not None:
                    if state.remaining_tokens > 0:
                        eligible_known.append(state)
                    else:
                        wake = state.reset_at_mono or (now + self._default_retry_delay)
                        if next_wake is None or wake < next_wake:
                            next_wake = wake
                else:
                    eligible_unknown.append(state)

            chosen: RouteHealth | None = None
            # Probe uninitialized routes once so multi-provider striping kicks in immediately
            # instead of starving unknown routes behind the first route that reports headers.
            unprobed = [s for s in eligible_unknown if s.successes == 0 and s.in_flight == 0]
            if unprobed:
                chosen = min(unprobed, key=lambda s: (s.errors, s.index))
            elif eligible_known:
                chosen = max(
                    eligible_known,
                    key=lambda s: (
                        s.remaining_tokens or 0,
                        -s.in_flight,
                        -s.errors,
                        -s.successes,
                        -s.index,
                    ),
                )
            elif eligible_unknown:
                chosen = min(
                    eligible_unknown,
                    key=lambda s: (s.in_flight, s.successes, s.errors, s.index),
                )

            if chosen is not None:
                chosen.in_flight += 1
                if chosen.remaining_tokens is not None:
                    chosen.remaining_tokens = max(0, chosen.remaining_tokens - 1)
                return chosen, 0.0, True

            sleep_s = max(0.01, next_wake - now) if next_wake is not None else 0.05
            return None, sleep_s, True

    async def acquire_static_rr(
        self,
        chunk_id: int,
        size_bytes: int,
        *,
        exclude_providers: set[str] | None = None,
        exclude_routes: set[str] | None = None,
    ) -> RouteHealth:
        """Select a deterministic static RR route among capable non-disabled routes."""
        excl_r = exclude_routes or set()
        excl_p = {p.lower() for p in (exclude_providers or set())}
        async with self._lock:
            capable = [
                s for s in self._states
                if not s.disabled
                and s.supports_size(size_bytes)
                and s.route.route_key not in excl_r
                and s.route.destination.provider.lower() not in excl_p
            ]
            if not capable:
                raise RuntimeError(f"No capable route available for {size_bytes}-byte chunk.")
            chosen = capable[chunk_id % len(capable)]
            chosen.in_flight += 1
            return chosen

    async def record_outcome(
        self,
        state: RouteHealth,
        result: ProviderResult[object],
    ) -> None:
        """Update per-route or provider-global rate-limit and health state."""
        async with self._lock:
            now = self._clock()
            state.in_flight = max(0, state.in_flight - 1)

            rl = result.rate_limit
            if rl is not None:
                if rl.limit is not None:
                    state.limit = rl.limit
                if rl.reset_after is not None and rl.reset_after >= 0:
                    state.reset_at_mono = now + rl.reset_after

            if result.ok:
                state.successes += 1
                if rl is not None and rl.remaining is not None:
                    state.remaining_tokens = max(0, rl.remaining)
                    if state.remaining_tokens == 0 and state.reset_at_mono is not None:
                        state.dormant_until_mono = max(state.dormant_until_mono, state.reset_at_mono)
                else:
                    state.remaining_tokens = None
                return

            if result.is_rate_limited:
                state.rate_limits += 1
                delay = result.retry_after
                if delay is None or delay <= 0:
                    delay = self._default_retry_delay
                wake_at = now + delay
                if result.rate_limit_scope == RateLimitScope.GLOBAL:
                    provider = state.route.destination.provider
                    self._provider_dormant_until[provider] = max(
                        self._provider_dormant_until.get(provider, 0.0),
                        wake_at,
                    )
                else:
                    state.dormant_until_mono = max(state.dormant_until_mono, wake_at)
                    state.remaining_tokens = 0
                return

            state.errors += 1
            code = result.error.code if result.error is not None else ProviderErrorCode.UNKNOWN
            if code in (ProviderErrorCode.AUTH_ERROR, ProviderErrorCode.PAYLOAD_TOO_LARGE, ProviderErrorCode.UNSUPPORTED):
                state.disabled = True
                return

            state.remaining_tokens = None
            state.dormant_until_mono = max(state.dormant_until_mono, now + self._transient_backoff_s)

    def get_route_by_ref(self, ref: RemoteObjectRef) -> RouteDescriptor | None:
        key = f"{ref.provider}:{ref.destination_alias}"
        state = self._by_key.get(key)
        return state.route if state is not None else None


@dataclass(frozen=True, slots=True)
class MultipathRunSummary:
    """Explicitly separates uploaded, downloaded, and hash-verified bytes."""

    policy: str
    phase: Literal["upload", "download"]
    total_chunks: int
    completed_chunks: int
    total_attempts: int
    rate_limited_attempts: int
    failed_attempts: int
    rerouted_chunks: int
    bytes_uploaded: int
    bytes_downloaded: int
    bytes_verified: int
    elapsed_seconds: float
    goodput_mbps: float
    penalty_rate_pct: float
    per_destination_chunks: dict[str, int]
    per_provider_chunks: dict[str, int]
    retry_count: int = 0
    wait_time_seconds: float = 0.0
    route_changes: int = 0
    recovery_events: int = 0
    recovery_time_seconds: float = 0.0
    temporary_failures: int = 0
    permanent_failures: int = 0
    scheduling_overhead_seconds: float = 0.0
    per_destination_bytes: dict[str, int] = field(default_factory=dict)
    uncertain_writes: int = 0
    replayed_chunks: int = 0


def _is_retryable_failure(result: ProviderResult[object]) -> bool:
    if result.ok:
        return False
    if result.is_rate_limited:
        return True
    if result.error is None:
        return False
    return result.error.code in (
        ProviderErrorCode.TIMEOUT,
        ProviderErrorCode.NETWORK_ERROR,
        ProviderErrorCode.SERVER_ERROR,
        ProviderErrorCode.BAD_RESPONSE,
        ProviderErrorCode.AUTH_ERROR,
        ProviderErrorCode.UNCERTAIN_WRITE,
    )


async def schedule_upload_multipath(
    routes: list[RouteDescriptor],
    manifest_path: str | Path,
    chunks_dir: str | Path,
    *,
    policy: SchedulerPolicy = "tams",
    num_workers: int = 6,
    max_attempts_per_chunk: int = 20,
    default_retry_delay: float = 0.5,
    replication_factor: int = 1,
    replication_policy: Literal["default", "provider_diverse"] = "default",
    max_chunks: int | None = None,
    completion_config: CompletionTimeConfig | None = None,
    trace_store: TraceStore | None = None,
) -> tuple[TransferManifest, MultipathRunSummary]:
    """Schedule chunk uploads across multiple providers and destinations."""
    if num_workers <= 0:
        raise ValueError("num_workers must be positive.")
    if policy not in _VALID_POLICIES:
        raise ValueError(
            f"Unsupported scheduler policy {policy!r}; expected one of {sorted(_VALID_POLICIES)}."
        )
    if replication_policy not in ("default", "provider_diverse"):
        raise ValueError(f"Unsupported replication_policy {replication_policy!r}.")
    num_workers = clamp_workers(num_workers, hard_max=MAX_GLOBAL_WORKERS)
    if replication_factor < 1:
        raise ValueError("replication_factor must be >= 1.")
    strict_diverse = replication_policy == "provider_diverse"
    effective_rf = max(2, replication_factor) if strict_diverse else replication_factor

    mf_path = Path(manifest_path)
    src_dir = Path(chunks_dir)
    manifest = load_manifest(mf_path)

    # Pre-flight strict provider-diversity check BEFORE uploading any chunk
    if strict_diverse:
        for rec_chk in manifest.chunks:
            existing_provs = {r.provider.lower() for r in rec_chk.remote_refs}
            capable_provs = {
                r.destination.provider.lower()
                for r in routes
                if (r.adapter.capabilities.max_chunk_bytes is None or rec_chk.size_bytes <= r.adapter.capabilities.max_chunk_bytes)
            }
            if len(existing_provs | capable_provs) < effective_rf:
                raise ValueError(
                    f"Provider-diverse replication (R={effective_rf}) cannot be satisfied for chunk {rec_chk.chunk_id} "
                    f"({rec_chk.size_bytes} B): only {len(existing_provs | capable_provs)} distinct eligible provider(s) "
                    f"({sorted(existing_provs | capable_provs) or 'none'}). Multiple aliases on one provider do not count."
                )

    chunk_by_id: dict[int, ChunkRecord] = {c.chunk_id: c for c in manifest.chunks}
    pool = MultipathPool(routes, default_retry_delay=default_retry_delay)
    use_completion = policy in _COMPLETION_POLICIES
    ct_cfg = (
        completion_config
        if completion_config is not None
        else CompletionTimeConfig.for_policy(policy, default_retry_delay=default_retry_delay)
    )
    completion_pool = CompletionTimePool(routes, config=ct_cfg) if use_completion else None

    work_items: list[_QueuedWork] = []
    for rec in sorted(manifest.chunks, key=lambda c: c.chunk_id):
        existing_routes = {f"{r.provider}:{r.destination_alias}" for r in rec.remote_refs}
        existing_provs_c = {r.provider.lower() for r in rec.remote_refs}
        have_cnt = len(existing_provs_c) if strict_diverse else len(existing_routes)
        needed = max(0, effective_rf - have_cnt)
        if rec.state in _UPLOADED_STATES and needed == 0:
            continue
        for rep_i in range(needed):
            work_items.append(
                _QueuedWork(
                    chunk_id=rec.chunk_id,
                    size_bytes=rec.size_bytes,
                    replica_index=have_cnt + rep_i,
                    exclude_routes=set(existing_routes),
                )
            )

    if max_chunks is not None:
        work_items = work_items[:max_chunks]
        truncated = len(work_items) < sum(
            max(0, effective_rf - (len({r.provider.lower() for r in c.remote_refs}) if strict_diverse else len(c.remote_refs)))
            for c in manifest.chunks
        )
    else:
        truncated = False

    total_target = len(work_items)
    deque_q = _WorkDeque(work_items)
    manifest_lock = asyncio.Lock()
    stats_lock = asyncio.Lock()
    provider_sems: dict[str, asyncio.Semaphore] = {
        r.destination.provider: asyncio.Semaphore(MAX_PER_PROVIDER_WORKERS) for r in routes
    }
    reserved_routes_by_chunk: dict[int, set[str]] = {
        c.chunk_id: {f"{r.provider}:{r.destination_alias}" for r in c.remote_refs}
        for c in manifest.chunks
    }
    reserved_providers_by_chunk: dict[int, set[str]] = {
        c.chunk_id: {r.provider.lower() for r in c.remote_refs}
        for c in manifest.chunks
    }

    completed = 0
    total_attempts = 0
    retry_count = 0
    rate_limited = 0
    failed = 0
    rerouted = 0
    route_changes = 0
    wait_time_s = 0.0
    sched_overhead_s = 0.0
    bytes_uploaded = 0
    per_dest: dict[str, int] = {}
    per_dest_bytes: dict[str, int] = {}
    per_prov: dict[str, int] = {}
    rr_temp_failures = 0
    rr_perm_failures = 0
    uncertain_writes = 0
    replayed_chunks = 0

    async with manifest_lock:
        manifest.state = TransferState.UPLOADING
        manifest.updated_at = utc_now_iso()
        save_manifest_atomic(manifest, mf_path)

    async def worker() -> None:
        nonlocal completed, total_attempts, retry_count, rate_limited, failed, rerouted
        nonlocal route_changes, wait_time_s, sched_overhead_s, bytes_uploaded
        nonlocal rr_temp_failures, rr_perm_failures, uncertain_writes, replayed_chunks
        while True:
            item = await deque_q.get()
            if item is None:
                return

            item.attempt += 1
            if item.attempt > max_attempts_per_chunk:
                await deque_q.mark_done()
                raise RuntimeError(
                    f"Chunk {item.chunk_id} exceeded {max_attempts_per_chunk} upload attempts."
                )

            rec = chunk_by_id[item.chunk_id]
            cpath = src_dir / chunk_filename(item.chunk_id)
            data = cpath.read_bytes()
            chunk_sha = rec.sha256 or hashlib.sha256(data).hexdigest()

            if item.pinned_route_key:
                pinned_state = None
                if use_completion and completion_pool is not None:
                    for s in completion_pool.states:
                        if s.route.route_key == item.pinned_route_key and not s.disabled:
                            pinned_state = s
                            break
                else:
                    for s in pool._states:
                        if s.route.route_key == item.pinned_route_key and not s.disabled:
                            pinned_state = s
                            break
                state = pinned_state
                if state is not None and item.ready_at_mono > 0:
                    delay_pin = item.ready_at_mono - time.perf_counter()
                    if delay_pin > 0:
                        async with stats_lock:
                            wait_time_s += delay_pin
                        await asyncio.sleep(delay_pin)
                if state is not None:
                    async with manifest_lock:
                        reserved_routes_by_chunk.setdefault(item.chunk_id, set()).add(state.route.route_key)
                        if strict_diverse:
                            reserved_providers_by_chunk.setdefault(item.chunk_id, set()).add(state.route.destination.provider.lower())
                else:
                    item.pinned_route_key = None
                    item.pinned_op_id = None
            else:
                state = None

            if state is None:
                if use_completion and completion_pool is not None:
                    while state is None:
                        async with manifest_lock:
                            effective_exclude = item.exclude_routes | reserved_routes_by_chunk.get(item.chunk_id, set())
                            excl_provs = set(reserved_providers_by_chunk.get(item.chunk_id, set())) if strict_diverse else None
                        t_sched = time.perf_counter()
                        state, sleep_s, has_capable = await completion_pool.acquire_route(
                            item.size_bytes,
                            exclude_routes=effective_exclude,
                            exclude_providers=excl_provs,
                        )
                        async with stats_lock:
                            sched_overhead_s += time.perf_counter() - t_sched
                        if not has_capable:
                            await deque_q.mark_done()
                            raise RuntimeError(
                                f"No healthy/capable route remains for chunk {item.chunk_id}"
                                + (" under strict provider-diverse replication." if strict_diverse else ".")
                            )
                        if state is None:
                            item.cooldown_reason = item.cooldown_reason or "route_cooldown_wait"
                            async with stats_lock:
                                wait_time_s += sleep_s
                            await asyncio.sleep(sleep_s)
                    async with manifest_lock:
                        reserved_routes_by_chunk.setdefault(item.chunk_id, set()).add(state.route.route_key)
                        if strict_diverse:
                            reserved_providers_by_chunk.setdefault(item.chunk_id, set()).add(state.route.destination.provider.lower())
                elif policy == "tams_original":
                    while state is None:
                        async with manifest_lock:
                            effective_exclude = item.exclude_routes | reserved_routes_by_chunk.get(item.chunk_id, set())
                            excl_provs = set(reserved_providers_by_chunk.get(item.chunk_id, set())) if strict_diverse else None
                        t_sched = time.perf_counter()
                        state, sleep_s, has_capable = await pool.acquire_route(
                            item.size_bytes,
                            exclude_routes=effective_exclude,
                            exclude_providers=excl_provs,
                        )
                        async with stats_lock:
                            sched_overhead_s += time.perf_counter() - t_sched
                        if not has_capable:
                            await deque_q.mark_done()
                            raise RuntimeError(
                                f"No healthy/capable route remains for chunk {item.chunk_id}."
                            )
                        if state is None:
                            item.cooldown_reason = item.cooldown_reason or "route_cooldown_wait"
                            async with stats_lock:
                                wait_time_s += sleep_s
                            await asyncio.sleep(sleep_s)
                    async with manifest_lock:
                        reserved_routes_by_chunk.setdefault(item.chunk_id, set()).add(state.route.route_key)
                        if strict_diverse:
                            reserved_providers_by_chunk.setdefault(item.chunk_id, set()).add(state.route.destination.provider.lower())
                else:
                    async with manifest_lock:
                        effective_exclude = (item.exclude_routes | reserved_routes_by_chunk.get(item.chunk_id, set())) if strict_diverse else None
                        excl_provs = set(reserved_providers_by_chunk.get(item.chunk_id, set())) if strict_diverse else None
                    t_sched = time.perf_counter()
                    state = await pool.acquire_static_rr(
                        item.chunk_id,
                        item.size_bytes,
                        exclude_routes=effective_exclude,
                        exclude_providers=excl_provs,
                    )
                    async with stats_lock:
                        sched_overhead_s += time.perf_counter() - t_sched
                    if strict_diverse:
                        async with manifest_lock:
                            reserved_routes_by_chunk.setdefault(item.chunk_id, set()).add(state.route.route_key)
                            reserved_providers_by_chunk.setdefault(item.chunk_id, set()).add(state.route.destination.provider.lower())

            was_reroute = item.last_429_mono is not None
            item.last_429_mono = None
            changed_route = (
                item.last_route_key is not None and state.route.route_key != item.last_route_key
            )
            item.last_route_key = state.route.route_key

            op_id = item.pinned_op_id or compute_upload_operation_id(
                transfer_id=manifest.transfer_id,
                chunk_id=item.chunk_id,
                replica_index=item.replica_index,
                destination_key=state.route.route_key,
                sha256=chunk_sha,
                size_bytes=len(data),
            )
            attempt_id = new_attempt_id()
            queue_wait_ms = max(0.0, (time.perf_counter() - item.enqueued_mono) * 1000.0)
            req_retry_reason = item.retry_reason
            req_cooldown_reason = item.cooldown_reason
            item.retry_reason = None
            item.cooldown_reason = None

            call_start = time.perf_counter()
            dispatch_ts = time.time()
            try:
                async with provider_sems[state.route.destination.provider]:
                    coro = _invoke_with_supported_kwargs(
                        state.route.adapter.upload,
                        state.route.destination,
                        item.chunk_id,
                        data,
                        required_kwargs={
                            "filename": chunk_filename(item.chunk_id),
                            "transfer_id": manifest.transfer_id,
                        },
                        optional_kwargs={
                            "operation_id": op_id,
                            "trace_id": item.trace_id,
                            "attempt_id": attempt_id,
                            "replica_index": item.replica_index,
                            "content_sha256": chunk_sha,
                        },
                    )
                    result = await coro
            except Exception as exc:
                now_ts = time.time()
                err_msg = redact_secrets(f"{type(exc).__name__}: {exc}")
                result = ProviderResult(
                    ProviderOperation.UPLOAD,
                    state.route.destination,
                    False,
                    dispatch_ts,
                    now_ts,
                    (time.perf_counter() - call_start) * 1000.0,
                    error=ProviderError(
                        code=ProviderErrorCode.NETWORK_ERROR,
                        message=err_msg,
                        retryable=True,
                    ),
                    operation_id=op_id,
                    uncertain=True,
                    trace_id=item.trace_id,
                    attempt_id=attempt_id,
                )
            call_elapsed = time.perf_counter() - call_start
            call_elapsed_ms = call_elapsed * 1000.0

            # If upload acknowledgement was lost and adapter supports direct reconciliation
            # (e.g. Cloudflare R2 signed HEAD), try to confirm before retrying or failing over.
            if (not result.ok) and _is_uncertain_upload_result(result) and hasattr(state.route.adapter, "reconcile_upload"):
                try:
                    rec_res = await state.route.adapter.reconcile_upload(
                        state.route.destination,
                        item.chunk_id,
                        size_bytes=len(data),
                        sha256=chunk_sha,
                        transfer_id=manifest.transfer_id,
                        operation_id=op_id,
                        filename=chunk_filename(item.chunk_id),
                        trace_id=item.trace_id,
                        attempt_id=attempt_id,
                    )
                    if rec_res.ok and rec_res.value is not None:
                        result = rec_res
                    elif rec_res.error is not None and rec_res.error.code == ProviderErrorCode.CONFLICT:
                        result = rec_res
                except Exception:
                    pass

            if trace_store is not None:
                trace_store.record(
                    AttemptTraceRecord(
                        trace_id=item.trace_id,
                        attempt_id=attempt_id,
                        operation_id=op_id,
                        transfer_id=manifest.transfer_id,
                        chunk_id=item.chunk_id,
                        operation="upload",
                        provider=state.route.destination.provider,
                        destination_alias=state.route.destination.alias,
                        transport_path=_transport_path_for(state.route.adapter),
                        attempt_number=item.attempt,
                        outcome=_trace_outcome(result),
                        bytes_transferred=len(data) if result.ok else 0,
                        status_code=result.status_code,
                        retry_reason=req_retry_reason,
                        cooldown_reason=req_cooldown_reason or ("rate_limit_backoff" if result.is_rate_limited else None),
                        retry_after_s=result.retry_after,
                        queue_wait_ms=queue_wait_ms,
                        client_duration_ms=call_elapsed_ms,
                        relay_duration_ms=result.relay_duration_ms,
                        upstream_duration_ms=result.upstream_duration_ms,
                    )
                )

            t_rec = time.perf_counter()
            if use_completion and completion_pool is not None:
                await completion_pool.record_outcome(
                    state,
                    result,
                    chunk_bytes=len(data),
                    elapsed_s=call_elapsed,
                )
            else:
                await pool.record_outcome(state, result)
            async with stats_lock:
                sched_overhead_s += time.perf_counter() - t_rec
                total_attempts += 1
                if item.attempt > 1:
                    retry_count += 1
                if changed_route:
                    route_changes += 1
                if was_reroute:
                    rerouted += 1
                if result.replayed and result.ok:
                    replayed_chunks += 1
                if result.is_rate_limited:
                    rate_limited += 1
                elif not result.ok:
                    failed += 1

            if result.ok and result.value is not None:
                committed = False
                async with manifest_lock:
                    existing_keys = {
                        (r.provider, r.destination_alias, r.remote_id) for r in rec.remote_refs
                    }
                    existing_op_keys = {
                        (r.provider, r.destination_alias, r.metadata.get("operation_id"))
                        for r in rec.remote_refs
                        if r.metadata.get("operation_id")
                    }
                    existing_provs_now = {r.provider.lower() for r in rec.remote_refs}
                    ref = result.value
                    if op_id and not ref.metadata.get("operation_id"):
                        meta = dict(ref.metadata)
                        meta["operation_id"] = op_id
                        ref = RemoteObjectRef(
                            provider=ref.provider,
                            destination_alias=ref.destination_alias,
                            remote_id=ref.remote_id,
                            size_bytes=ref.size_bytes,
                            checksum_sha256=ref.checksum_sha256,
                            container_id=ref.container_id,
                            metadata=meta,
                        )
                    key = (ref.provider, ref.destination_alias, ref.remote_id)
                    op_key = (ref.provider, ref.destination_alias, op_id)
                    prov_ok = (not strict_diverse) or (ref.provider.lower() not in existing_provs_now)
                    if key not in existing_keys and op_key not in existing_op_keys and prov_ok and len(rec.remote_refs) < effective_rf:
                        rec.remote_refs.append(ref)
                        committed = True
                    # Clear any prior uncertain record for this exact operation_id once confirmed.
                    if rec.uncertain_uploads:
                        rec.uncertain_uploads = [
                            u for u in rec.uncertain_uploads if u.get("operation_id") != op_id
                        ]
                    rec.attempts += 1
                    rec.state = ChunkState.UPLOADED
                    rec.updated_at = utc_now_iso()
                    manifest.updated_at = utc_now_iso()
                    save_manifest_atomic(manifest, mf_path)

                if committed:
                    async with stats_lock:
                        completed += 1
                        bytes_uploaded += len(data)
                        rk = state.route.route_key
                        prov = state.route.destination.provider
                        per_dest[rk] = per_dest.get(rk, 0) + 1
                        per_dest_bytes[rk] = per_dest_bytes.get(rk, 0) + len(data)
                        per_prov[prov] = per_prov.get(prov, 0) + 1

                await deque_q.mark_done()
                continue

            # Conflicting operation_id reuse must never be silently retried.
            if result.error is not None and result.error.code == ProviderErrorCode.CONFLICT:
                await deque_q.mark_done()
                raise RuntimeError(
                    f"Idempotency conflict on chunk {item.chunk_id} ({op_id}): {result.error.message}"
                )

            # Lost acknowledgement / uncertain write handling.
            if _is_uncertain_upload_result(result):
                async with stats_lock:
                    uncertain_writes += 1
                if _supports_idempotent_retry(state.route.adapter) and item.attempt < max_attempts_per_chunk:
                    # Pin retry to the same relay route and operation_id so a committed
                    # receipt is replayed rather than creating a duplicate elsewhere.
                    item.pinned_route_key = state.route.route_key
                    item.pinned_op_id = op_id
                    item.retry_reason = "lost_ack_idempotent_replay"
                    item.cooldown_reason = "uncertain_retry_backoff"
                    delay_u = min(5.0, max(0.01, result.retry_after or default_retry_delay))
                    item.ready_at_mono = time.perf_counter() + delay_u
                    item.enqueued_mono = time.perf_counter()
                    async with manifest_lock:
                        rec.attempts += 1
                        if not any(u.get("operation_id") == op_id for u in rec.uncertain_uploads):
                            rec.uncertain_uploads.append(
                                {
                                    "operation_id": op_id,
                                    "provider": state.route.destination.provider,
                                    "destination_alias": state.route.destination.alias,
                                    "chunk_id": item.chunk_id,
                                    "replica_index": item.replica_index,
                                    "status": "uncertain",
                                    "error_code": result.error.code.value if result.error else "uncertain_write",
                                    "updated_at": utc_now_iso(),
                                }
                            )
                        save_manifest_atomic(manifest, mf_path)
                    await deque_q.requeue_front(item)
                    continue

                # Direct provider cannot reconcile this uncertain write: record honestly in manifest.
                async with manifest_lock:
                    rec.attempts += 1
                    if not any(u.get("operation_id") == op_id for u in rec.uncertain_uploads):
                        rec.uncertain_uploads.append(
                            {
                                "operation_id": op_id,
                                "provider": state.route.destination.provider,
                                "destination_alias": state.route.destination.alias,
                                "chunk_id": item.chunk_id,
                                "replica_index": item.replica_index,
                                "status": "uncertain",
                                "error_code": result.error.code.value if result.error else "uncertain_write",
                                "updated_at": utc_now_iso(),
                            }
                        )
                    rec.state = ChunkState.FAILED if not rec.remote_refs else rec.state
                    manifest.updated_at = utc_now_iso()
                    save_manifest_atomic(manifest, mf_path)

            fail_kind = classify_failure(result)
            if use_completion and completion_pool is not None:
                can_retry = fail_kind in ("temporary", "permanent_route", "permanent_payload")
            else:
                can_retry = _is_retryable_failure(result)

            if can_retry:
                item.pinned_route_key = None
                item.pinned_op_id = None
                item.retry_reason = (
                    "rate_limited_429"
                    if result.is_rate_limited
                    else (result.error.code.value if result.error else "retryable_error")
                )
                item.enqueued_mono = time.perf_counter()
                async with manifest_lock:
                    existing_done = {f"{r.provider}:{r.destination_alias}" for r in rec.remote_refs}
                    if state.route.route_key not in existing_done:
                        reserved_routes_by_chunk.get(item.chunk_id, set()).discard(state.route.route_key)
                    if strict_diverse:
                        existing_provs_done = {r.provider.lower() for r in rec.remote_refs}
                        if state.route.destination.provider.lower() not in existing_provs_done:
                            reserved_providers_by_chunk.get(item.chunk_id, set()).discard(state.route.destination.provider.lower())
                if not use_completion:
                    if fail_kind in ("permanent_route", "permanent_payload"):
                        rr_perm_failures += 1
                    else:
                        rr_temp_failures += 1
                if result.is_rate_limited:
                    item.last_429_mono = time.perf_counter()
                    item.cooldown_reason = f"retry_after_{result.rate_limit_scope.value}"
                    if policy == "rr":
                        delay = result.retry_after or default_retry_delay
                        async with stats_lock:
                            wait_time_s += delay
                        await asyncio.sleep(delay)
                elif fail_kind in ("permanent_route", "permanent_payload"):
                    item.exclude_routes.add(state.route.route_key)
                    if policy != "rr":
                        has_alt = (
                            any(
                                not s.disabled
                                and s.supports_size(item.size_bytes)
                                and s.route.route_key not in item.exclude_routes
                                for s in completion_pool.states
                            )
                            if (use_completion and completion_pool is not None)
                            else pool.eligible_count(item.size_bytes, item.exclude_routes) > 0
                        )
                        if not has_alt:
                            await deque_q.mark_done()
                            msg = result.error.message if result.error else "No healthy route remains"
                            raise RuntimeError(
                                f"Permanent failure on chunk {item.chunk_id} with no eligible routes left: {msg}"
                            )
                await deque_q.requeue_front(item)
                continue

            await deque_q.mark_done()
            msg = result.error.message if result.error else "Unknown upload error"
            raise RuntimeError(f"Non-retryable upload error on chunk {item.chunk_id}: {msg}")

    start_mono = time.perf_counter()
    workers = [
        asyncio.create_task(worker())
        for _ in range(min(num_workers, max(1, total_target)))
    ]
    if total_target > 0:
        await asyncio.gather(*workers)
    elapsed = time.perf_counter() - start_mono

    all_done = all(
        c.state in _UPLOADED_STATES
        and (
            len({r.provider.lower() for r in c.remote_refs}) >= effective_rf
            if strict_diverse
            else len(c.remote_refs) >= effective_rf
        )
        for c in manifest.chunks
    )
    async with manifest_lock:
        manifest.state = TransferState.UPLOADED if (all_done and not truncated) else TransferState.INTERRUPTED
        manifest.updated_at = utc_now_iso()
        save_manifest_atomic(manifest, mf_path)

    goodput = (bytes_uploaded * 8.0) / (elapsed * 1_000_000.0) if elapsed > 0 else 0.0
    penalty = (rate_limited / total_attempts) * 100.0 if total_attempts > 0 else 0.0
    return manifest, MultipathRunSummary(
        policy=policy,
        phase="upload",
        total_chunks=total_target,
        completed_chunks=completed,
        total_attempts=total_attempts,
        rate_limited_attempts=rate_limited,
        failed_attempts=failed,
        rerouted_chunks=rerouted,
        bytes_uploaded=bytes_uploaded,
        bytes_downloaded=0,
        bytes_verified=0,
        elapsed_seconds=elapsed,
        goodput_mbps=goodput,
        penalty_rate_pct=penalty,
        per_destination_chunks=per_dest,
        per_provider_chunks=per_prov,
        retry_count=retry_count,
        wait_time_seconds=wait_time_s,
        route_changes=route_changes,
        recovery_events=(completion_pool.recovery_events if completion_pool is not None else 0),
        recovery_time_seconds=(completion_pool.total_recovery_time_s if completion_pool is not None else 0.0),
        temporary_failures=(
            completion_pool.temporary_failures if completion_pool is not None else rr_temp_failures
        ),
        permanent_failures=(
            completion_pool.permanent_failures if completion_pool is not None else rr_perm_failures
        ),
        scheduling_overhead_seconds=sched_overhead_s,
        per_destination_bytes=per_dest_bytes,
        uncertain_writes=uncertain_writes,
        replayed_chunks=replayed_chunks,
    )


async def schedule_download_multipath(
    routes: list[RouteDescriptor],
    manifest_path: str | Path,
    out_chunks_dir: str | Path,
    *,
    num_workers: int = 6,
    default_retry_delay: float = 0.25,
    max_attempts_per_ref: int = 3,
    selection_strategy: Literal["adaptive", "reference_order"] = "adaptive",
    max_total_attempts_per_chunk: int = 6,
    completion_config: CompletionTimeConfig | None = None,
    trace_store: TraceStore | None = None,
) -> tuple[TransferManifest, MultipathRunSummary]:
    """Concurrently retrieve chunks across recorded destinations with adaptive replica selection."""
    mf_path = Path(manifest_path)
    out_dir = Path(out_chunks_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    num_workers = clamp_workers(num_workers, hard_max=MAX_GLOBAL_WORKERS)
    manifest = load_manifest(mf_path)
    pool = MultipathPool(routes, default_retry_delay=default_retry_delay)
    ct_cfg = (
        completion_config
        if completion_config is not None
        else CompletionTimeConfig.for_policy("tams", default_retry_delay=default_retry_delay)
    )
    completion_pool = CompletionTimePool(routes, config=ct_cfg) if selection_strategy == "adaptive" else None
    provider_sems: dict[str, asyncio.Semaphore] = {
        r.destination.provider: asyncio.Semaphore(MAX_PER_PROVIDER_WORKERS) for r in routes
    }

    queue: asyncio.Queue[ChunkRecord] = asyncio.Queue()
    for rec in sorted(manifest.chunks, key=lambda c: c.chunk_id):
        dest_chunk = out_dir / chunk_filename(rec.chunk_id)
        if (
            rec.state in (ChunkState.DOWNLOADED, ChunkState.VERIFIED)
            and dest_chunk.is_file()
            and dest_chunk.stat().st_size == rec.size_bytes
        ):
            # Phase 25: reuse local chunk ONLY if its SHA-256 still matches the manifest.
            if rec.sha256 is None or hashlib.sha256(dest_chunk.read_bytes()).hexdigest() == rec.sha256:
                continue
        queue.put_nowait(rec)

    total_target = queue.qsize()
    manifest_lock = asyncio.Lock()
    stats_lock = asyncio.Lock()

    completed = 0
    total_attempts = 0
    retry_count = 0
    rate_limited = 0
    failed = 0
    rerouted = 0
    wait_time_s = 0.0
    bytes_downloaded = 0
    bytes_verified = 0
    per_dest: dict[str, int] = {}
    per_dest_bytes: dict[str, int] = {}
    per_prov: dict[str, int] = {}

    async with manifest_lock:
        manifest.state = TransferState.DOWNLOADING
        manifest.updated_at = utc_now_iso()
        save_manifest_atomic(manifest, mf_path)

    async def worker() -> None:
        nonlocal completed, total_attempts, retry_count, rate_limited, failed, rerouted
        nonlocal wait_time_s, bytes_downloaded, bytes_verified
        while True:
            try:
                rec = queue.get_nowait()
            except asyncio.QueueEmpty:
                return

            try:
                if not rec.remote_refs:
                    raise IntegrityError(f"Chunk {rec.chunk_id} has no remote_refs.")

                delivered = False
                tried_any_failure = False
                failure_notes: list[str] = []
                dl_trace_id = new_trace_id()
                dl_enqueued_mono = time.perf_counter()
                dl_retry_reason: str | None = None
                dl_cooldown_reason: str | None = None

                if selection_strategy == "adaptive" and completion_pool is not None:
                    refs_by_route: dict[str, RemoteObjectRef] = {}
                    for r in rec.remote_refs:
                        rk = f"{r.provider}:{r.destination_alias}"
                        if rk not in refs_by_route:
                            refs_by_route[rk] = r
                    excluded_routes: set[str] = set()
                    for rk in list(refs_by_route.keys()):
                        if pool.get_route_by_ref(refs_by_route[rk]) is None:
                            tried_any_failure = True
                            excluded_routes.add(rk)
                            failure_notes.append(f"provider={rk}, category=route_unavailable, detail=no active route")

                    chunk_attempts = 0
                    budget = max(1, int(max_total_attempts_per_chunk))
                    while chunk_attempts < budget and not delivered:
                        eligible_keys = {k for k in refs_by_route.keys() if k not in excluded_routes}
                        if not eligible_keys:
                            break
                        state, sleep_s, has_capable = await completion_pool.acquire_route(
                            rec.size_bytes, include_routes=eligible_keys
                        )
                        if not has_capable:
                            break
                        if state is None:
                            dl_cooldown_reason = "route_cooldown_wait"
                            wait_s = min(10.0, max(0.01, sleep_s))
                            async with stats_lock:
                                wait_time_s += wait_s
                            await asyncio.sleep(wait_s)
                            continue

                        rk = state.route.route_key
                        ref = refs_by_route[rk]
                        chunk_attempts += 1
                        dl_attempt_id = new_attempt_id()
                        dl_qwait_ms = max(0.0, (time.perf_counter() - dl_enqueued_mono) * 1000.0)
                        call_start = time.perf_counter()
                        async with provider_sems[state.route.destination.provider]:
                            result = await _invoke_with_supported_kwargs(
                                state.route.adapter.download,
                                ref,
                                optional_kwargs={"trace_id": dl_trace_id, "attempt_id": dl_attempt_id},
                            )
                        call_elapsed = time.perf_counter() - call_start
                        if trace_store is not None:
                            trace_store.record(
                                AttemptTraceRecord(
                                    trace_id=dl_trace_id,
                                    attempt_id=dl_attempt_id,
                                    transfer_id=manifest.transfer_id,
                                    chunk_id=rec.chunk_id,
                                    operation="download",
                                    provider=state.route.destination.provider,
                                    destination_alias=state.route.destination.alias,
                                    transport_path=_transport_path_for(state.route.adapter),
                                    attempt_number=chunk_attempts,
                                    outcome=_trace_outcome(result),
                                    bytes_transferred=result.bytes_transferred if result.ok else 0,
                                    status_code=result.status_code,
                                    retry_reason=dl_retry_reason,
                                    cooldown_reason=dl_cooldown_reason or ("rate_limit_backoff" if result.is_rate_limited else None),
                                    retry_after_s=result.retry_after,
                                    queue_wait_ms=dl_qwait_ms,
                                    client_duration_ms=call_elapsed * 1000.0,
                                    relay_duration_ms=result.relay_duration_ms,
                                    upstream_duration_ms=result.upstream_duration_ms,
                                )
                            )
                        dl_enqueued_mono = time.perf_counter()
                        dl_retry_reason = None
                        dl_cooldown_reason = None
                        rx_bytes = len(result.value) if (result.ok and result.value is not None) else rec.size_bytes
                        await completion_pool.record_outcome(
                            state,
                            result,
                            chunk_bytes=rx_bytes,
                            elapsed_s=call_elapsed,
                        )
                        async with stats_lock:
                            total_attempts += 1
                            if chunk_attempts > 1:
                                retry_count += 1
                            if tried_any_failure:
                                rerouted += 1
                            if result.is_rate_limited:
                                rate_limited += 1
                            elif not result.ok:
                                failed += 1
                            bytes_downloaded += result.bytes_transferred

                        if not result.ok or result.value is None:
                            tried_any_failure = True
                            category = _classify_retrieval_failure(result)
                            dl_retry_reason = category
                            detail = redact_secrets(
                                result.error.message if result.error is not None else "empty download response"
                            )
                            failure_notes.append(f"provider={rk}, category={category}, detail={detail}")
                            if category in ("missing_object", "auth_error") or classify_failure(result) == "permanent_route":
                                excluded_routes.add(rk)
                            continue

                        data = result.value
                        if rec.sha256 is not None and hashlib.sha256(data).hexdigest() != rec.sha256:
                            tried_any_failure = True
                            excluded_routes.add(rk)
                            failure_notes.append(
                                f"provider={rk}, category=checksum_mismatch, "
                                f"detail=downloaded chunk SHA-256 did not match manifest"
                            )
                            async with stats_lock:
                                failed += 1
                            continue

                        dest_chunk = out_dir / chunk_filename(rec.chunk_id)
                        fd, tmp_name = tempfile.mkstemp(
                            prefix=f".chunk_{rec.chunk_id:08d}.",
                            suffix=".tmp",
                            dir=out_dir,
                        )
                        tmp_path = Path(tmp_name)
                        try:
                            with os.fdopen(fd, "wb") as handle:
                                handle.write(data)
                                handle.flush()
                                os.fsync(handle.fileno())
                            os.replace(tmp_path, dest_chunk)
                        except Exception:
                            tmp_path.unlink(missing_ok=True)
                            raise

                        async with manifest_lock:
                            rec.state = ChunkState.DOWNLOADED
                            rec.updated_at = utc_now_iso()
                            manifest.updated_at = utc_now_iso()
                            save_manifest_atomic(manifest, mf_path)

                        async with stats_lock:
                            completed += 1
                            bytes_verified += len(data)
                            prov = state.route.destination.provider
                            per_dest[rk] = per_dest.get(rk, 0) + 1
                            per_dest_bytes[rk] = per_dest_bytes.get(rk, 0) + len(data)
                            per_prov[prov] = per_prov.get(prov, 0) + 1

                        delivered = True
                        break
                else:
                    for ref in rec.remote_refs:
                        provider_label = f"{ref.provider}:{ref.destination_alias}"
                        route = pool.get_route_by_ref(ref)
                        if route is None:
                            tried_any_failure = True
                            failure_notes.append(
                                f"provider={provider_label}, category=route_unavailable, detail=no active route"
                            )
                            continue

                        result = None
                        attempts_allowed = max(1, int(max_attempts_per_ref))
                        for attempt in range(1, attempts_allowed + 1):
                            async with provider_sems[route.destination.provider]:
                                result = await route.adapter.download(ref)
                            async with stats_lock:
                                total_attempts += 1
                                if attempt > 1:
                                    retry_count += 1
                                if tried_any_failure:
                                    rerouted += 1
                                if result.is_rate_limited:
                                    rate_limited += 1
                                elif not result.ok:
                                    failed += 1
                                bytes_downloaded += result.bytes_transferred

                            if result.ok and result.value is not None:
                                break

                            is_retryable = bool(
                                result.is_rate_limited
                                or (
                                    result.error is not None
                                    and result.error.retryable
                                    and result.error.code
                                    in (
                                        ProviderErrorCode.TIMEOUT,
                                        ProviderErrorCode.NETWORK_ERROR,
                                        ProviderErrorCode.RATE_LIMITED,
                                        ProviderErrorCode.SERVER_ERROR,
                                    )
                                )
                            )
                            if is_retryable and attempt < attempts_allowed:
                                tried_any_failure = True
                                hint = result.retry_after
                                delay = (
                                    hint
                                    if (hint is not None and hint > 0)
                                    else default_retry_delay * (2 ** (attempt - 1))
                                )
                                async with stats_lock:
                                    wait_time_s += min(10.0, delay)
                                await asyncio.sleep(min(10.0, delay))
                                continue
                            break

                        assert result is not None
                        if not result.ok or result.value is None:
                            tried_any_failure = True
                            category = _classify_retrieval_failure(result)
                            detail = redact_secrets(
                                result.error.message if result.error is not None else "empty download response"
                            )
                            failure_notes.append(
                                f"provider={provider_label}, category={category}, detail={detail}"
                            )
                            continue

                        data = result.value
                        if rec.sha256 is not None and hashlib.sha256(data).hexdigest() != rec.sha256:
                            tried_any_failure = True
                            failure_notes.append(
                                f"provider={provider_label}, category=checksum_mismatch, "
                                f"detail=downloaded chunk SHA-256 did not match manifest"
                            )
                            async with stats_lock:
                                failed += 1
                            continue

                        dest_chunk = out_dir / chunk_filename(rec.chunk_id)
                        fd, tmp_name = tempfile.mkstemp(
                            prefix=f".chunk_{rec.chunk_id:08d}.",
                            suffix=".tmp",
                            dir=out_dir,
                        )
                        tmp_path = Path(tmp_name)
                        try:
                            with os.fdopen(fd, "wb") as handle:
                                handle.write(data)
                                handle.flush()
                                os.fsync(handle.fileno())
                            os.replace(tmp_path, dest_chunk)
                        except Exception:
                            tmp_path.unlink(missing_ok=True)
                            raise

                        async with manifest_lock:
                            rec.state = ChunkState.DOWNLOADED
                            rec.updated_at = utc_now_iso()
                            manifest.updated_at = utc_now_iso()
                            save_manifest_atomic(manifest, mf_path)

                        async with stats_lock:
                            completed += 1
                            bytes_verified += len(data)
                            rk = route.route_key
                            prov = route.destination.provider
                            per_dest[rk] = per_dest.get(rk, 0) + 1
                            per_dest_bytes[rk] = per_dest_bytes.get(rk, 0) + len(data)
                            per_prov[prov] = per_prov.get(prov, 0) + 1

                        delivered = True
                        break

                if not delivered:
                    async with manifest_lock:
                        rec.state = ChunkState.FAILED
                        manifest.state = TransferState.FAILED
                        manifest.updated_at = utc_now_iso()
                        save_manifest_atomic(manifest, mf_path)
                    detail_text = "; ".join(f"[{note}]" for note in failure_notes) or "[category=unknown]"
                    raise RuntimeError(
                        redact_secrets(
                            f"Chunk {rec.chunk_id} retrieval failed {detail_text}."
                        )
                    )
            finally:
                queue.task_done()

    start_mono = time.perf_counter()
    workers = [
        asyncio.create_task(worker())
        for _ in range(min(num_workers, max(1, total_target)))
    ]
    if total_target > 0:
        await asyncio.gather(*workers)
    elapsed = time.perf_counter() - start_mono

    goodput = (bytes_verified * 8.0) / (elapsed * 1_000_000.0) if elapsed > 0 else 0.0
    penalty = (rate_limited / total_attempts) * 100.0 if total_attempts > 0 else 0.0
    return manifest, MultipathRunSummary(
        policy=("tams_download_adaptive" if selection_strategy == "adaptive" else "reference_order"),
        phase="download",
        total_chunks=total_target,
        completed_chunks=completed,
        total_attempts=total_attempts,
        rate_limited_attempts=rate_limited,
        failed_attempts=failed,
        rerouted_chunks=rerouted,
        bytes_uploaded=0,
        bytes_downloaded=bytes_downloaded,
        bytes_verified=bytes_verified,
        elapsed_seconds=elapsed,
        goodput_mbps=goodput,
        penalty_rate_pct=penalty,
        per_destination_chunks=per_dest,
        per_provider_chunks=per_prov,
        retry_count=retry_count,
        wait_time_seconds=wait_time_s,
        recovery_events=(completion_pool.recovery_events if completion_pool is not None else 0),
        per_destination_bytes=per_dest_bytes,
    )
