"""Phase 12 scheduling analysis tests: repeatability, labeling, and cooldowns."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

_SPEC = importlib.util.spec_from_file_location(
    "phase12_scheduling_analysis",
    ROOT / "spikes" / "phase12_scheduling_analysis.py",
)
assert _SPEC is not None and _SPEC.loader is not None
p12 = importlib.util.module_from_spec(_SPEC)
sys.modules["phase12_scheduling_analysis"] = p12
_SPEC.loader.exec_module(p12)


class TestPhase12SchedulingAnalysis(unittest.IsolatedAsyncioTestCase):
    async def test_identical_workload_labels_and_uncertainty(self) -> None:
        wl = p12.WORKLOADS["asymmetric_per_dest_429"]
        runs = [
            await p12.run_single_trial(wl, "rr", 1, 1201),
            await p12.run_single_trial(wl, "rr", 2, 1202),
            await p12.run_single_trial(wl, "tams", 1, 1201),
            await p12.run_single_trial(wl, "tams", 2, 1202),
        ]
        for r in runs:
            self.assertEqual(r["mode"], "simulated")
            self.assertTrue(r["sha_verified"])
            self.assertEqual(r["bytes_uploaded"], wl.size_bytes)
            self.assertEqual(r["bytes_downloaded"], wl.size_bytes)
            self.assertEqual(r["bytes_verified"], wl.size_bytes)

        summary = p12.summarize_runs(runs)
        self.assertEqual(len(summary), 2)
        for s in summary:
            self.assertEqual(s["mode"], "simulated")
            self.assertEqual(s["n"], 2)
            self.assertIn("std", s["upload_duration_s"])
            self.assertIn("std", s["download_duration_s"])
            self.assertTrue(s["all_sha_verified"])

    async def test_global_cooldown_enforced_in_simulation(self) -> None:
        wl = p12.WORKLOADS["provider_global_cooldown"]
        res = await p12.run_single_trial(wl, "tams", 1, 1201)
        self.assertEqual(res["mode"], "simulated")
        self.assertTrue(res["sha_verified"])
        self.assertGreaterEqual(res["http_429s"], 1)
        self.assertLess(res["availability_pct"], 100.0)


if __name__ == "__main__":
    unittest.main()
