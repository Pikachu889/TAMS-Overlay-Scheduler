"""Phase 63 tests: shared-bandwidth physics, determinism, 10 scenarios, and alternating order."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.network_sim import (
    SCENARIOS,
    SCENARIO_IDS,
    RouteProfile,
    ScenarioSpec,
    SharedBandwidthNetwork,
    build_live_alternating_order,
    run_scenario_repetitions,
    run_simulated_transfer,
)


class TestPhase63NetworkSim(unittest.TestCase):
    def test_shared_bandwidth_processor_sharing_physics(self) -> None:
        # 2 concurrent 1 MB chunks on a single 1 MB/s route with zero latency MUST take 2.0s (NOT 1.0s!)
        spec = ScenarioSpec(
            scenario_id="physics_shared_bw",
            title="Shared bandwidth check",
            description="Two concurrent 1 MB chunks share one 1 MB/s link.",
            routes=(RouteProfile("mock", "m1", 1_000_000.0, 0.0),),
            file_chunk_sizes=((1_000_000, 1_000_000),),
            num_workers=2,
        )
        res = run_simulated_transfer(spec, "rr", seed=42)
        self.assertEqual(res.mode, "simulated")
        self.assertTrue(res.integrity_verified)
        self.assertAlmostEqual(res.completion_time_s, 2.0, places=3)
        self.assertAlmostEqual(res.goodput_mbps, 8.0, places=2)

    def test_exact_determinism_and_independent_network_traces(self) -> None:
        spec = SCENARIOS["variable_latency"]
        r1 = run_simulated_transfer(spec, "tams_adaptive", seed=777)
        r2 = run_simulated_transfer(spec, "tams_adaptive", seed=777)
        self.assertEqual(r1.completion_time_s, r2.completion_time_s)
        self.assertEqual(r1.per_route_bytes, r2.per_route_bytes)
        self.assertEqual(r1.retry_count, r2.retry_count)
        self.assertEqual(r1.route_changes, r2.route_changes)
        self.assertEqual(r1.goodput_mbps, r2.goodput_mbps)

        # Two independent network instances with same seed emit identical L_i(t) and B_i(t)
        n1 = SharedBandwidthNetwork(spec, 777)
        n2 = SharedBandwidthNetwork(spec, 777)
        for t in (0.0, 0.15, 0.42, 1.35):
            for route in spec.routes:
                self.assertEqual(n1.latency_at(route.route_key, t), n2.latency_at(route.route_key, t))
                self.assertEqual(n1.link_state_at(route.route_key, t), n2.link_state_at(route.route_key, t))

    def test_all_ten_scenarios_verify_integrity(self) -> None:
        self.assertEqual(len(SCENARIO_IDS), 10)
        self.assertEqual(set(SCENARIO_IDS), set(SCENARIOS.keys()))
        for sid in SCENARIO_IDS:
            spec = SCENARIOS[sid]
            for pol in ("rr", "tams_adaptive"):
                res = run_simulated_transfer(spec, pol, seed=6301)
                self.assertEqual(res.mode, "simulated")
                self.assertTrue(res.integrity_verified, msg=f"{sid}/{pol} failed integrity")
                self.assertEqual(sum(res.per_route_bytes.values()), spec.total_bytes)
                self.assertEqual(res.total_chunks, spec.total_chunks)

    def test_ten_repetitions_and_live_alternating_order(self) -> None:
        runs = run_scenario_repetitions("one_fast_two_slow", ["rr", "tams_adaptive"], repetitions=10)
        self.assertEqual(len(runs), 20)
        rr_mean = sum(r.completion_time_s for r in runs if r.policy == "rr") / 10.0
        ad_mean = sum(r.completion_time_s for r in runs if r.policy == "tams_adaptive") / 10.0
        self.assertLess(ad_mean, rr_mean)

        order = build_live_alternating_order(["rr", "tams"], 4)
        self.assertEqual(order, [["rr", "tams"], ["tams", "rr"], ["rr", "tams"], ["tams", "rr"]])


if __name__ == "__main__":
    unittest.main()
