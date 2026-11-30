"""Experiment runner for comparing Static Round-Robin vs. TAMS.

Safety Guard:
    By default, this script runs in **offline mocked mode** using an in-process
    ``httpx.MockTransport`` token-bucket simulator. It will NOT send any HTTP
    requests to real Discord webhooks unless ``--live`` is explicitly passed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path

import httpx

# Ensure `src/` is importable when running from the repository root.
_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from tams.baseline_rr import run_baseline_rr
from tams.chunker import create_chunk_queue
from tams.endpoints import EndpointConfig, OverlayEndpointAdapter, load_endpoints
from tams.tams_scheduler import run_tams
from tams.telemetry import TelemetryLogger


class SimulatedTokenBucketTransport(httpx.AsyncBaseTransport):
    """Offline token-bucket mock transport for safe Phase 2 local validation."""

    def __init__(
        self,
        endpoints: list[EndpointConfig],
        *,
        bucket_limit: int = 5,
        window_seconds: float = 0.25,
    ) -> None:
        self._endpoints = endpoints
        self._limit = bucket_limit
        self._window = window_seconds
        self._buckets: dict[str, dict[str, float | int]] = {}
        self.reset()

    def reset(self) -> None:
        """Reset all simulated token buckets to full quota for an isolated run."""
        now = time.monotonic()
        self._buckets = {
            ep.url: {"remaining": self._limit, "reset_at": now + self._window}
            for ep in self._endpoints
        }

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        bucket = self._buckets.get(url)
        if bucket is None:
            return httpx.Response(404, json={"message": "Unknown mock endpoint"})

        now = time.monotonic()
        if now >= float(bucket["reset_at"]):
            bucket["remaining"] = self._limit
            bucket["reset_at"] = now + self._window

        reset_after = max(0.01, float(bucket["reset_at"]) - now)
        remaining = int(bucket["remaining"])

        if remaining <= 0:
            return httpx.Response(
                429,
                headers={
                    "X-RateLimit-Limit": str(self._limit),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset-After": f"{reset_after:.3f}",
                    "Retry-After": f"{reset_after:.3f}",
                },
                json={"message": "Rate limited (mock)", "retry_after": round(reset_after, 3)},
            )

        bucket["remaining"] = remaining - 1
        return httpx.Response(
            204,
            headers={
                "X-RateLimit-Limit": str(self._limit),
                "X-RateLimit-Remaining": str(bucket["remaining"]),
                "X-RateLimit-Reset-After": f"{reset_after:.3f}",
            },
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run TAMS vs. Static Round-Robin overlay transfer experiments."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config.json"),
        help="Path to local webhook config JSON (default: config.json).",
    )
    parser.add_argument(
        "--scheduler",
        choices=["baseline_rr", "tams", "both"],
        default="both",
        help="Which scheduler(s) to run (default: both).",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=1,
        help="Number of transfer runs per scheduler (default: 1).",
    )
    parser.add_argument(
        "--payload-mb",
        type=float,
        default=1.0,
        help="Payload size in MB per run (default: 1.0 MB for Phase 2).",
    )
    parser.add_argument(
        "--chunk-kb",
        type=int,
        default=512,
        help="Chunk size in KB (default: 512 KB).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=6,
        help="Number of concurrent async workers (default: 6).",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=0.0,
        help="Cooldown seconds between runs so token buckets reset (default: 0.0).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("."),
        help="Directory for telemetry.db and results_*.csv (default: current dir).",
    )
    parser.add_argument(
        "--random-payload",
        action="store_true",
        help="Use os.urandom instead of deterministic bytes.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Enable LIVE HTTP requests to Discord webhooks (Phase 3 only).",
    )
    return parser.parse_args(argv)


async def run_suite(args: argparse.Namespace) -> None:
    if args.runs <= 0:
        raise ValueError(f"--runs must be positive, got {args.runs}")
    if args.payload_mb <= 0:
        raise ValueError(f"--payload-mb must be positive, got {args.payload_mb}")
    if args.chunk_kb <= 0:
        raise ValueError(f"--chunk-kb must be positive, got {args.chunk_kb}")

    endpoints = load_endpoints(args.config)
    total_bytes = int(args.payload_mb * 1024 * 1024)
    chunk_bytes = args.chunk_kb * 1024
    deterministic = not args.random_payload

    args.output_dir.mkdir(parents=True, exist_ok=True)
    db_path = args.output_dir / "telemetry.db"

    mode_label = "LIVE DISCORD WEBHOOKS" if args.live else "OFFLINE MOCKED TRANSPORT"
    print(f"[MODE] {mode_label} | endpoints={len(endpoints)} | runs={args.runs}")

    transport: SimulatedTokenBucketTransport | None = None
    client: httpx.AsyncClient
    if args.live:
        client = httpx.AsyncClient(timeout=30.0)
    else:
        transport = SimulatedTokenBucketTransport(endpoints)
        client = httpx.AsyncClient(transport=transport, timeout=30.0)

    schedulers = (
        ["baseline_rr", "tams"] if args.scheduler == "both" else [args.scheduler]
    )

    async with client:
        async with OverlayEndpointAdapter(endpoints, client=client) as adapter:
            with TelemetryLogger(db_path) as telemetry:
                for sched in schedulers:
                    for run_idx in range(1, args.runs + 1):
                        if transport is not None:
                            transport.reset()
                        run_id = f"{sched}-{run_idx:03d}"
                        queue = create_chunk_queue(
                            total_bytes,
                            chunk_bytes,
                            deterministic=deterministic,
                            seed=42 + run_idx,
                        )
                        if sched == "baseline_rr":
                            summary = await run_baseline_rr(
                                run_id,
                                queue,
                                adapter,
                                telemetry,
                                num_workers=args.workers,
                            )
                        else:
                            summary = await run_tams(
                                run_id,
                                queue,
                                adapter,
                                telemetry,
                                num_workers=args.workers,
                            )

                        print(
                            f"[{sched}] {run_id}: chunks={summary.completed_chunks}/{summary.total_chunks}, "
                            f"attempts={summary.total_attempts}, 429s={summary.rate_limited_attempts}, "
                            f"time={summary.elapsed_seconds:.3f}s, goodput={summary.goodput_mbps:.2f} Mbps, "
                            f"penalty={summary.penalty_rate_pct:.1f}%"
                        )

                        if args.cooldown > 0 and (
                            run_idx < args.runs or sched != schedulers[-1]
                        ):
                            await asyncio.sleep(args.cooldown)

                if "baseline_rr" in schedulers:
                    rr_csv = telemetry.export_csv(
                        args.output_dir / "results_rr.csv", scheduler="baseline_rr"
                    )
                    print(f"[EXPORT] {rr_csv}")
                if "tams" in schedulers:
                    tams_csv = telemetry.export_csv(
                        args.output_dir / "results_tams.csv", scheduler="tams"
                    )
                    print(f"[EXPORT] {tams_csv}")


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    asyncio.run(run_suite(args))


if __name__ == "__main__":
    main()
