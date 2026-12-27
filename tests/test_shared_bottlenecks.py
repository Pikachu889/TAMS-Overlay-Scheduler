"""Part 2 regression tests: shared bottlenecks, relay slowdowns, outages, and direct fallback."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.network_sim import run_simulated_transfer
from tams.shared_bottleneck_eval import (
    build_bottleneck_scenarios,
    run_local_http_bottleneck_test,
)


class TestSharedBottlenecks(unittest.TestCase):
    def test_simulated_shared_uplink_and_relay_cap_aggregate_goodput(self) -> None:
        scenarios = build_bottleneck_scenarios()
        r_ind = run_simulated_transfer(scenarios["independent_routes"], "tams", seed=7201)
        r_up = run_simulated_transfer(scenarios["shared_client_uplink"], "tams", seed=7201)
        r_rel = run_simulated_transfer(scenarios["shared_relay"], "tams", seed=7201)

        self.assertTrue(r_ind.integrity_verified)
        self.assertTrue(r_up.integrity_verified)
        self.assertTrue(r_rel.integrity_verified)
        # Independent routes (10 MB/s sum) must finish faster than 4.0 MB/s shared cap
        self.assertGreater(r_ind.goodput_mbps, r_up.goodput_mbps)
        self.assertGreater(r_ind.goodput_mbps, r_rel.goodput_mbps)
        # Under 4.0 MB/s (32 Mbps) cap, aggregate goodput must stay <= 32.5 Mbps
        self.assertLessEqual(r_up.goodput_mbps, 32.5)
        self.assertLessEqual(r_rel.goodput_mbps, 32.5)

    def test_simulated_relay_outage_shared_failure_vs_direct_fallback(self) -> None:
        scenarios = build_bottleneck_scenarios()
        r_all = run_simulated_transfer(scenarios["complete_relay_outage_all_relayed"], "tams", seed=7202)
        r_hyb = run_simulated_transfer(scenarios["complete_relay_outage_with_direct_fallback"], "tams", seed=7202)
        r_single = run_simulated_transfer(scenarios["single_upstream_outage"], "tams", seed=7202)

        self.assertTrue(r_all.integrity_verified)
        self.assertTrue(r_all.shared_failure_detected)
        self.assertIsNotNone(r_all.first_success_after_disruption_s)

        self.assertTrue(r_hyb.integrity_verified)
        self.assertFalse(r_hyb.shared_failure_detected)
        # Hybrid fallback finishes faster than waiting through the entire relay outage
        self.assertLess(r_hyb.completion_time_s, r_all.completion_time_s)
        self.assertGreater(r_hyb.per_route_bytes.get("r2:tams-r2-1", 0), 0)

        self.assertTrue(r_single.integrity_verified)
        self.assertFalse(r_single.shared_failure_detected)
        self.assertGreater(r_single.per_route_bytes.get("r2:tams-r2-1", 0), 0)

    def test_actual_local_http_shared_cap_and_outage_recovery(self) -> None:
        cap_res = run_local_http_bottleneck_test("shared_relay_cap", file_size_bytes=512 * 1024, shared_cap_bps=2.0e6)
        self.assertTrue(cap_res["verified_sha256"])
        # 2.0 MB/s = 16 Mbps cap (allow minor HTTP timing slack)
        self.assertLessEqual(cap_res["aggregate_upload_mbps"], 18.0)

        out_res = run_local_http_bottleneck_test("single_upstream_outage", file_size_bytes=384 * 1024, shared_cap_bps=3.0e6)
        self.assertTrue(out_res["verified_sha256"])
        self.assertGreater(out_res["per_route_useful_bytes"].get("r2:tams-r2-1", 0), 0)

        rel_res = run_local_http_bottleneck_test("all_relayed_outage", file_size_bytes=384 * 1024, shared_cap_bps=3.0e6)
        self.assertTrue(rel_res["verified_sha256"])
        self.assertTrue(rel_res["shared_failure_detected"])

        hyb_res = run_local_http_bottleneck_test("hybrid_direct_fallback", file_size_bytes=384 * 1024, shared_cap_bps=3.0e6)
        self.assertTrue(hyb_res["verified_sha256"])
        self.assertFalse(hyb_res["shared_failure_detected"])
        self.assertGreater(hyb_res["per_route_useful_bytes"].get("r2:tams-r2-1", 0), 0)


if __name__ == "__main__":
    unittest.main()
