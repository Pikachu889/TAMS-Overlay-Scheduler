"""Before/after fairness benchmark comparing FIFO serial vs DRR (Item 8).

Uses deterministic constrained loopback HTTP provider servers so results are
labeled ``actual_local_http`` with zero secrets or personal paths.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import tempfile
import time
from pathlib import Path
from typing import Any

from tams.contracts import DestinationRef
from tams.e2e_benchmark import (
    LocalHTTPProviderServer,
    LocalRouteSpec,
    LoopbackHTTPProviderAdapter,
    _synthetic_bytes,
)
from tams.fair_scheduler import FairFileTask, FairMultiFileScheduler
from tams.local_store import reassemble_file_streaming, split_file_streaming
from tams.multipath_scheduler import RouteDescriptor, schedule_upload_multipath

_KIB = 1024
DEFAULT_FAIRNESS_SEED = 7500


def _build_fixture_routes() -> tuple[LocalRouteSpec, ...]:
    return (
        LocalRouteSpec("discord", "tams-test-1", 1.2e6, 0.025, max_chunk_bytes=8 * 1024 * _KIB),
        LocalRouteSpec("r2", "tams-r2-1", 2.0e6, 0.020, max_chunk_bytes=16 * 1024 * _KIB, emits_quota_headers=False),
    )


def _make_file(base: Path, name: str, size_bytes: int, chunk_size: int, seed: int) -> tuple[Path, Path, Path, str]:
    src = base / name
    cdir = base / f"{name}.chunks"
    mf = base / f"{name}.manifest.json"
    data = _synthetic_bytes(size_bytes, seed)
    src.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    split_file_streaming(src, cdir, mf, chunk_size, transfer_id=f"fair-{name}")
    return src, cdir, mf, sha


async def _run_scenario_mode(scenario: str, mode: str, seed: int) -> dict[str, Any]:
    specs = _build_fixture_routes()
    servers = {r.route_key: LocalHTTPProviderServer(r) for r in specs}
    if scenario == "cooldown_isolation":
        servers["discord:tams-test-1"].spec = LocalRouteSpec(
            "discord", "tams-test-1", 1.2e6, 0.025, outage_windows=((0.02, 0.35),),
        )
    try:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            if scenario == "small_behind_large":
                defs = [
                    ("large_a", 1536 * _KIB, 64 * _KIB, 0.0),
                    ("small_b", 128 * _KIB, 64 * _KIB, 0.04),
                ]
            elif scenario == "mixed_simultaneous":
                defs = [
                    ("large_a", 1536 * _KIB, 128 * _KIB, 0.0),
                    ("medium_b", 512 * _KIB, 64 * _KIB, 0.0),
                    ("small_c", 96 * _KIB, 32 * _KIB, 0.0),
                ]
            else:
                defs = [
                    ("file_a", 512 * _KIB, 64 * _KIB, 0.0),
                    ("file_b", 256 * _KIB, 64 * _KIB, 0.02),
                ]

            files = []
            for idx, (fname, sz, csz, delay_s) in enumerate(defs):
                src, cdir, mf, sha = _make_file(base, fname, sz, csz, seed + idx)
                files.append((fname, sz, csz, delay_s, src, cdir, mf, sha))

            adapters: list[LoopbackHTTPProviderAdapter] = []
            routes: list[RouteDescriptor] = []
            for r in specs:
                ad = LoopbackHTTPProviderAdapter(r, servers[r.route_key].base_url)
                await ad.__aenter__()
                adapters.append(ad)
                routes.append(RouteDescriptor(DestinationRef(r.provider, r.alias), ad))

            try:
                t0 = time.perf_counter()
                per_file: dict[str, dict[str, Any]] = {}
                total_bytes = sum(f[1] for f in files)

                if mode == "fifo_serial":
                    for fname, sz, csz, delay_s, _src, cdir, mf, _sha in files:
                        now = time.perf_counter() - t0
                        if now < delay_s:
                            await asyncio.sleep(delay_s - now)
                        f_start = time.perf_counter()
                        _, up = await schedule_upload_multipath(
                            routes, mf, cdir, policy="tams", num_workers=2, default_retry_delay=0.05,
                        )
                        f_done = time.perf_counter() - t0
                        per_file[fname] = {
                            "size_bytes": sz,
                            "chunk_size_bytes": csz,
                            "first_progress_s": round((f_start - t0) + (up.elapsed_seconds / max(1, up.completed_chunks)), 4),
                            "completion_s": round(f_done, 4),
                        }
                else:
                    sched = FairMultiFileScheduler(max_global_workers=2, quantum_bytes=128 * _KIB)
                    tasks: list[FairFileTask] = []
                    for fname, sz, csz, delay_s, _src, cdir, mf, _sha in files:
                        if delay_s == 0.0:
                            t = FairFileTask(
                                file_id=fname, transfer_id=f"fair-{fname}",
                                manifest_path=mf, chunks_dir=cdir, routes=routes,
                                policy="tams", default_retry_delay=0.05,
                            )
                            t.enqueued_mono = t0
                            tasks.append(t)

                    late_items = [f for f in files if f[3] > 0.0]

                    async def _inject_late() -> None:
                        for fname, sz, csz, delay_s, _src, cdir, mf, _sha in late_items:
                            await asyncio.sleep(delay_s)
                            nt = FairFileTask(
                                file_id=fname, transfer_id=f"fair-{fname}",
                                manifest_path=mf, chunks_dir=cdir, routes=routes,
                                policy="tams", default_retry_delay=0.05,
                            )
                            nt.enqueued_mono = t0 + delay_s
                            sched.add_file(nt)

                    inj = asyncio.create_task(_inject_late())
                    res = await sched.run(tasks)
                    await inj
                    for fname, sz, csz, delay_s, *_ in files:
                        rinfo = res[fname]
                        fp = (rinfo["first_progress_s"] + delay_s) if rinfo["first_progress_s"] is not None else None
                        comp = (rinfo["completion_s"] + delay_s) if rinfo["completion_s"] is not None else None
                        per_file[fname] = {
                            "size_bytes": sz,
                            "chunk_size_bytes": csz,
                            "first_progress_s": round(fp, 4) if fp is not None else None,
                            "completion_s": round(comp, 4) if comp is not None else None,
                        }

                elapsed = time.perf_counter() - t0
                goodput_mbps = (total_bytes * 8.0) / (elapsed * 1_000_000.0) if elapsed > 0 else 0.0
                small_name = min(files, key=lambda x: x[1])[0]
                return {
                    "mode": "actual_local_http",
                    "scenario": scenario,
                    "scheduler_mode": mode,
                    "total_bytes": total_bytes,
                    "total_time_s": round(elapsed, 4),
                    "aggregate_goodput_mbps": round(goodput_mbps, 3),
                    "small_file": small_name,
                    "small_file_first_progress_s": per_file[small_name]["first_progress_s"],
                    "small_file_completion_s": per_file[small_name]["completion_s"],
                    "per_file": per_file,
                }
            finally:
                for ad in adapters:
                    await ad.aclose()
    finally:
        for s in servers.values():
            s.close()


def run_fairness_benchmark(*, output_dir: Path, modes: tuple[str, ...] = ("fifo_serial", "fair_drr"), seed: int = DEFAULT_FAIRNESS_SEED) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    scenarios = ("small_behind_large", "mixed_simultaneous", "cooldown_isolation")
    rows: list[dict[str, Any]] = []
    for s_idx, scen in enumerate(scenarios):
        for m in modes:
            rows.append(asyncio.run(_run_scenario_mode(scen, m, seed + s_idx * 10)))

    out_json = output_dir / "part5_fairness_benchmark.json"
    out_csv = output_dir / "part5_fairness_benchmark.csv"
    payload = {
        "schema_version": "1.0",
        "mode": "actual_local_http",
        "base_seed": seed,
        "results": rows,
    }
    out_json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    with out_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(
            fh,
            fieldnames=[
                "mode", "scenario", "scheduler_mode", "total_bytes",
                "total_time_s", "aggregate_goodput_mbps", "small_file",
                "small_file_first_progress_s", "small_file_completion_s",
            ],
        )
        w.writeheader()
        for r in rows:
            w.writerow({k: r[k] for k in w.fieldnames})
    return payload
