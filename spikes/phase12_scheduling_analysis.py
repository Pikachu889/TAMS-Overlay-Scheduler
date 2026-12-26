"""TAMS Phase 12 — Repeatable local scheduling analysis (TAMS vs. Round-Robin).

Runs identical, bounded, deterministic local simulated workloads directly through
``src/tams/multipath_scheduler.py`` (no live network traffic, zero secrets) to
compare ``tams`` and ``rr`` objectively across:
  1. ``balanced_no_429``              — healthy Discord + Telegram routes
  2. ``asymmetric_per_dest_429``      — one Discord destination returns 429s
  3. ``provider_global_cooldown``     — shared/global Telegram 429 cooldown
  4. ``mixed_caps_and_headerless_r2`` — Discord (headers) + R2 (no quota headers)

Reports mean, sample SD (uncertainty), and min/max across repeated trials for
upload duration, download duration, total duration, 429 count, reroutes, and
destination availability. Clearly separates ``mode="simulated"`` from saved
``live`` reference artifacts (Phase 4 & Phase 8).
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import math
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

OUT_DIR = ROOT / "phase12-output"
REPEATS_PER_SCENARIO = 3
BASE_SEED = 1200


@dataclass(frozen=True, slots=True)
class SimulatedWorkload:
    workload_id: str
    description: str
    size_bytes: int
    chunk_size_bytes: int
    num_workers: int
    base_upload_latency_s: float
    base_download_latency_s: float


WORKLOADS: dict[str, SimulatedWorkload] = {
    "balanced_no_429": SimulatedWorkload(
        workload_id="balanced_no_429",
        description="6 healthy routes (3 Discord 8 MiB cap + 3 Telegram 15 MiB cap), zero 429s",
        size_bytes=1024 * 1024,
        chunk_size_bytes=128 * 1024,
        num_workers=3,
        base_upload_latency_s=0.015,
        base_download_latency_s=0.010,
    ),
    "asymmetric_per_dest_429": SimulatedWorkload(
        workload_id="asymmetric_per_dest_429",
        description="Discord tams-test-1 returns per-destination 429 (retry_after=0.18s) on bursts",
        size_bytes=1024 * 1024,
        chunk_size_bytes=128 * 1024,
        num_workers=3,
        base_upload_latency_s=0.015,
        base_download_latency_s=0.010,
    ),
    "provider_global_cooldown": SimulatedWorkload(
        workload_id="provider_global_cooldown",
        description="Telegram enforces shared GLOBAL 429 cooldown (retry_after=0.20s) across 3 chats",
        size_bytes=1024 * 1024,
        chunk_size_bytes=128 * 1024,
        num_workers=3,
        base_upload_latency_s=0.015,
        base_download_latency_s=0.010,
    ),
    "mixed_caps_and_headerless_r2": SimulatedWorkload(
        workload_id="mixed_caps_and_headerless_r2",
        description="Discord (reports X-RateLimit-*) + R2 (omits quota headers) with 8 chunks",
        size_bytes=1024 * 1024,
        chunk_size_bytes=128 * 1024,
        num_workers=3,
        base_upload_latency_s=0.015,
        base_download_latency_s=0.010,
    ),
}


class DeterministicSimAdapter:
    """Simulated provider adapter modeling documented caps and shared cooldowns."""

    def __init__(
        self,
        provider: str,
        *,
        max_chunk_bytes: int,
        emits_quota_headers: bool,
        upload_latency_s: float,
        download_latency_s: float,
        per_dest_429_aliases: set[str] | None = None,
        global_429_once: bool = False,
        retry_after_s: float = 0.18,
    ) -> None:
        self.provider = provider
        self._max_chunk_bytes = max_chunk_bytes
        self._emits_quota_headers = emits_quota_headers
        self._upload_latency_s = upload_latency_s
        self._download_latency_s = download_latency_s
        self._per_dest_429_aliases = set(per_dest_429_aliases or ())
        self._global_429_once = global_429_once
        self._retry_after_s = retry_after_s
        self._blobs: dict[str, bytes] = {}
        self._alias_hits: dict[str, int] = {}
        self._global_429_emitted = False
        self._global_cooldown_until = 0.0
        self.available_checks = 0
        self.unavailable_checks = 0

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=(self.provider == "r2"),
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self._max_chunk_bytes,
        )

    @property
    def availability_pct(self) -> float:
        total = self.available_checks + self.unavailable_checks
        return (self.available_checks / total) * 100.0 if total > 0 else 100.0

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
        hits = self._alias_hits.get(alias, 0) + 1
        self._alias_hits[alias] = hits

        # Shared provider-level cooldown (e.g., Telegram global 429)
        if now_mono < self._global_cooldown_until:
            self.unavailable_checks += 1
            rem = max(0.02, self._global_cooldown_until - now_mono)
            rl = RateLimitInfo(limit=5, remaining=0, retry_after=round(rem, 3), scope=RateLimitScope.GLOBAL)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, t0, time.time(), 1.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "Global cooldown active", True, 429, rl),
            )

        if self._global_429_once and not self._global_429_emitted:
            self._global_429_emitted = True
            self._global_cooldown_until = now_mono + self._retry_after_s
            self.unavailable_checks += 1
            rl = RateLimitInfo(limit=5, remaining=0, retry_after=self._retry_after_s, scope=RateLimitScope.GLOBAL)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, t0, time.time(), 1.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "Simulated global 429", True, 429, rl),
            )

        if alias in self._per_dest_429_aliases and hits <= 3:
            self.unavailable_checks += 1
            rl = RateLimitInfo(limit=5, remaining=0, retry_after=self._retry_after_s, scope=RateLimitScope.PER_DESTINATION)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, t0, time.time(), 1.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "Simulated per-dest 429", True, 429, rl),
            )

        self.available_checks += 1
        await asyncio.sleep(self._upload_latency_s)
        rid = f"{self.provider}-{alias}-c{chunk_id}"
        self._blobs[rid] = data
        t1 = time.time()
        rl_ok = (
            RateLimitInfo(limit=5, remaining=4, reset_after=1.0, scope=RateLimitScope.PER_DESTINATION)
            if self._emits_quota_headers
            else None
        )
        ref = RemoteObjectRef(
            provider=self.provider,
            destination_alias=alias,
            remote_id=rid,
            size_bytes=len(data),
            checksum_sha256=hashlib.sha256(data).hexdigest(),
        )
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, t0, t1, (t1 - t0) * 1000.0,
            value=ref, bytes_transferred=len(data), status_code=200, rate_limit=rl_ok,
        )

    async def lookup(self, destination: DestinationRef, remote_id: str) -> ProviderResult[RemoteObjectRef]:
        raise NotImplementedError

    async def list_objects(self, destination: DestinationRef, *, limit: int = 100, cursor: str | None = None):
        raise NotImplementedError

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        t0 = time.time()
        await asyncio.sleep(self._download_latency_s)
        dest = DestinationRef(self.provider, remote_ref.destination_alias)
        blob = self._blobs.get(remote_ref.remote_id)
        t1 = time.time()
        if blob is None:
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, t0, t1, (t1 - t0) * 1000.0, status_code=404)
        return ProviderResult(
            ProviderOperation.DOWNLOAD, dest, True, t0, t1, (t1 - t0) * 1000.0,
            value=blob, bytes_transferred=len(blob), status_code=200,
        )

    async def delete(self, remote_ref: RemoteObjectRef) -> ProviderResult[bool]:
        self._blobs.pop(remote_ref.remote_id, None)
        now = time.time()
        return ProviderResult(ProviderOperation.DELETE, DestinationRef(self.provider, remote_ref.destination_alias), True, now, now, 0.0, value=True, status_code=204)


def _build_routes(wl: SimulatedWorkload) -> tuple[list[RouteDescriptor], list[DeterministicSimAdapter]]:
    if wl.workload_id == "balanced_no_429":
        d = DeterministicSimAdapter("discord", max_chunk_bytes=8 * 1024 * 1024, emits_quota_headers=True, upload_latency_s=wl.base_upload_latency_s, download_latency_s=wl.base_download_latency_s)
        t = DeterministicSimAdapter("telegram", max_chunk_bytes=15 * 1024 * 1024, emits_quota_headers=False, upload_latency_s=wl.base_upload_latency_s, download_latency_s=wl.base_download_latency_s)
        routes = [RouteDescriptor(DestinationRef("discord", f"tams-test-{i}"), d) for i in (1, 2, 3)] + [
            RouteDescriptor(DestinationRef("telegram", f"tams-test-{i}"), t) for i in (1, 2, 3)
        ]
        return routes, [d, t]

    if wl.workload_id == "asymmetric_per_dest_429":
        d = DeterministicSimAdapter(
            "discord", max_chunk_bytes=8 * 1024 * 1024, emits_quota_headers=True,
            upload_latency_s=wl.base_upload_latency_s, download_latency_s=wl.base_download_latency_s,
            per_dest_429_aliases={"tams-test-1"}, retry_after_s=0.18,
        )
        t = DeterministicSimAdapter("telegram", max_chunk_bytes=15 * 1024 * 1024, emits_quota_headers=False, upload_latency_s=wl.base_upload_latency_s, download_latency_s=wl.base_download_latency_s)
        routes = [RouteDescriptor(DestinationRef("discord", f"tams-test-{i}"), d) for i in (1, 2, 3)] + [
            RouteDescriptor(DestinationRef("telegram", f"tams-test-{i}"), t) for i in (1, 2, 3)
        ]
        return routes, [d, t]

    if wl.workload_id == "provider_global_cooldown":
        d = DeterministicSimAdapter("discord", max_chunk_bytes=8 * 1024 * 1024, emits_quota_headers=True, upload_latency_s=wl.base_upload_latency_s, download_latency_s=wl.base_download_latency_s)
        t = DeterministicSimAdapter(
            "telegram", max_chunk_bytes=15 * 1024 * 1024, emits_quota_headers=False,
            upload_latency_s=wl.base_upload_latency_s, download_latency_s=wl.base_download_latency_s,
            global_429_once=True, retry_after_s=0.20,
        )
        routes = [RouteDescriptor(DestinationRef("discord", f"tams-test-{i}"), d) for i in (1, 2, 3)] + [
            RouteDescriptor(DestinationRef("telegram", f"tams-test-{i}"), t) for i in (1, 2, 3)
        ]
        return routes, [d, t]

    # mixed_caps_and_headerless_r2
    d = DeterministicSimAdapter("discord", max_chunk_bytes=8 * 1024 * 1024, emits_quota_headers=True, upload_latency_s=wl.base_upload_latency_s, download_latency_s=wl.base_download_latency_s)
    r2 = DeterministicSimAdapter("r2", max_chunk_bytes=16 * 1024 * 1024, emits_quota_headers=False, upload_latency_s=wl.base_upload_latency_s, download_latency_s=wl.base_download_latency_s)
    routes = [RouteDescriptor(DestinationRef("discord", f"tams-test-{i}"), d) for i in (1, 2, 3)] + [
        RouteDescriptor(DestinationRef("r2", "tams-r2-1"), r2)
    ]
    return routes, [d, r2]


async def run_single_trial(
    workload: SimulatedWorkload,
    policy: str,
    run_idx: int,
    seed: int,
) -> dict[str, Any]:
    routes, adapters = _build_routes(workload)
    payload = bytes(((i * 31) + seed) % 256 for i in range(workload.size_bytes))

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        src = base / f"{workload.workload_id}.bin"
        cdir = base / "chunks"
        dldir = base / "dl"
        mf = base / "manifest.json"
        out = base / f"verified_{workload.workload_id}.bin"
        src.write_bytes(payload)

        split_file_streaming(src, cdir, mf, workload.chunk_size_bytes)
        _, up_sum = await schedule_upload_multipath(
            routes, mf, cdir, policy="rr" if policy == "rr" else "tams",
            num_workers=workload.num_workers, default_retry_delay=0.18,
        )
        _, dl_sum = await schedule_download_multipath(
            routes, mf, dldir, num_workers=workload.num_workers
        )
        done = reassemble_file_streaming(mf, dldir, out)
        ok = verify_reassembled_file(done, out) and done.state == TransferState.VERIFIED

    avail_checks = sum(a.available_checks for a in adapters)
    unavail_checks = sum(a.unavailable_checks for a in adapters)
    total_checks = avail_checks + unavail_checks
    avail_pct = (avail_checks / total_checks) * 100.0 if total_checks > 0 else 100.0

    return {
        "mode": "simulated",
        "workload": workload.workload_id,
        "policy": policy,
        "run_idx": run_idx,
        "seed": seed,
        "size_bytes": workload.size_bytes,
        "chunk_size_bytes": workload.chunk_size_bytes,
        "chunks": up_sum.completed_chunks,
        "bytes_uploaded": up_sum.bytes_uploaded,
        "bytes_downloaded": dl_sum.bytes_downloaded,
        "bytes_verified": dl_sum.bytes_verified if ok else 0,
        "upload_duration_s": round(up_sum.elapsed_seconds, 4),
        "download_duration_s": round(dl_sum.elapsed_seconds, 4),
        "total_duration_s": round(up_sum.elapsed_seconds + dl_sum.elapsed_seconds, 4),
        "upload_mbps": round(up_sum.goodput_mbps, 2),
        "http_429s": up_sum.rate_limited_attempts,
        "reroutes": up_sum.rerouted_chunks,
        "availability_pct": round(avail_pct, 2),
        "per_provider_chunks": json.dumps(up_sum.per_provider_chunks, sort_keys=True),
        "sha_verified": ok,
    }


def _stats(vals: list[float]) -> dict[str, float]:
    mean = statistics.mean(vals)
    std = statistics.stdev(vals) if len(vals) > 1 else 0.0
    return {
        "mean": round(mean, 4),
        "std": round(std, 4),
        "min": round(min(vals), 4),
        "max": round(max(vals), 4),
    }


def summarize_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in runs:
        grouped.setdefault((r["workload"], r["policy"]), []).append(r)

    summary: list[dict[str, Any]] = []
    for (workload_id, policy), items in sorted(grouped.items()):
        summary.append(
            {
                "mode": "simulated",
                "workload": workload_id,
                "policy": policy,
                "n": len(items),
                "upload_duration_s": _stats([x["upload_duration_s"] for x in items]),
                "download_duration_s": _stats([x["download_duration_s"] for x in items]),
                "total_duration_s": _stats([x["total_duration_s"] for x in items]),
                "upload_mbps": _stats([x["upload_mbps"] for x in items]),
                "http_429s": _stats([float(x["http_429s"]) for x in items]),
                "reroutes": _stats([float(x["reroutes"]) for x in items]),
                "availability_pct": _stats([x["availability_pct"] for x in items]),
                "all_sha_verified": all(x["sha_verified"] for x in items),
            }
        )
    return summary


def load_live_references() -> dict[str, Any]:
    """Load saved live reference artifacts without modifying or fabricating them."""
    refs: dict[str, Any] = {}
    p4 = ROOT / "phase4-output" / "summary_comparison.csv"
    if p4.is_file():
        with p4.open("r", encoding="utf-8", newline="") as handle:
            refs["phase4_live_discord_10run"] = list(csv.DictReader(handle))
    p8 = ROOT / "phase8-output" / "matrix_results.json"
    if p8.is_file():
        data = json.loads(p8.read_text(encoding="utf-8"))
        refs["phase8_live_runs"] = [row for row in data if row.get("mode") == "live"]
    return refs


def _generate_chart(summary: list[dict[str, Any]], out_png: Path) -> None:
    import matplotlib.pyplot as plt

    workload_ids = list(WORKLOADS.keys())
    rr_map = {s["workload"]: s for s in summary if s["policy"] == "rr"}
    tams_map = {s["workload"]: s for s in summary if s["policy"] == "tams"}

    x = list(range(len(workload_ids)))
    w = 0.36
    fig, axes = plt.subplots(1, 2, figsize=(11.5, 4.4))

    for ax, metric, title in (
        (axes[0], "upload_duration_s", "Simulated Upload Duration (mean ± 1 SD)"),
        (axes[1], "download_duration_s", "Simulated Download Duration (mean ± 1 SD)"),
    ):
        rr_means = [rr_map[k][metric]["mean"] for k in workload_ids]
        rr_stds = [rr_map[k][metric]["std"] for k in workload_ids]
        tams_means = [tams_map[k][metric]["mean"] for k in workload_ids]
        tams_stds = [tams_map[k][metric]["std"] for k in workload_ids]

        b1 = ax.bar([i - w / 2 for i in x], rr_means, w, yerr=rr_stds, capsize=3, label="Static RR", color="#ef4444")
        b2 = ax.bar([i + w / 2 for i in x], tams_means, w, yerr=tams_stds, capsize=3, label="TAMS", color="#0284c7")
        ax.set_xticks(x)
        ax.set_xticklabels([k.replace("_", "\n") for k in workload_ids], fontsize=8)
        ax.set_ylabel("Seconds (mode=simulated)")
        ax.set_title(title)
        ax.grid(True, axis="y", linestyle="--", alpha=0.4)
        ax.legend()

    fig.tight_layout()
    fig.savefig(out_png, dpi=200)
    plt.close(fig)


async def run_analysis(repeats: int = REPEATS_PER_SCENARIO) -> dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    runs: list[dict[str, Any]] = []
    for wl in WORKLOADS.values():
        for policy in ("rr", "tams"):
            for idx in range(1, repeats + 1):
                res = await run_single_trial(wl, policy, idx, BASE_SEED + idx)
                runs.append(res)

    summary = summarize_runs(runs)
    live_refs = load_live_references()

    csv_path = OUT_DIR / "simulation_runs.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(runs[0].keys()))
        writer.writeheader()
        writer.writerows(runs)

    payload = {
        "mode": "simulated",
        "repeats_per_scenario": repeats,
        "workloads": {k: v.description for k, v in WORKLOADS.items()},
        "summary": summary,
        "saved_live_references": live_refs,
    }
    json_path = OUT_DIR / "simulation_summary.json"
    json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    png_path = OUT_DIR / "phase12_comparison.png"
    _generate_chart(summary, png_path)

    for s in summary:
        print(
            f"[SIMULATED] {s['workload']} | policy={s['policy']} (n={s['n']}) | "
            f"up={s['upload_duration_s']['mean']:.3f}±{s['upload_duration_s']['std']:.3f}s | "
            f"dl={s['download_duration_s']['mean']:.3f}±{s['download_duration_s']['std']:.3f}s | "
            f"429s={s['http_429s']['mean']:.1f} | reroutes={s['reroutes']['mean']:.1f} | "
            f"avail={s['availability_pct']['mean']:.1f}% | sha_ok={s['all_sha_verified']}"
        )
    print(f"[SAVED] {csv_path}, {json_path}, {png_path}")
    return payload


if __name__ == "__main__":
    asyncio.run(run_analysis())
