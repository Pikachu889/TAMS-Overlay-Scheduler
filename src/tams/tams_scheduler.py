"""Token-Aware Multipath Scheduler (TAMS) for rate-limited L7 overlay networks.

Queue & Concurrency Design:
    - ``asyncio.Queue`` does not expose a native ``put_front`` operation. To
      support deterministic front-of-queue requeuing on HTTP 429 backpressure,
      ``DispatchDeque`` wraps a ``collections.deque`` guarded by an
      ``asyncio.Condition`` and tracks ``in_flight`` items so workers never exit
      while another worker may still requeue a blocked chunk.
    - Shared per-endpoint virtual token bucket state (``EndpointState``) is
      protected by an ``asyncio.Lock``. Note that ``asyncio.Lock`` coordinates
      coroutines on a single event loop and is **not** an OS-thread lock.
    - Missing or malformed rate-limit headers are never coerced into a fake
      "safe" token count; unknown quotas are represented explicitly as ``None``
      and ranked strictly below endpoints with known positive remaining tokens.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass

from tams.chunker import Chunk, create_chunk_queue
from tams.endpoints import EndpointConfig, OverlayEndpointAdapter, UploadResult
from tams.telemetry import TelemetryLogger


@dataclass(slots=True)
class QueuedChunk:
    """Work item tracked in ``DispatchDeque``."""

    chunk_id: int
    data: bytes
    attempt: int = 0
    last_429_mono: float | None = None


class DispatchDeque:
    """Asyncio-safe double-ended queue supporting front-of-queue requeuing."""

    def __init__(self, initial_chunks: list[Chunk]) -> None:
        self._items: deque[QueuedChunk] = deque(
            QueuedChunk(chunk_id=cid, data=data) for cid, data in initial_chunks
        )
        self._in_flight: int = 0
        self._cond = asyncio.Condition()

    @classmethod
    def from_asyncio_queue(cls, queue: asyncio.Queue[Chunk]) -> DispatchDeque:
        """Drain an ``asyncio.Queue[Chunk]`` into a ``DispatchDeque``."""
        items: list[Chunk] = []
        while True:
            try:
                chunk = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            items.append(chunk)
            queue.task_done()
        return cls(items)

    @property
    def initial_size(self) -> int:
        return len(self._items)

    async def get(self) -> QueuedChunk | None:
        """Pop the next chunk from the front, or return None when all work is done."""
        async with self._cond:
            while not self._items and self._in_flight > 0:
                await self._cond.wait()
            if not self._items and self._in_flight == 0:
                return None
            item = self._items.popleft()
            self._in_flight += 1
            return item

    async def requeue_front(self, item: QueuedChunk) -> None:
        """Return an unacknowledged chunk to the front of the dispatch queue."""
        async with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._items.appendleft(item)
            self._cond.notify_all()

    async def mark_done(self) -> None:
        """Mark an in-flight chunk as permanently finished."""
        async with self._cond:
            self._in_flight = max(0, self._in_flight - 1)
            self._cond.notify_all()


@dataclass(slots=True)
class EndpointState:
    """Virtual token bucket state for a single overlay endpoint."""

    endpoint: EndpointConfig
    index: int
    limit: int | None = None
    remaining_tokens: int | None = None
    reset_at_mono: float | None = None
    dormant_until_mono: float = 0.0
    in_flight: int = 0
    header_status: str = "uninitialized"


class EndpointPool:
    """Coordinates predictive endpoint selection and backpressure state updates."""

    def __init__(
        self,
        endpoints: list[EndpointConfig],
        *,
        default_retry_delay: float = 1.0,
        transient_backoff_s: float = 0.5,
    ) -> None:
        self._states = [
            EndpointState(endpoint=ep, index=idx) for idx, ep in enumerate(endpoints)
        ]
        # Event-loop coroutine lock (not an OS-thread lock).
        self._lock = asyncio.Lock()
        self._default_retry_delay = default_retry_delay
        self._transient_backoff_s = transient_backoff_s

    async def acquire_endpoint(self) -> tuple[EndpointState | None, float]:
        """Select the best non-dormant endpoint, or return (None, sleep_seconds)."""
        async with self._lock:
            now = time.monotonic()
            eligible_known: list[EndpointState] = []
            eligible_unknown: list[EndpointState] = []
            next_wake_mono: float | None = None

            for state in self._states:
                # Refresh local estimate only if we know both reset time and limit.
                if (
                    state.reset_at_mono is not None
                    and now >= state.reset_at_mono
                    and state.dormant_until_mono <= now
                ):
                    state.remaining_tokens = state.limit
                    state.reset_at_mono = None

                if now < state.dormant_until_mono:
                    if next_wake_mono is None or state.dormant_until_mono < next_wake_mono:
                        next_wake_mono = state.dormant_until_mono
                    continue

                if state.remaining_tokens is not None:
                    if state.remaining_tokens > 0:
                        eligible_known.append(state)
                    else:
                        # Quota is known to be 0; wait for reset_at_mono if known.
                        wake = state.reset_at_mono or (now + self._default_retry_delay)
                        if next_wake_mono is None or wake < next_wake_mono:
                            next_wake_mono = wake
                else:
                    eligible_unknown.append(state)

            chosen: EndpointState | None = None
            if eligible_known:
                # Predictive dispatch: pick endpoint furthest from quota exhaustion.
                chosen = max(
                    eligible_known,
                    key=lambda s: (s.remaining_tokens or 0, -s.in_flight, -s.index),
                )
            elif eligible_unknown:
                # Probe unknown-quota endpoints conservatively (fewest in-flight).
                chosen = min(eligible_unknown, key=lambda s: (s.in_flight, s.index))

            if chosen is not None:
                chosen.in_flight += 1
                if chosen.remaining_tokens is not None:
                    chosen.remaining_tokens = max(0, chosen.remaining_tokens - 1)
                return chosen, 0.0

            sleep_s = max(0.01, (next_wake_mono - now)) if next_wake_mono is not None else 0.1
            return None, sleep_s

    async def record_result(self, state: EndpointState, result: UploadResult) -> None:
        """Update virtual token bucket state from HTTP response headers."""
        async with self._lock:
            now = time.monotonic()
            state.in_flight = max(0, state.in_flight - 1)

            if result.ratelimit_limit is not None:
                state.limit = result.ratelimit_limit

            if result.ratelimit_reset_after is not None and result.ratelimit_reset_after >= 0:
                state.reset_at_mono = now + result.ratelimit_reset_after

            if result.is_rate_limited:
                delay = (
                    result.retry_after
                    if result.retry_after is not None and result.retry_after > 0
                    else (
                        result.ratelimit_reset_after
                        if result.ratelimit_reset_after is not None
                        and result.ratelimit_reset_after > 0
                        else self._default_retry_delay
                    )
                )
                state.dormant_until_mono = max(state.dormant_until_mono, now + delay)
                state.remaining_tokens = 0
                state.header_status = "dormant_429"
                return

            if result.is_success:
                if result.ratelimit_remaining is not None:
                    state.remaining_tokens = max(0, result.ratelimit_remaining)
                    state.header_status = "known"
                    if state.remaining_tokens == 0 and state.reset_at_mono is not None:
                        state.dormant_until_mono = max(
                            state.dormant_until_mono, state.reset_at_mono
                        )
                else:
                    # Explicit unknown state when headers are missing/malformed.
                    state.remaining_tokens = None
                    state.header_status = "unknown_missing_headers"
                return

            # Transport failure or 5xx: quota state is unknown; back off briefly.
            state.remaining_tokens = None
            state.header_status = "unknown_error"
            state.dormant_until_mono = max(
                state.dormant_until_mono, now + self._transient_backoff_s
            )


@dataclass(frozen=True, slots=True)
class TamsRunSummary:
    """Aggregate metrics for a single TAMS run."""

    run_id: str
    scheduler: str
    total_chunks: int
    completed_chunks: int
    total_attempts: int
    rate_limited_attempts: int
    failed_attempts: int
    rerouted_chunks: int
    avg_reroute_latency_ms: float | None
    total_bytes_acked: int
    elapsed_seconds: float
    goodput_mbps: float
    penalty_rate_pct: float


async def run_tams(
    run_id: str,
    queue: asyncio.Queue[Chunk],
    adapter: OverlayEndpointAdapter,
    telemetry: TelemetryLogger | None = None,
    *,
    num_workers: int = 6,
    max_attempts_per_chunk: int = 30,
    default_retry_delay: float = 1.0,
) -> TamsRunSummary:
    """Execute Token-Aware Multipath Scheduling over ``adapter.endpoints``."""
    if num_workers <= 0:
        raise ValueError(f"num_workers must be positive, got {num_workers}")

    dispatch_queue = DispatchDeque.from_asyncio_queue(queue)
    total_chunks = dispatch_queue.initial_size
    pool = EndpointPool(adapter.endpoints, default_retry_delay=default_retry_delay)

    completed_chunks = 0
    total_attempts = 0
    rate_limited_attempts = 0
    failed_attempts = 0
    rerouted_chunks = 0
    reroute_latencies_ms: list[float] = []
    total_bytes_acked = 0
    stats_lock = asyncio.Lock()

    async def worker() -> None:
        nonlocal completed_chunks, total_attempts, rate_limited_attempts
        nonlocal failed_attempts, rerouted_chunks, total_bytes_acked

        while True:
            item = await dispatch_queue.get()
            if item is None:
                return

            item.attempt += 1
            if item.attempt > max_attempts_per_chunk:
                await dispatch_queue.mark_done()
                raise RuntimeError(
                    f"Chunk {item.chunk_id} exceeded {max_attempts_per_chunk} attempts"
                )

            # Wait until an endpoint is eligible (non-dormant with available/unknown quota).
            state: EndpointState | None = None
            while state is None:
                state, sleep_s = await pool.acquire_endpoint()
                if state is None:
                    await asyncio.sleep(sleep_s)

            reroute_latency_ms: float | None = None
            if item.last_429_mono is not None:
                reroute_latency_ms = (time.perf_counter() - item.last_429_mono) * 1000.0
                item.last_429_mono = None

            result = await adapter.upload_chunk(state.endpoint, item.chunk_id, item.data)
            await pool.record_result(state, result)

            async with stats_lock:
                total_attempts += 1
                if reroute_latency_ms is not None:
                    rerouted_chunks += 1
                    reroute_latencies_ms.append(reroute_latency_ms)

                if result.is_rate_limited:
                    rate_limited_attempts += 1
                elif not result.is_success:
                    failed_attempts += 1

                if telemetry is not None:
                    telemetry.log_attempt(
                        run_id,
                        "tams",
                        result,
                        reroute_latency_ms=reroute_latency_ms,
                        commit=False,
                    )

            if result.is_success:
                async with stats_lock:
                    completed_chunks += 1
                    total_bytes_acked += len(item.data)
                await dispatch_queue.mark_done()
            elif result.is_rate_limited or result.status_code == 0 or result.status_code >= 500:
                if result.is_rate_limited:
                    item.last_429_mono = time.perf_counter()
                await dispatch_queue.requeue_front(item)
            else:
                await dispatch_queue.mark_done()
                raise RuntimeError(
                    f"Chunk {item.chunk_id} failed with non-retryable HTTP {result.status_code}"
                )

    start_mono = time.perf_counter()
    workers = [
        asyncio.create_task(worker())
        for _ in range(min(num_workers, max(1, total_chunks)))
    ]
    await asyncio.gather(*workers)
    elapsed_seconds = time.perf_counter() - start_mono

    if telemetry is not None:
        telemetry._conn.commit()

    goodput_mbps = (
        (total_bytes_acked * 8.0) / (elapsed_seconds * 1_000_000.0)
        if elapsed_seconds > 0
        else 0.0
    )
    penalty_rate_pct = (
        (rate_limited_attempts / total_attempts) * 100.0
        if total_attempts > 0
        else 0.0
    )
    avg_reroute = (
        sum(reroute_latencies_ms) / len(reroute_latencies_ms)
        if reroute_latencies_ms
        else None
    )

    return TamsRunSummary(
        run_id=run_id,
        scheduler="tams",
        total_chunks=total_chunks,
        completed_chunks=completed_chunks,
        total_attempts=total_attempts,
        rate_limited_attempts=rate_limited_attempts,
        failed_attempts=failed_attempts,
        rerouted_chunks=rerouted_chunks,
        avg_reroute_latency_ms=avg_reroute,
        total_bytes_acked=total_bytes_acked,
        elapsed_seconds=elapsed_seconds,
        goodput_mbps=goodput_mbps,
        penalty_rate_pct=penalty_rate_pct,
    )


async def _run_local_verification() -> None:
    """Verify predictive dispatch, 429 backpressure rerouting, and missing-header handling."""
    import tempfile
    from pathlib import Path
    import httpx

    endpoints = [
        EndpointConfig("endpoint-1", "https://example.invalid/wh/1"),
        EndpointConfig("endpoint-2", "https://example.invalid/wh/2"),
        EndpointConfig("endpoint-3", "https://example.invalid/wh/3"),
    ]

    # endpoint-1 immediately 429s with a long 2.0s Retry-After.
    # endpoint-2 returns 204 with explicit rate-limit headers.
    # endpoint-3 returns 204 with MISSING rate-limit headers (must stay unknown=None).
    ep2_remaining = 10

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ep2_remaining
        path = request.url.path
        if path == "/wh/1":
            return httpx.Response(
                429,
                headers={
                    "X-RateLimit-Limit": "5",
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset-After": "2.0",
                    "Retry-After": "2.0",
                },
                json={"retry_after": 2.0},
            )
        if path == "/wh/2":
            ep2_remaining = max(0, ep2_remaining - 1)
            return httpx.Response(
                204,
                headers={
                    "X-RateLimit-Limit": "10",
                    "X-RateLimit-Remaining": str(ep2_remaining),
                    "X-RateLimit-Reset-After": "2.0",
                },
            )
        # endpoint-3 omits X-RateLimit-* headers
        return httpx.Response(204)

    total_bytes = 96 * 1024
    chunk_size = 16 * 1024  # 6 chunks
    queue = create_chunk_queue(total_bytes, chunk_size, deterministic=True)

    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "telemetry.db"
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            async with OverlayEndpointAdapter(endpoints, client=client) as adapter:
                with TelemetryLogger(db_path) as telemetry:
                    summary = await run_tams(
                        "mock-tams-001",
                        queue,
                        adapter,
                        telemetry,
                        num_workers=3,
                    )
                    events = telemetry.fetch_events(run_id="mock-tams-001")

        assert summary.completed_chunks == 6
        assert summary.total_bytes_acked == total_bytes
        # TAMS should reroute away from endpoint-1 instead of sleeping 2.0s!
        assert summary.elapsed_seconds < 1.0
        assert summary.rerouted_chunks >= 1
        assert summary.avg_reroute_latency_ms is not None
        assert any(ev["reroute_latency_ms"] is not None for ev in events)

    print(
        f"[PASS] tams_scheduler.py: chunks={summary.completed_chunks}/{summary.total_chunks}, "
        f"attempts={summary.total_attempts}, 429s={summary.rate_limited_attempts}, "
        f"rerouted={summary.rerouted_chunks}, elapsed={summary.elapsed_seconds:.3f}s"
    )


if __name__ == "__main__":
    asyncio.run(_run_local_verification())
