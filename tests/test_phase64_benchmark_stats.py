"""Phase 64 tests: statistical helpers, G_T/G_B zero guards, ablation, and sensitivity."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.benchmark_stats import (
    ABLATION_POLICIES,
    TUNING_SCENARIOS,
    compute_goodput_improvement_pct,
    compute_time_improvement_pct,
    paired_comparison,
    percentile,
    run_ablation_benchmark,
    run_sensitivity_sweeps,
    summarize_sample,
)
from tams.network_sim import SCENARIO_IDS
from tams.security import redact_secrets


class TestPhase64BenchmarkStats(unittest.TestCase):
    def test_formulas_percentiles_and_zero_denominators(self) -> None:
        self.assertAlmostEqual(compute_time_improvement_pct(10.0, 6.0) or 0.0, 40.0, places=9)
        self.assertAlmostEqual(compute_time_improvement_pct(10.0, 12.0) or 0.0, -20.0, places=9)
        self.assertIsNone(compute_time_improvement_pct(0.0, 1.0))
        self.assertIsNone(compute_time_improvement_pct(-2.0, 1.0))

        self.assertAlmostEqual(compute_goodput_improvement_pct(10.0, 15.0) or 0.0, 50.0, places=9)
        self.assertAlmostEqual(compute_goodput_improvement_pct(10.0, 8.0) or 0.0, -20.0, places=9)
        self.assertIsNone(compute_goodput_improvement_pct(0.0, 5.0))

        vals = [1.0, 2.0, 3.0, 4.0, 5.0]
        self.assertAlmostEqual(percentile(vals, 50.0) or 0.0, 3.0, places=9)
        self.assertAlmostEqual(percentile(vals, 95.0) or 0.0, 4.8, places=9)
        self.assertIsNone(percentile([], 50.0))

        st = summarize_sample(vals)
        self.assertEqual(st["n"], 5)
        self.assertLessEqual(st["ci95_low"], st["mean"])
        self.assertLessEqual(st["mean"], st["ci95_high"])

        better = paired_comparison([10.0, 10.2, 9.8, 10.1, 9.9], [6.0, 6.1, 5.9, 6.2, 6.0])
        self.assertEqual(better["verdict"], "better")
        self.assertTrue(better["significant_95"])

        worse = paired_comparison([6.0, 6.1, 5.9, 6.2, 6.0], [10.0, 10.2, 9.8, 10.1, 9.9])
        self.assertEqual(worse["verdict"], "worse")
        self.assertTrue(worse["significant_95"])

        tie = paired_comparison([5.0, 5.01, 4.99, 5.0], [5.0, 5.0, 5.01, 4.99])
        self.assertEqual(tie["verdict"], "tie")

    def test_tuning_disjoint_from_eval_and_mini_ablation_sweeps(self) -> None:
        self.assertEqual(set(TUNING_SCENARIOS.keys()).intersection(set(SCENARIO_IDS)), set())
        self.assertEqual(len(ABLATION_POLICIES), 6)

        ab = run_ablation_benchmark(
            scenarios=("equal_speeds", "one_fast_two_slow"),
            repetitions=2,
            base_seed=6400,
        )
        self.assertEqual(ab["mode"], "simulated")
        self.assertEqual(len(ab["summary"]), 12)
        for row in ab["summary"]:
            self.assertEqual(row["mode"], "simulated")
            self.assertEqual(row["integrity_verified_rate"], 1.0)
            self.assertIn("p50", row["completion_time_s"])
            self.assertIn("p95", row["completion_time_s"])
            self.assertIn("g_t_pct_vs_rr", row)
            self.assertIn("g_b_pct_vs_rr", row)
            self.assertIn("scheduling_overhead_s_mean", row)
            self.assertTrue(row["per_route_bytes_mean"])

        sens = run_sensitivity_sweeps(repetitions=2, base_seed=64900)
        self.assertEqual(sens["mode"], "simulated")
        params = {r["parameter"] for r in sens["summary"]}
        self.assertEqual(
            params,
            {"ema_alpha", "reliability_lambda", "exploration_prob", "chunk_size_bytes", "num_workers"},
        )
        self.assertTrue(all(r["all_verified"] for r in sens["summary"]))

    def test_phase64_artifacts_exist_and_are_secret_free(self) -> None:
        out = ROOT / "phase64-output"
        for name in (
            "ablation_runs.csv",
            "ablation_summary.json",
            "sensitivity_runs.csv",
            "sensitivity_summary.json",
            "recovery_timelines.json",
        ):
            p = out / name
            self.assertTrue(p.is_file(), msg=f"missing {p}")
            text = p.read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(text), text)
        summary = json.loads((out / "ablation_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["mode"], "simulated")
        self.assertEqual(summary["repetitions"], 10)
        self.assertEqual(len(summary["summary"]), 60)


if __name__ == "__main__":
    unittest.main()
