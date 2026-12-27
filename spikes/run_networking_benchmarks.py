r"""CLI runner for TAMS networking improvements benchmarks (Parts 1-4).

Usage:
    $env:PYTHONPATH = (Resolve-Path .\src).Path
    .\\.venv\\Scripts\\python.exe spikes/run_networking_benchmarks.py --part 1 --repeats 10
    .\\.venv\\Scripts\\python.exe spikes/run_networking_benchmarks.py --part all --repeats 10
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

DEFAULT_OUT = ROOT / "networking-eval-output"


def _print_part1(summary: dict) -> None:
    print(f"[PART 1 BASELINE] trials={summary['total_trials']} failures={summary['total_failures']} seed={summary['base_seed']}")
    for row in summary["summaries"]:
        p = row["policies"]
        print(
            f"  {row['mode']:26s} | {row['scenario_id']:20s} | "
            f"SR rtt={p['single_route']['round_trip_time_s']['mean']}s | "
            f"RR rtt={p['rr']['round_trip_time_s']['mean']}s | "
            f"TAMS rtt={p['tams']['round_trip_time_s']['mean']}s | "
            f"up_gain_vs_RR={row['upload_gain_pct_vs_rr']}% | "
            f"rtt_gain_vs_SR={row['rtt_gain_pct_vs_single_route']}%"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run TAMS networking improvement benchmarks")
    parser.add_argument("--part", choices=("1", "2", "3", "4", "all"), default="1")
    parser.add_argument("--repeats", type=int, default=10)
    parser.add_argument("--output-dir", default=str(DEFAULT_OUT))
    args = parser.parse_args(argv)
    out_dir = Path(args.output_dir)

    if args.part in ("1", "all"):
        from tams.e2e_benchmark import run_part1_baseline
        summary = run_part1_baseline(output_dir=out_dir, repeats=args.repeats)
        _print_part1(summary)

    if args.part in ("2", "all"):
        from tams.shared_bottleneck_eval import run_part2_bottlenecks
        summary = run_part2_bottlenecks(output_dir=out_dir, repeats=args.repeats)
        print(f"[PART 2 BOTTLENECKS] written to {out_dir} (sim={len(summary.get('simulated', []))}, http={len(summary.get('local_http', []))})")

    if args.part in ("3", "all"):
        from tams.e2e_benchmark import run_part3_download_comparison
        summary = run_part3_download_comparison(output_dir=out_dir, repeats=args.repeats)
        print(f"[PART 3 DOWNLOAD] written to {out_dir} (scenarios={len(summary.get('scenarios', []))})")

    if args.part in ("4", "all"):
        from tams.e2e_benchmark import run_part4_replication_cost
        summary = run_part4_replication_cost(output_dir=out_dir, repeats=args.repeats)
        print(f"[PART 4 REPLICATION] written to {out_dir} (trials={summary.get('total_trials', 0)})")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
