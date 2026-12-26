"""TAMS Phase 64 — Full ablation, statistical evaluation & sensitivity runner."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.benchmark_stats import (
    ABLATION_POLICIES,
    capture_recovery_timelines,
    run_ablation_benchmark,
    run_sensitivity_sweeps,
)

DEFAULT_OUT = ROOT / "phase64-output"


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    fieldnames = list(rows[0].keys())
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            out = dict(r)
            for k, v in out.items():
                if isinstance(v, (dict, list)):
                    out[k] = json.dumps(v, sort_keys=True)
            writer.writerow(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Phase 64 ablation and sensitivity benchmarks.")
    parser.add_argument("--repeats", type=int, default=10, help="Repetitions per scenario (default: 10).")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT, help="Output directory.")
    args = parser.parse_args(argv)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    print(f"[MODE: SIMULATED] Running 6-policy ablation x 10 scenarios x {args.repeats} repeats...")
    ablation = run_ablation_benchmark(repetitions=args.repeats)
    ablation_raw = ablation.pop("raw_runs")
    _write_csv(args.out_dir / "ablation_runs.csv", ablation_raw)
    (args.out_dir / "ablation_summary.json").write_text(
        json.dumps(ablation, indent=2) + "\n", encoding="utf-8"
    )

    print("  Summary (tams_adaptive vs RR):")
    for row in ablation["summary"]:
        if row["policy"] != "tams_adaptive":
            continue
        t = row["completion_time_s"]
        gt = row["g_t_pct_vs_rr"]
        gb = row["g_b_pct_vs_rr"]
        verdict = row["paired_vs_rr"]["verdict"] if row["paired_vs_rr"] else "n/a"
        print(
            f"    {row['scenario_id']:26s} | mean={t['mean']:6.3f}s p50={t['p50']:6.3f}s p95={t['p95']:6.3f}s "
            f"| G_T={gt:+6.2f}% G_B={gb:+6.2f}% | vs RR={verdict}"
        )

    if ablation["negative_or_tie_cases"]:
        print("  Honest tie / worse cases (vs RR or tams_original):")
        for item in ablation["negative_or_tie_cases"]:
            print(
                f"    - {item['scenario_id']}: vs_rr={item['vs_rr_verdict']} ({item['g_t_pct_vs_rr']:+.2f}%), "
                f"vs_orig={item['vs_orig_verdict']} (adaptive={item['tams_adaptive_mean_s']:.3f}s, "
                f"orig={item['tams_original_mean_s']:.3f}s, rr={item['rr_mean_s']:.3f}s)"
            )

    print(f"[MODE: SIMULATED] Running 5-parameter sensitivity sweeps on disjoint tuning set ({args.repeats} repeats)...")
    sens = run_sensitivity_sweeps(repetitions=args.repeats)
    sens_raw = sens.pop("raw_runs")
    _write_csv(args.out_dir / "sensitivity_runs.csv", sens_raw)
    (args.out_dir / "sensitivity_summary.json").write_text(
        json.dumps(sens, indent=2) + "\n", encoding="utf-8"
    )

    timelines = capture_recovery_timelines()
    (args.out_dir / "recovery_timelines.json").write_text(
        json.dumps(timelines, indent=2) + "\n", encoding="utf-8"
    )

    print(f"[EXPORT] {args.out_dir} (ablation, sensitivity, recovery_timelines)")
    print(f"[POLICIES] {', '.join(ABLATION_POLICIES)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
