"""TAMS Phase 63 — Controlled shared-bandwidth simulation runner (simulated only).

Runs all 10 deterministic scenarios with ``n >= 10`` repetitions per policy
using identical seeds, payloads, worker counts, and provider limits.
Outputs strictly labeled ``mode="simulated"`` artifacts with zero secrets.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.network_sim import SCENARIO_IDS, SCENARIOS, run_scenario_repetitions

DEFAULT_OUT = ROOT / "phase63-output"
DEFAULT_POLICIES = ["rr", "tams_original", "tams_adaptive"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Phase 63 controlled network simulations.")
    parser.add_argument("--repeats", type=int, default=10, help="Repetitions per scenario (default: 10).")
    parser.add_argument("--base-seed", type=int, default=6300, help="Base deterministic seed.")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT, help="Output directory.")
    args = parser.parse_args(argv)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    all_rows: list[dict[str, Any]] = []
    summary_rows: list[dict[str, Any]] = []

    print(f"[MODE: SIMULATED] Running {len(SCENARIO_IDS)} scenarios x {args.repeats} repeats x {len(DEFAULT_POLICIES)} policies")
    for idx, sid in enumerate(SCENARIO_IDS):
        runs = run_scenario_repetitions(
            sid,
            DEFAULT_POLICIES,
            repetitions=args.repeats,
            base_seed=args.base_seed + idx * 100,
        )
        for r in runs:
            d = r.to_dict()
            d.pop("timeline_samples", None)
            all_rows.append(d)

        for pol in DEFAULT_POLICIES:
            sub = [r for r in runs if r.policy == pol]
            times = [r.completion_time_s for r in sub]
            gputs = [r.goodput_mbps for r in sub]
            retries = [r.retry_count for r in sub]
            row = {
                "mode": "simulated",
                "scenario_id": sid,
                "policy": pol,
                "n": len(sub),
                "mean_time_s": round(statistics.mean(times), 4),
                "std_time_s": round(statistics.stdev(times), 4) if len(times) > 1 else 0.0,
                "mean_goodput_mbps": round(statistics.mean(gputs), 3),
                "mean_retries": round(statistics.mean(retries), 2),
                "all_verified": all(r.integrity_verified for r in sub),
            }
            summary_rows.append(row)
        t_rr = next(x["mean_time_s"] for x in summary_rows if x["scenario_id"] == sid and x["policy"] == "rr")
        t_orig = next(x["mean_time_s"] for x in summary_rows if x["scenario_id"] == sid and x["policy"] == "tams_original")
        t_ad = next(x["mean_time_s"] for x in summary_rows if x["scenario_id"] == sid and x["policy"] == "tams_adaptive")
        print(f"  {sid:26s} | rr={t_rr:6.3f}s | orig={t_orig:6.3f}s | adaptive={t_ad:6.3f}s")

    csv_path = args.out_dir / "sim_runs.csv"
    fieldnames = [k for k in all_rows[0].keys() if k not in ("per_route_bytes", "per_route_chunks")] + [
        "per_route_bytes",
        "per_route_chunks",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for r in all_rows:
            out = dict(r)
            out["per_route_bytes"] = json.dumps(out["per_route_bytes"], sort_keys=True)
            out["per_route_chunks"] = json.dumps(out["per_route_chunks"], sort_keys=True)
            writer.writerow(out)

    json_path = args.out_dir / "sim_summary.json"
    json_path.write_text(
        json.dumps(
            {
                "mode": "simulated",
                "repeats_per_scenario": args.repeats,
                "base_seed": args.base_seed,
                "policies": DEFAULT_POLICIES,
                "scenarios": {sid: SCENARIOS[sid].description for sid in SCENARIO_IDS},
                "summary": summary_rows,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"[EXPORT] {csv_path}")
    print(f"[EXPORT] {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
