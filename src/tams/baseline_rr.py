"""Static Round-Robin baseline scheduler (application-blind, HoL-blocking)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from tams.chunker import Chunk, create_chunk_queue
from tams.endpoints import EndpointConfig, OverlayEndpointAdapter
from tams.telemetry import TelemetryLogger


@dataclass(frozen=True, slots=True)
class BaselineRunSummary:
    """Aggregate metrics for a single static Round-Robin run."""

    run_id: str
    scheduler: str
    total_chunks: int
    completed_chunks: int
    total_attempts: int
    rate_limited_attempts: int
    failed_attempts: int
    total_bytes_acked: int
    elapsed_seconds: float
    total_wait_seconds: float
    goodput_mbps: float
    penalty_rate_pct: float


async def run_baseline_rr(
    run_id: str,
    queue: asyncio.Queue[Chunk],
    adapter: OverlayEndpointAdapter,
    telemetry: TelemetryLogger | None = None,
    *,
    num_workers: int = 6,
    max_retries_per_chunk: int = 25,
    default_retry_delay: float = 1.0,
) -> BaselineRunSummary:
    """Execute a static Round-Robin transfer over ``adapter.endpoints``.

    Each chunk is statically mapped to ``endpoints[chunk_id % len(endpoints)]``.
    Rate-limit headers (``X-RateLimit-*``) are ignored. When an endpoint returns
    HTTP 429, the worker retains its chunk and sleeps for ``retry_after``
    seconds before retrying the same endpoint, reproducing Head-of-Line blocking.
    """
    if num_workers <= 0:
        raise ValueError(f"num_workers must be positive, got {num_workers}")

    endpoints = adapter.endpoints
    total_chunks = queue.qsize()

    completed_chunks = 0
    total_attempts = 0
    rate_limited_attempts = 0
    failed_attempts = 0
    total_bytes_acked = 0
    total_wait_seconds = 0.0
    stats_lock = asyncio.Lock()

    async def worker() -> None:
        nonlocal completed_chunks, total_attempts, rate_limited_attempts
        nonlocal failed_attempts, total_bytes_acked, total_wait_seconds

        while True:
            try:
                chunk_id, data = queue.get_nowait()
            except asyncio.QueueEmpty:
                return

            endpoint = endpoints[chunk_id % len(endpoints)]
            delivered = False

            try:
                for attempt in range(1, max_retries_per_chunk + 1):
                    result = await adapter.upload_chunk(endpoint, chunk_id, data)

                    async with stats_lock:
                        total_attempts += 1
                        if result.is_rate_limited:
                            rate_limited_attempts += 1
                        elif not result.is_success:
                            failed_attempts += 1

                        if telemetry is not None:
                            telemetry.log_attempt(
                                run_id,
                                "baseline_rr",
                                result,
                                commit=False,
                            )

                    if result.is_success:
                        async with stats_lock:
                            completed_chunks += 1
                            total_bytes_acked += len(data)
                        delivered = True
                        break

                    if result.is_rate_limited:
                        wait_s = (
                            result.retry_after
                            if result.retry_after is not None and result.retry_after > 0
                            else default_retry_delay
                        )
                        async with stats_lock:
                            total_wait_seconds += wait_s
                        # Retain the chunk on this worker and sleep (HoL blocking).
                        await asyncio.sleep(wait_s)
                        continue

                    if result.status_code == 0 or result.status_code >= 500:
                        wait_s = min(default_retry_delay * attempt, 5.0)
                        async with stats_lock:
                            total_wait_seconds += wait_s
                        await asyncio.sleep(wait_s)
                        continue

                    # Non-retryable 4xx error
                    break

                if not delivered:
                    raise RuntimeError(
                        f"Chunk {chunk_id} failed on {endpoint.endpoint_id} "
                        f"after {max_retries_per_chunk} attempts"
                    )
            finally:
                queue.task_done()

    start_mono = time.perf_counter()
    workers = [asyncio.create_task(worker()) for _ in range(min(num_workers, max(1, total_chunks)))]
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

    return BaselineRunSummary(
        run_id=run_id,
        scheduler="baseline_rr",
        total_chunks=total_chunks,
        completed_chunks=completed_chunks,
        total_attempts=total_attempts,
        rate_limited_attempts=rate_limited_attempts,
        failed_attempts=failed_attempts,
        total_bytes_acked=total_bytes_acked,
        elapsed_seconds=elapsed_seconds,
        total_wait_seconds=total_wait_seconds,
        goodput_mbps=goodput_mbps,
        penalty_rate_pct=penalty_rate_pct,
    )


async def _run_local_verification() -> None:
    """Verify static RR assignment, 429 wait/retry, and telemetry logging with mocks."""
    import tempfile
    from pathlib import Path
    import httpx

    endpoints = [
        EndpointConfig("endpoint-1", "https://example.invalid/wh/1"),
        EndpointConfig("endpoint-2", "https://example.invalid/wh/2"),
        EndpointConfig("endpoint-3", "https://example.invalid/wh/3"),
    ]

    # Simulate endpoint-1 returning 429 on first hit per chunk, then 204.
    seen_hits: dict[str, int] = {"/wh/1": 0, "/wh/2": 0, "/wh/3": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen_hits[path] += 1
        if path == "/wh/1" and seen_hits[path] % 2 == 1:
            return httpx.Response(
                429,
                headers={
                    "X-RateLimit-Limit": "5",
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset-After": "0.05",
                    "Retry-After": "0.05",
                },
                json={"retry_after": 0.05},
            )
        return httpx.Response(
            204,
            headers={
                "X-RateLimit-Limit": "5",
                "X-RateLimit-Remaining": "4",
                "X-RateLimit-Reset-After": "1.0",
            },
        )

    total_bytes = 64 * 1024
    chunk_size = 16 * 1024  # 4 chunks: IDs 0, 1, 2, 3 -> endpoints 1, 2, 3, 1
    queue = create_chunk_queue(total_bytes, chunk_size, deterministic=True)

    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = Path(tmp_dir) / "telemetry.db"
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            async with OverlayEndpointAdapter(endpoints, client=client) as adapter:
                with TelemetryLogger(db_path) as telemetry:
                    summary = await run_baseline_rr(
                        "mock-rr-001",
                        queue,
                        adapter,
                        telemetry,
                        num_workers=3,
                    )
                    events = telemetry.fetch_events(run_id="mock-rr-001")

        assert summary.completed_chunks == 4
        assert summary.total_bytes_acked == total_bytes
        assert summary.rate_limited_attempts == 2  # chunk 0 and chunk 3 on endpoint-1
        assert summary.total_attempts == 6  # 4 successes + 2 retries
        assert summary.total_wait_seconds >= 0.099
        assert len(events) == 6
        # Verify strict modulo assignment even after 429
        for ev in events:
            expected_ep = f"endpoint-{(ev['chunk_id'] % 3) + 1}"
            assert ev["endpoint_id"] == expected_ep

    print(
        f"[PASS] baseline_rr.py: chunks={summary.completed_chunks}/{summary.total_chunks}, "
        f"attempts={summary.total_attempts}, 429s={summary.rate_limited_attempts}, "
        f"wait={summary.total_wait_seconds:.3f}s"
    )


if __name__ == "__main__":
    asyncio.run(_run_local_verification())
