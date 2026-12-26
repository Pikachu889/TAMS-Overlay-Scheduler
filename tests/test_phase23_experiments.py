"""Phase 23 tests: reproducibility, simulated labeling, verdict logic, metrics."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

_SPEC = importlib.util.spec_from_file_location(
    "phase23_adaptive_experiments",
    ROOT / "spikes" / "phase23_adaptive_experiments.py",
)
assert _SPEC is not None and _SPEC.loader is not None
p23 = importlib.util.module_from_spec(_SPEC)
sys.modules["phase23_adaptive_experiments"] = p23
_SPEC.loader.exec_module(p23)


class TestPhase23Experiments(unittest.IsolatedAsyncioTestCase):
    def test_classify_outcome_bands(self) -> None:
        self.assertEqual(p23.classify_outcome(0.20, 0.40), "tams_win")
        self.assertEqual(p23.classify_outcome(0.40, 0.20), "rr_win")
        self.assertEqual(p23.classify_outcome(0.20, 0.205), "tie")

    async def test_trial_records_all_required_metrics(self) -> None:
        wl = p23.WORKLOADS[0]
        r = await p23.run_trial(wl, "tams", 1, 2301)
        self.assertEqual(r["mode"], "simulated")
        self.assertTrue(r["sha_verified"])
        for key in (
            "queue_wait_s",
            "worker_idle_s",
            "retries",
            "completion_time_s",
            "per_route_throughput_mbps",
            "estimate_error_pct",
        ):
            self.assertIn(key, r)


if __name__ == "__main__":
    unittest.main()
