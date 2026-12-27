"""Equal-weight byte-aware Deficit Round Robin (DRR) multi-file scheduler (Item 8).

Documented policy:
  - **Deficit Round Robin (DRR)** with equal weights across active files and a
    configurable byte quantum (default ``256 KiB``).
  - If all runnable files have head chunks larger than their current deficit,
    the scheduler advances one round with an effective quantum bumped to the
    smallest runnable chunk size so large-chunk files never starve.
  - Preserves existing per-chunk route selection (``CompletionTimePool`` for
    TAMS policies, static RR index for ``rr``), global worker limits,
    per-provider semaphores, cooldowns, retry budgets, atomic manifest commits,
    ``compute_upload_operation_id()``, and ``TraceStore`` tracing.
  - Paused files or files whose remaining chunks are waiting on retry
    deadlines/cooldowns yield immediately to other runnable files.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tams.completion_scheduler import CompletionTimeConfig, CompletionTimePool, classify_failure
from tams.contracts import (
    ProviderError,
    ProviderErrorCode,
    ProviderOperation,
    ProviderResult,
    RemoteObjectRef,
)
from tams.idempotency import compute_upload_operation_id
from tams.local_store import chunk_filename, load_manifest, save_manifest_atomic
from tams.manifest import ChunkRecord, ChunkState, TransferManifest, TransferState, utc_now_iso
from tams.multipath_scheduler import (
    MultipathPool,
    RouteDescriptor,
    _invoke_with_supported_kwargs,
    _is_uncertain_upload_result,
    _supports_idempotent_retry,
    _trace_outcome,
    _transport_path_for,
)
from tams.security import MAX_GLOBAL_WORKERS, MAX_PER_PROVIDER_WORKERS, clamp_workers, redact_secrets
from tams.tracing import AttemptTraceRecord, TraceStore, new_attempt_id, new_trace_id

DEFAULT_DRR_QUANTUM_BYTES = 256 * 1024
DEFAULT_MAX_ACTIVE_FILES = 4
_UPLOADED_STATES: frozenset[ChunkState] = frozenset(
    {ChunkState.UPLOADED, ChunkState.DOWNLOADED, ChunkState.VERIFIED}
)


@dataclass(slots=True)
class _FileChunkItem:
    chunk_id: int
    size_bytes: int
    replica_index: int = 0
    attempt: int = 0
    exclude_routes: set[str] = field(default_factory=set)
    ready_at_mono: float = 0.0
    trace_id: str = field(default_factory=new_trace_id)
    enqueued_mono: float = field(default_factory=time.perf_counter)
    retry_reason: str | None = None
    cooldown_reason: str | None = None
    pinned_route_key: str | None = None
    pinned_op_id: str | None = None


@dataclass(slots=True)
class FairFileTask:
    """One concurrent file managed by ``FairMultiFileScheduler``."""

    file_id: str
    transfer_id: str
    manifest_path: Path
    chunks_dir: Path
    routes: list[RouteDescriptor]
    policy: str = "tams"
    replication_factor: int = 1
    replication_policy: str = "default"
    max_attempts_per_chunk: int = 20
    default_retry_delay: float = 0.5
    cancel_event: threading.Event | None = None
    pause_event: threading.Event | None = None
    on_progress: Callable[[dict[str, Any]], None] | None = None
    on_complete: Callable[[dict[str, Any]], None] | None = None
    # Internal runtime state
    manifest: TransferManifest | None = None
    chunk_by_id: dict[int, ChunkRecord] = field(default_factory=dict)
    pending: deque[_FileChunkItem] = field(default_factory=deque)
    in_flight: int = 0
    deficit_bytes: int = 0
    completed_refs: int = 0
    total_refs: int = 0
    bytes_uploaded: int = 0
    total_attempts: int = 0
    retry_count: int = 0
    rate_limited: int = 0
    per_destination_chunks: dict[str, int] = field(default_factory=dict)
    per_destination_bytes: dict[str, int] = field(default_factory=dict)
    reserved_routes: dict[int, set[str]] = field(default_factory=dict)
    reserved_providers: dict[int, set[str]] = field(default_factory=dict)
    enqueued_mono: float = field(default_factory=time.perf_counter)
    first_progress_mono: float | None = None
    finished_mono: float | None = None
    status: str = "queued"
    error: str | None = None
    strict_diverse: bool = False
    effective_rf: int = 1
    _manifest_lock: asyncio.Lock | None = None

    def initialize(self) -> None:
        self.manifest = load_manifest(self.manifest_path)
        self.strict_diverse = self.replication_policy == "provider_diverse"
        self.effective_rf = max(2, int(self.replication_factor)) if self.strict_diverse else max(1, int(self.replication_factor))
        self.chunk_by_id = {c.chunk_id: c for c in self.manifest.chunks}
        self.reserved_routes = {
            c.chunk_id: {f"{r.provider}:{r.destination_alias}" for r in c.remote_refs}
            for c in self.manifest.chunks
        }
        self.reserved_providers = {
            c.chunk_id: {r.provider.lower() for r in c.remote_refs}
            for c in self.manifest.chunks
        }
        self.pending.clear()
        already_done_bytes = 0
        for rec in sorted(self.manifest.chunks, key=lambda c: c.chunk_id):
            existing_routes = {f"{r.provider}:{r.destination_alias}" for r in rec.remote_refs}
            existing_provs = {r.provider.lower() for r in rec.remote_refs}
            have_cnt = len(existing_provs) if self.strict_diverse else len(existing_routes)
            if have_cnt > 0:
                already_done_bytes += rec.size_bytes
                self.completed_refs += have_cnt
            needed = max(0, self.effective_rf - have_cnt)
            self.total_refs += have_cnt + needed
            if rec.state in _UPLOADED_STATES and needed == 0:
                continue
            if self.strict_diverse:
                capable_provs = {
                    r.destination.provider.lower()
                    for r in self.routes
                    if (
                        getattr(getattr(r.adapter, "capabilities", None), "max_chunk_bytes", None) is None
                        or rec.size_bytes <= r.adapter.capabilities.max_chunk_bytes
                    )
                }
                if len(existing_provs | capable_provs) < self.effective_rf:
                    raise ValueError(
                        f"Provider-diverse replication (R={self.effective_rf}) cannot be satisfied "
                        f"for chunk {rec.chunk_id} ({rec.size_bytes} B)."
                    )
            for rep_i in range(needed):
                self.pending.append(
                    _FileChunkItem(
                        chunk_id=rec.chunk_id,
                        size_bytes=rec.size_bytes,
                        replica_index=have_cnt + rep_i,
                        exclude_routes=set(existing_routes),
                    )
                )
        self.bytes_uploaded = already_done_bytes
        self.manifest.state = TransferState.UPLOADING
        self.manifest.updated_at = utc_now_iso()
        save_manifest_atomic(self.manifest, self.manifest_path)
        self.status = "running" if self.pending else "uploaded"
        self._manifest_lock = asyncio.Lock()

    def is_paused(self) -> bool:
        return bool(self.pause_event is not None and self.pause_event.is_set())

    def is_cancelled(self) -> bool:
        return bool(self.cancel_event is not None and self.cancel_event.is_set())

    def snapshot(self) -> dict[str, Any]:
        mf = self.manifest
        done_chunks = (
            sum(1 for c in mf.chunks if c.state in _UPLOADED_STATES)
            if mf is not None
            else 0
        )
        total_chunks = mf.chunk_count if mf is not None else 0
        return {
            "file_id": self.file_id,
            "transfer_id": self.transfer_id,
            "status": self.status,
            "completed_chunks": done_chunks,
            "total_chunks": total_chunks,
            "bytes_uploaded": self.bytes_uploaded,
            "total_attempts": self.total_attempts,
            "retry_count": self.retry_count,
            "rate_limited": self.rate_limited,
            "per_destination_chunks": dict(self.per_destination_chunks),
            "per_destination_bytes": dict(self.per_destination_bytes),
            "first_progress_s": (
                round(self.first_progress_mono - self.enqueued_mono, 6)
                if self.first_progress_mono is not None
                else None
            ),
            "completion_s": (
                round(self.finished_mono - self.enqueued_mono, 6)
                if self.finished_mono is not None
                else None
            ),
            "error": self.error,
        }


class FairMultiFileScheduler:
    """Shared-worker byte-aware Deficit Round Robin scheduler across files."""

    def __init__(
        self,
        *,
        max_global_workers: int = 6,
        max_active_files: int = DEFAULT_MAX_ACTIVE_FILES,
        quantum_bytes: int = DEFAULT_DRR_QUANTUM_BYTES,
        trace_store: TraceStore | None = None,
        completion_config: CompletionTimeConfig | None = None,
        poll_new_files: Callable[[int], list[FairFileTask]] | None = None,
    ) -> None:
        self.max_global_workers = clamp_workers(max_global_workers, hard_max=MAX_GLOBAL_WORKERS)
        self.max_active_files = max(1, int(max_active_files))
        self.quantum_bytes = max(1024, int(quantum_bytes))
        self.trace_store = trace_store
        self.completion_config = completion_config
        self.poll_new_files = poll_new_files

        self._tasks: list[FairFileTask] = []
        self._rr_cursor: int = 0
        self._completion_pools: dict[str, CompletionTimePool] = {}
        self._rr_pools: dict[str, MultipathPool] = {}
        self._provider_sems: dict[str, asyncio.Semaphore] = {}
        self._results: dict[str, dict[str, Any]] = {}
        self._max_observed_in_flight = 0
        self._max_observed_provider_in_flight: dict[str, int] = {}
        self._cur_in_flight = 0
        self._cur_provider_in_flight: dict[str, int] = {}

    @property
    def max_observed_in_flight(self) -> int:
        return self._max_observed_in_flight

    @property
    def max_observed_provider_in_flight(self) -> dict[str, int]:
        return dict(self._max_observed_provider_in_flight)

    def _pool_signature(self, routes: list[RouteDescriptor], policy: str) -> str:
        keys = ",".join(f"{r.route_key}@{id(r.adapter)}" for r in routes)
        return f"{policy}|{keys}"

    def _get_pools(self, task: FairFileTask) -> tuple[CompletionTimePool | None, MultipathPool]:
        sig = self._pool_signature(task.routes, task.policy)
        rr_pool = self._rr_pools.get(sig)
        if rr_pool is None:
            rr_pool = MultipathPool(task.routes, default_retry_delay=task.default_retry_delay)
            self._rr_pools[sig] = rr_pool
        ct_pool = self._completion_pools.get(sig)
        if task.policy != "rr" and ct_pool is None:
            cfg = (
                self.completion_config
                if self.completion_config is not None
                else CompletionTimeConfig.for_policy(task.policy, default_retry_delay=task.default_retry_delay)
            )
            ct_pool = CompletionTimePool(task.routes, config=cfg)
            self._completion_pools[sig] = ct_pool
        for r in task.routes:
            p = r.destination.provider
            if p not in self._provider_sems:
                self._provider_sems[p] = asyncio.Semaphore(MAX_PER_PROVIDER_WORKERS)
        return (ct_pool if task.policy != "rr" else None), rr_pool

    def add_file(self, task: FairFileTask) -> None:
        task.initialize()
        if not task.pending:
            task.finished_mono = time.perf_counter()
            task.status = "uploaded"
            if task.manifest is not None:
                task.manifest.state = TransferState.UPLOADED
                task.manifest.updated_at = utc_now_iso()
                save_manifest_atomic(task.manifest, task.manifest_path)
            snap = task.snapshot()
            self._results[task.file_id] = snap
            if task.on_complete:
                task.on_complete(snap)
            return
        self._tasks.append(task)

    def _finalize_task(self, task: FairFileTask, *, status: str, error: str | None = None) -> None:
        if task.status in ("uploaded", "paused", "cancelled", "failed"):
            return
        task.status = status
        task.error = error
        task.finished_mono = time.perf_counter()
        if task.manifest is not None:
            if status == "uploaded":
                task.manifest.state = TransferState.UPLOADED
            elif status == "paused":
                task.manifest.state = TransferState.PAUSED
            elif status == "cancelled":
                task.manifest.state = TransferState.CANCELLED
            else:
                task.manifest.state = TransferState.FAILED
            task.manifest.updated_at = utc_now_iso()
            save_manifest_atomic(task.manifest, task.manifest_path)
        snap = task.snapshot()
        self._results[task.file_id] = snap
        if task.on_complete:
            task.on_complete(snap)

    def _pop_next_runnable(self) -> tuple[FairFileTask | None, _FileChunkItem | None, float]:
        """Select the next runnable ``(task, item)`` using equal-weight byte-aware DRR."""
        now = time.perf_counter()
        active_tasks: list[FairFileTask] = []
        for t in list(self._tasks):
            if t.is_cancelled():
                if t.in_flight == 0:
                    self._finalize_task(t, status="paused" if t.is_paused() else "cancelled")
                    self._tasks.remove(t)
                continue
            if not t.pending and t.in_flight == 0:
                if t.status == "running":
                    self._finalize_task(t, status="uploaded")
                self._tasks.remove(t)
                continue
            active_tasks.append(t)

        if not active_tasks:
            return None, None, 0.0

        min_wait = float("inf")
        runnable: list[FairFileTask] = []
        for t in active_tasks:
            if not t.pending:
                continue
            head = t.pending[0]
            if head.ready_at_mono > now:
                # Check if any other item in this task is already runnable.
                ready_idx = next((idx for idx, it in enumerate(t.pending) if it.ready_at_mono <= now), None)
                if ready_idx is None:
                    min_wait = min(min_wait, min(it.ready_at_mono - now for it in t.pending))
                    continue
                t.pending.rotate(-ready_idx)
            runnable.append(t)

        if not runnable:
            return None, None, (0.05 if min_wait == float("inf") else min(0.25, max(0.01, min_wait)))

        # Up to 2 passes: first with existing/quantum deficit, second bumping quantum
        # so files with chunks larger than default quantum never stall.
        min_head = min(t.pending[0].size_bytes for t in runnable)
        bump = max(self.quantum_bytes, min_head)
        n = len(active_tasks)
        for pass_idx in range(2):
            for offset in range(n):
                idx = (self._rr_cursor + offset) % n
                t = active_tasks[idx]
                if t not in runnable or not t.pending:
                    continue
                if offset == 0 or pass_idx == 0:
                    if t.deficit_bytes < t.pending[0].size_bytes:
                        t.deficit_bytes += bump if pass_idx == 1 else self.quantum_bytes
                if t.deficit_bytes >= t.pending[0].size_bytes:
                    item = t.pending.popleft()
                    t.deficit_bytes -= item.size_bytes
                    t.in_flight += 1
                    self._rr_cursor = (idx + 1) % n
                    return t, item, 0.0
        # Fallback guarantee (should be unreachable after bump pass)
        t = runnable[0]
        item = t.pending.popleft()
        t.in_flight += 1
        return t, item, 0.0

    async def run(self, initial_files: list[FairFileTask] | None = None) -> dict[str, dict[str, Any]]:
        for f in initial_files or []:
            self.add_file(f)

        lock = asyncio.Lock()
        cond = asyncio.Condition(lock)
        stop_event = False
        pending_launches: dict[int, float] = {}

        async def _dispatch_one(task: FairFileTask, item: _FileChunkItem) -> None:
            nonlocal pending_launches
            assert task.manifest is not None and task._manifest_lock is not None
            ct_pool, rr_pool = self._get_pools(task)
            item.attempt += 1
            if item.attempt > task.max_attempts_per_chunk:
                async with cond:
                    task.in_flight = max(0, task.in_flight - 1)
                    self._finalize_task(
                        task,
                        status="failed",
                        error=f"Chunk {item.chunk_id} exceeded {task.max_attempts_per_chunk} attempts.",
                    )
                    cond.notify_all()
                return

            rec = task.chunk_by_id[item.chunk_id]
            cpath = task.chunks_dir / chunk_filename(item.chunk_id)
            data = cpath.read_bytes()
            chunk_sha = rec.sha256 or hashlib.sha256(data).hexdigest()

            state = None
            if item.pinned_route_key:
                pool_states = ct_pool.states if ct_pool is not None else rr_pool._states
                for s in pool_states:
                    if s.route.route_key == item.pinned_route_key and not s.disabled:
                        state = s
                        break
                if state is not None:
                    async with task._manifest_lock:
                        task.reserved_routes.setdefault(item.chunk_id, set()).add(state.route.route_key)
                        if task.strict_diverse:
                            task.reserved_providers.setdefault(item.chunk_id, set()).add(state.route.destination.provider.lower())
                else:
                    item.pinned_route_key = None
                    item.pinned_op_id = None

            if state is None:
                async with task._manifest_lock:
                    excl = item.exclude_routes | task.reserved_routes.get(item.chunk_id, set())
                    excl_provs = set(task.reserved_providers.get(item.chunk_id, set())) if task.strict_diverse else None
                if ct_pool is not None:
                    state, sleep_s, has_capable = await ct_pool.acquire_route(
                        item.size_bytes,
                        exclude_routes=excl,
                        exclude_providers=excl_provs,
                    )
                    if not has_capable:
                        async with cond:
                            task.in_flight = max(0, task.in_flight - 1)
                            self._finalize_task(
                                task,
                                status="failed",
                                error=f"No healthy/capable route remains for chunk {item.chunk_id}.",
                            )
                            cond.notify_all()
                        return
                    if state is None:
                        # Yield worker immediately so other runnable files can proceed.
                        item.attempt = max(0, item.attempt - 1)
                        item.cooldown_reason = "route_cooldown_wait"
                        item.ready_at_mono = time.perf_counter() + min(1.0, max(0.02, sleep_s))
                        async with cond:
                            task.in_flight = max(0, task.in_flight - 1)
                            task.pending.append(item)
                            cond.notify_all()
                        return
                else:
                    state = await rr_pool.acquire_static_rr(
                        item.chunk_id,
                        item.size_bytes,
                        exclude_routes=(excl if task.strict_diverse else None),
                        exclude_providers=excl_provs,
                    )
                async with task._manifest_lock:
                    task.reserved_routes.setdefault(item.chunk_id, set()).add(state.route.route_key)
                    if task.strict_diverse:
                        task.reserved_providers.setdefault(item.chunk_id, set()).add(state.route.destination.provider.lower())

            op_id = item.pinned_op_id or compute_upload_operation_id(
                transfer_id=task.transfer_id,
                chunk_id=item.chunk_id,
                replica_index=item.replica_index,
                destination_key=state.route.route_key,
                sha256=chunk_sha,
                size_bytes=len(data),
            )
            attempt_id = new_attempt_id()
            qwait_ms = max(0.0, (time.perf_counter() - item.enqueued_mono) * 1000.0)
            req_retry_reason = item.retry_reason
            req_cd_reason = item.cooldown_reason
            item.retry_reason = None
            item.cooldown_reason = None

            prov = state.route.destination.provider
            call_start = time.perf_counter()
            dispatch_ts = time.time()
            try:
                async with self._provider_sems[prov]:
                    async with lock:
                        self._cur_in_flight += 1
                        self._max_observed_in_flight = max(self._max_observed_in_flight, self._cur_in_flight)
                        cur_p = self._cur_provider_in_flight.get(prov, 0) + 1
                        self._cur_provider_in_flight[prov] = cur_p
                        self._max_observed_provider_in_flight[prov] = max(
                            self._max_observed_provider_in_flight.get(prov, 0), cur_p
                        )
                    try:
                        result = await _invoke_with_supported_kwargs(
                            state.route.adapter.upload,
                            state.route.destination,
                            item.chunk_id,
                            data,
                            required_kwargs={
                                "filename": chunk_filename(item.chunk_id),
                                "transfer_id": task.transfer_id,
                            },
                            optional_kwargs={
                                "operation_id": op_id,
                                "trace_id": item.trace_id,
                                "attempt_id": attempt_id,
                                "replica_index": item.replica_index,
                                "content_sha256": chunk_sha,
                            },
                        )
                    finally:
                        async with lock:
                            self._cur_in_flight = max(0, self._cur_in_flight - 1)
                            self._cur_provider_in_flight[prov] = max(0, self._cur_provider_in_flight.get(prov, 1) - 1)
            except Exception as exc:
                result = ProviderResult(
                    ProviderOperation.UPLOAD,
                    state.route.destination,
                    False,
                    dispatch_ts,
                    time.time(),
                    (time.perf_counter() - call_start) * 1000.0,
                    error=ProviderError(ProviderErrorCode.NETWORK_ERROR, redact_secrets(f"{type(exc).__name__}: {exc}"), True),
                    operation_id=op_id,
                    uncertain=True,
                    trace_id=item.trace_id,
                    attempt_id=attempt_id,
                )
            call_elapsed = time.perf_counter() - call_start

            if (not result.ok) and _is_uncertain_upload_result(result) and hasattr(state.route.adapter, "reconcile_upload"):
                try:
                    rec_res = await state.route.adapter.reconcile_upload(
                        state.route.destination,
                        item.chunk_id,
                        size_bytes=len(data),
                        sha256=chunk_sha,
                        transfer_id=task.transfer_id,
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

            if self.trace_store is not None:
                self.trace_store.record(
                    AttemptTraceRecord(
                        trace_id=item.trace_id,
                        attempt_id=attempt_id,
                        operation_id=op_id,
                        transfer_id=task.transfer_id,
                        chunk_id=item.chunk_id,
                        operation="upload",
                        provider=prov,
                        destination_alias=state.route.destination.alias,
                        transport_path=_transport_path_for(state.route.adapter),
                        attempt_number=item.attempt,
                        outcome=_trace_outcome(result),
                        bytes_transferred=len(data) if result.ok else 0,
                        status_code=result.status_code,
                        retry_reason=req_retry_reason,
                        cooldown_reason=req_cd_reason or ("rate_limit_backoff" if result.is_rate_limited else None),
                        retry_after_s=result.retry_after,
                        queue_wait_ms=qwait_ms,
                        client_duration_ms=call_elapsed * 1000.0,
                        relay_duration_ms=result.relay_duration_ms,
                        upstream_duration_ms=result.upstream_duration_ms,
                    )
                )

            if ct_pool is not None:
                await ct_pool.record_outcome(state, result, chunk_bytes=len(data), elapsed_s=call_elapsed)
            else:
                await rr_pool.record_outcome(state, result)

            task.total_attempts += 1
            if item.attempt > 1:
                task.retry_count += 1
            if result.is_rate_limited:
                task.rate_limited += 1

            requeue = False
            fatal_err: str | None = None
            if result.ok and result.value is not None:
                async with task._manifest_lock:
                    existing_keys = {(r.provider, r.destination_alias, r.remote_id) for r in rec.remote_refs}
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
                    prov_ok = (not task.strict_diverse) or (ref.provider.lower() not in existing_provs_now)
                    if key not in existing_keys and op_key not in existing_op_keys and prov_ok and len(rec.remote_refs) < task.effective_rf:
                        rec.remote_refs.append(ref)
                        task.completed_refs += 1
                        task.bytes_uploaded += len(data)
                        rk = state.route.route_key
                        task.per_destination_chunks[rk] = task.per_destination_chunks.get(rk, 0) + 1
                        task.per_destination_bytes[rk] = task.per_destination_bytes.get(rk, 0) + len(data)
                        if task.first_progress_mono is None:
                            task.first_progress_mono = time.perf_counter()
                    if rec.uncertain_uploads:
                        rec.uncertain_uploads = [u for u in rec.uncertain_uploads if u.get("operation_id") != op_id]
                    rec.attempts += 1
                    rec.state = ChunkState.UPLOADED
                    rec.updated_at = utc_now_iso()
                    task.manifest.updated_at = utc_now_iso()
                    save_manifest_atomic(task.manifest, task.manifest_path)
                if task.on_progress:
                    task.on_progress(task.snapshot())
            elif result.error is not None and result.error.code == ProviderErrorCode.CONFLICT:
                fatal_err = f"Idempotency conflict on chunk {item.chunk_id}: {result.error.message}"
            else:
                if _is_uncertain_upload_result(result):
                    async with task._manifest_lock:
                        rec.attempts += 1
                        if not any(u.get("operation_id") == op_id for u in rec.uncertain_uploads):
                            rec.uncertain_uploads.append(
                                {
                                    "operation_id": op_id,
                                    "provider": prov,
                                    "destination_alias": state.route.destination.alias,
                                    "chunk_id": item.chunk_id,
                                    "replica_index": item.replica_index,
                                    "status": "uncertain",
                                    "error_code": result.error.code.value if result.error else "uncertain_write",
                                    "updated_at": utc_now_iso(),
                                }
                            )
                        save_manifest_atomic(task.manifest, task.manifest_path)
                    if _supports_idempotent_retry(state.route.adapter) and item.attempt < task.max_attempts_per_chunk:
                        item.pinned_route_key = state.route.route_key
                        item.pinned_op_id = op_id
                        item.retry_reason = "lost_ack_idempotent_replay"
                        delay_u = min(2.0, max(0.01, result.retry_after or task.default_retry_delay))
                        item.ready_at_mono = time.perf_counter() + delay_u
                        item.enqueued_mono = time.perf_counter()
                        requeue = True
                if not requeue:
                    fail_kind = classify_failure(result)
                    if fail_kind in ("temporary", "permanent_route", "permanent_payload"):
                        item.pinned_route_key = None
                        item.pinned_op_id = None
                        async with task._manifest_lock:
                            existing_done = {f"{r.provider}:{r.destination_alias}" for r in rec.remote_refs}
                            if state.route.route_key not in existing_done:
                                task.reserved_routes.get(item.chunk_id, set()).discard(state.route.route_key)
                            if task.strict_diverse:
                                existing_pd = {r.provider.lower() for r in rec.remote_refs}
                                if prov.lower() not in existing_pd:
                                    task.reserved_providers.get(item.chunk_id, set()).discard(prov.lower())
                        if fail_kind in ("permanent_route", "permanent_payload"):
                            item.exclude_routes.add(state.route.route_key)
                        item.retry_reason = (
                            "rate_limited_429"
                            if result.is_rate_limited
                            else (result.error.code.value if result.error else "retryable_error")
                        )
                        delay = min(2.0, max(0.01, result.retry_after or task.default_retry_delay))
                        item.ready_at_mono = time.perf_counter() + delay
                        item.enqueued_mono = time.perf_counter()
                        requeue = True
                    else:
                        fatal_err = result.error.message if result.error else "Non-retryable upload error."

            async with cond:
                task.in_flight = max(0, task.in_flight - 1)
                if fatal_err:
                    self._finalize_task(task, status="failed", error=redact_secrets(fatal_err))
                    if task in self._tasks:
                        self._tasks.remove(task)
                elif requeue and not task.is_cancelled():
                    task.pending.appendleft(item)
                elif task.is_cancelled() and task.in_flight == 0:
                    self._finalize_task(task, status="paused" if task.is_paused() else "cancelled")
                    if task in self._tasks:
                        self._tasks.remove(task)
                elif not task.pending and task.in_flight == 0 and task.status == "running":
                    self._finalize_task(task, status="uploaded")
                    if task in self._tasks:
                        self._tasks.remove(task)
                cond.notify_all()

        async def _worker() -> None:
            while True:
                task: FairFileTask | None = None
                item: _FileChunkItem | None = None
                sleep_s = 0.0
                async with cond:
                    if self.poll_new_files is not None and len(self._tasks) < self.max_active_files:
                        slots = self.max_active_files - len(self._tasks)
                        for nt in self.poll_new_files(slots):
                            self.add_file(nt)
                    task, item, sleep_s = self._pop_next_runnable()
                    if task is None and item is None:
                        if not self._tasks:
                            if self.poll_new_files is not None:
                                # One last poll before exiting worker pool
                                extra = self.poll_new_files(self.max_active_files)
                                if extra:
                                    for nt in extra:
                                        self.add_file(nt)
                                    continue
                            return
                        try:
                            await asyncio.wait_for(cond.wait(), timeout=max(0.01, sleep_s))
                        except TimeoutError:
                            pass
                        continue
                assert task is not None and item is not None
                await _dispatch_one(task, item)

        workers = [asyncio.create_task(_worker()) for _ in range(self.max_global_workers)]
        await asyncio.gather(*workers)
        return dict(self._results)
