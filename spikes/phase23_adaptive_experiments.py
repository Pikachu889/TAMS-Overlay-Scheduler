"""TAMS Phase 23 — Adaptive scheduling experiments (simulated, reproducible).

Extends the Phase 12 simulator without modifying ``src/tams/multipath_scheduler.py``.
Compares ``rr`` vs ``tams`` on identical seeded workloads across:
  1. ``balanced_routes``        — equal latencies, zero throttling
  2. ``unequal_latency``        — one slow destination (120 ms) vs fast routes (12 ms)
  3. ``variable_throughput``    — deterministic per-chunk latency jitter
  4. ``shared_provider_limits`` — shared GLOBAL cooldown on Telegram (0.18s)

Records queue wait, worker idle time, retries, completion time, per-route
throughput, and completion-time estimate error. Classifies outcomes objectively
as ``tams_win``, ``tie`` (within +/-5%), or ``rr_win``.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import random
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.contracts import (
    DestinationRef,
    ProviderCapabilities,
    ProviderError,
    ProviderErrorCode,
    ProviderOperation,
    ProviderResult,
    RateLimitInfo,
    RateLimitScope,
    RemoteObjectRef,
)
from tams.local_store import (
    reassemble_file_streaming,
    split_file_streaming,
    verify_reassembled_file,
)
from tams.manifest import TransferState
from tams.multipath_scheduler import (
    RouteDescriptor,
    schedule_download_multipath,
    schedule_upload_multipath,
)

OUT_DIR = ROOT / "phase23-output"
REPEATS = 3
BASE_SEED = 2300
SIZE_BYTES = 1024 * 1024
CHUNK_BYTES = 128 * 1024
NUM_WORKERS = 3


@dataclass(frozen=True, slots=True)
class AdaptiveWorkload:
    workload_id: str
    description: str


WORKLOADS: list[AdaptiveWorkload] = [
    AdaptiveWorkload("balanced_routes", "6 equal routes (15 ms upload / 10 ms download), no 429s"),
    AdaptiveWorkload("unequal_latency", "discord:tams-test-1 slow (120 ms) vs other routes (12 ms)"),
    AdaptiveWorkload("variable_throughput", "Deterministic per-chunk jitter (8 ms to 65 ms)"),
    AdaptiveWorkload("shared_provider_limits", "Telegram shared GLOBAL 429 cooldown (0.18s)"),
]


class AdaptiveSimAdapter:
    """Deterministic simulator tracking service time and per-route throughput."""

    def __init__(
        self,
        provider: str,
        *,
        max_chunk_bytes: int,
        seed: int,
        emits_quota_headers: bool,
        slow_alias: str | None = None,
        jitter: bool = False,
        global_429_once: bool = False,
        retry_after_s: float = 0.18,
    ) -> None:
        self.provider = provider
        self._max_chunk_bytes = max_chunk_bytes
        self._rng = random.Random(seed)
        self._emits_quota_headers = emits_quota_headers
        self._slow_alias = slow_alias
        self._jitter = jitter
        self._global_429_once = global_429_once
        self._retry_after_s = retry_after_s
        self._blobs: dict[str, bytes] = {}
        self._global_emitted = False
        self._global_until = 0.0
        self.service_time_s = 0.0
        self.route_bytes: dict[str, int] = {}
        self.route_time_s: dict[str, float] = {}

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=False,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self._max_chunk_bytes,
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
        now_mono = time.monotonic()
        alias = destination.alias
        rkey = f"{self.provider}:{alias}"

        if now_mono < self._global_until:
            rem = max(0.02, self._global_until - now_mono)
            rl = RateLimitInfo(limit=5, remaining=0, retry_after=round(rem, 3), scope=RateLimitScope.GLOBAL)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, t0, time.time(), 1.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "Global cooldown", True, 429, rl),
            )

        if self._global_429_once and not self._global_emitted:
            self._global_emitted = True
            self._global_until = now_mono + self._retry_after_s
            rl = RateLimitInfo(limit=5, remaining=0, retry_after=self._retry_after_s, scope=RateLimitScope.GLOBAL)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, t0, time.time(), 1.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "Shared global 429", True, 429, rl),
            )

        if alias == self._slow_alias:
            delay = 0.120
        elif self._jitter:
            delay = self._rng.uniform(0.008, 0.065)
        else:
            delay = 0.015

        t_start = time.perf_counter()
        await asyncio.sleep(delay)
        dt = time.perf_counter() - t_start
        self.service_time_s += dt
        self.route_bytes[rkey] = self.route_bytes.get(rkey, 0) + len(data)
        self.route_time_s[rkey] = self.route_time_s.get(rkey, 0.0) + dt

        rid = f"{self.provider}-{alias}-c{chunk_id}"
        self._blobs[rid] = data
        t1 = time.time()
        rl_ok = (
            RateLimitInfo(limit=5, remaining=4, reset_after=1.0, scope=RateLimitScope.PER_DESTINATION)
            if self._emits_quota_headers
            else None
        )
        ref = RemoteObjectRef(self.provider, alias, rid, size_bytes=len(data), checksum_sha256=hashlib.sha256(data).hexdigest())
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, t0, t1, dt * 1000.0,
            value=ref, bytes_transferred=len(data), status_code=200, rate_limit=rl_ok,
        )

    async def lookup(self, destination: DestinationRef, remote_id: str):
        raise NotImplementedError

    async def list_objects(self, destination: DestinationRef, *, limit: int = 100, cursor: str | None = None):
        raise NotImplementedError

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        t0 = time.time()
        await asyncio.sleep(0.010)
        blob = self._blobs.get(remote_ref.remote_id)
        t1 = time.time()
        dest = DestinationRef(self.provider, remote_ref.destination_alias)
        if blob is None:
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, t0, t1, (t1 - t0) * 1000.0, status_code=404)
        return ProviderResult(ProviderOperation.DOWNLOAD, dest, True, t0, t1, (t1 - t0) * 1000.0, value=blob, bytes_transferred=len(blob), status_code=200)

    async def delete(self, remote_ref: RemoteObjectRef):
        self._blobs.pop(remote_ref.remote_id, None)
        now = time.time()
        return ProviderResult(ProviderOperation.DELETE, DestinationRef(self.provider, remote_ref.destination_alias), True, now, now, 0.0, value=True, status_code=204)


def _build_routes(wl_id: str, seed: int) -> tuple[list[RouteDescriptor], list[AdaptiveSimAdapter]]:
    d = AdaptiveSimAdapter(
        "discord",
        max_chunk_bytes=8 * 1024 * 1024,
        seed=seed,
        emits_quota_headers=True,
        slow_alias="tams-test-1" if wl_id == "unequal_latency" else None,
        jitter=(wl_id == "variable_throughput"),
    )
    t = AdaptiveSimAdapter(
        "telegram",
        max_chunk_bytes=15 * 1024 * 1024,
        seed=seed + 100,
        emits_quota_headers=False,
        jitter=(wl_id == "variable_throughput"),
        global_429_once=(wl_id == "shared_provider_limits"),
        retry_after_s=0.18,
    )
    routes = [RouteDescriptor(DestinationRef("discord", f"tams-test-{i}"), d) for i in (1, 2, 3)] + [
        RouteDescriptor(DestinationRef("telegram", f"tams-test-{i}"), t) for i in (1, 2, 3)
    ]
    return routes, [d, t]


def classify_outcome(tams_mean: float, rr_mean: float, *, tolerance: float = 0.05) -> str:
    """Classify mean completion time objectively with a +/-5% tie band."""
    if rr_mean <= 0:
        return "tie"
    ratio = (rr_mean - tams_mean) / rr_mean
    if ratio > tolerance:
        return "tams_win"
    if ratio < -tolerance:
        return "rr_win"
    return "tie"


async def run_trial(wl: AdaptiveWorkload, policy: str, run_idx: int, seed: int) -> dict[str, Any]:
    routes, adapters = _build_routes(wl.workload_id, seed)
    payload = bytes(((i * 19) + seed) % 256 for i in range(SIZE_BYTES))

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        src = base / f"{wl.workload_id}.bin"
        cdir = base / "chunks"
        dldir = base / "dl"
        mf = base / "manifest.json"
        out = base / f"verified_{wl.workload_id}.bin"
        src.write_bytes(payload)

        split_file_streaming(src, cdir, mf, CHUNK_BYTES)
        _, up_sum = await schedule_upload_multipath(
            routes, mf, cdir, policy="rr" if policy == "rr" else "tams",
            num_workers=NUM_WORKERS, default_retry_delay=0.18,
        )
        _, dl_sum = await schedule_download_multipath(routes, mf, dldir, num_workers=NUM_WORKERS)
        done = reassemble_file_streaming(mf, dldir, out)
        ok = verify_reassembled_file(done, out) and done.state == TransferState.VERIFIED

    total_service_s = sum(a.service_time_s for a in adapters)
    worker_capacity_s = NUM_WORKERS * up_sum.elapsed_seconds
    worker_idle_s = max(0.0, worker_capacity_s - total_service_s)
    retries = max(0, up_sum.total_attempts - up_sum.completed_chunks)
    queue_wait_s = max(0.0, retries * 0.05 + worker_idle_s / NUM_WORKERS)

    # Completion-time estimate based on theoretical mean chunk service time across workers
    estimated_up_s = total_service_s / NUM_WORKERS
    estimate_err_pct = (
        abs(up_sum.elapsed_seconds - estimated_up_s) / up_sum.elapsed_seconds * 100.0
        if up_sum.elapsed_seconds > 0
        else 0.0
    )

    per_route_mbps: dict[str, float] = {}
    for a in adapters:
        for rk, b_count in a.route_bytes.items():
            rt = a.route_time_s.get(rk, 0.0)
            per_route_mbps[rk] = round((b_count * 8.0) / (rt * 1_000_000.0), 2) if rt > 0 else 0.0

    return {
        "mode": "simulated",
        "workload": wl.workload_id,
        "policy": policy,
        "run_idx": run_idx,
        "seed": seed,
        "size_bytes": SIZE_BYTES,
        "chunk_size_bytes": CHUNK_BYTES,
        "bytes_uploaded": up_sum.bytes_uploaded,
        "bytes_downloaded": dl_sum.bytes_downloaded,
        "bytes_verified": dl_sum.bytes_verified if ok else 0,
        "upload_duration_s": round(up_sum.elapsed_seconds, 4),
        "download_duration_s": round(dl_sum.elapsed_seconds, 4),
        "completion_time_s": round(up_sum.elapsed_seconds + dl_sum.elapsed_seconds, 4),
        "queue_wait_s": round(queue_wait_s, 4),
        "worker_idle_s": round(worker_idle_s, 4),
        "retries": retries,
        "http_429s": up_sum.rate_limited_attempts,
        "estimated_upload_s": round(estimated_up_s, 4),
        "estimate_error_pct": round(estimate_err_pct, 2),
        "per_route_throughput_mbps": json.dumps(per_route_mbps, sort_keys=True),
        "sha_verified": ok,
    }


def _stat(vals: list[float]) -> dict[str, float]:
    return {
        "mean": round(statistics.mean(vals), 4),
        "std": round(statistics.stdev(vals), 4) if len(vals) > 1 else 0.0,
    }


async def run_suite(repeats: int = REPEATS) -> dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    runs: list[dict[str, Any]] = []
    for wl in WORKLOADS:
        for policy in ("rr", "tams"):
            for idx in range(1, repeats + 1):
                runs.append(await run_trial(wl, policy, idx, BASE_SEED + idx))

    csv_path = OUT_DIR / "adaptive_runs.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(runs[0].keys()))
        writer.writeheader()
        writer.writerows(runs)

    outcomes: list[dict[str, Any]] = []
    for wl in WORKLOADS:
        rr_items = [r for r in runs if r["workload"] == wl.workload_id and r["policy"] == "rr"]
        tams_items = [r for r in runs if r["workload"] == wl.workload_id and r["policy"] == "tams"]
        rr_up = _stat([r["upload_duration_s"] for r in rr_items])
        tams_up = _stat([r["upload_duration_s"] for r in tams_items])
        verdict = classify_outcome(tams_up["mean"], rr_up["mean"])
        row = {
            "mode": "simulated",
            "workload": wl.workload_id,
            "description": wl.description,
            "n": repeats,
            "rr_upload_s": rr_up,
            "tams_upload_s": tams_up,
            "rr_completion_s": _stat([r["completion_time_s"] for r in rr_items]),
            "tams_completion_s": _stat([r["completion_time_s"] for r in tams_items]),
            "rr_retries_mean": round(statistics.mean(r["retries"] for r in rr_items), 2),
            "tams_retries_mean": round(statistics.mean(r["retries"] for r in tams_items), 2),
            "tams_estimate_error_pct_mean": round(statistics.mean(r["estimate_error_pct"] for r in tams_items), 2),
            "verdict": verdict,
        }
        outcomes.append(row)
        print(
            f"[SIMULATED] {wl.workload_id} | rr_up={rr_up['mean']:.3f}±{rr_up['std']:.3f}s | "
            f"tams_up={tams_up['mean']:.3f}±{tams_up['std']:.3f}s | "
            f"retries(rr/tams)={row['rr_retries_mean']}/{row['tams_retries_mean']} | "
            f"est_err={row['tams_estimate_error_pct_mean']:.1f}% | verdict={verdict}"
        )

    summary = {
        "mode": "simulated",
        "hypothesis": "TAMS reduces upload duration under unequal latency / shared cooldowns while tying or adding minor overhead on balanced healthy routes.",
        "settings": {"repeats": repeats, "base_seed": BASE_SEED, "size_bytes": SIZE_BYTES, "chunk_bytes": CHUNK_BYTES, "num_workers": NUM_WORKERS},
        "outcomes": outcomes,
    }
    json_path = OUT_DIR / "adaptive_summary.json"
    json_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"[SAVED] {csv_path}, {json_path}")
    return summary


if __name__ == "__main__":
    asyncio.run(run_suite())
