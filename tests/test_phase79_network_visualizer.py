"""Phase 79 tests: Interactive Network Visualizer fidelity, disruption/recovery, shared scales, sampling, live separation, auth, UI markers."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _admin_test_helper import admin_get, configured_admin_env, login_admin_cookie
from tams.network_sim import SCENARIOS, run_simulated_transfer
from tams.network_visualizer import (
    build_live_telemetry_snapshot,
    build_simulated_comparison_trace,
)
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


class TestPhase79NetworkVisualizer(unittest.TestCase):
    def test_replay_matches_source_trace_and_shared_chart_scales(self) -> None:
        sid = "one_fast_two_slow"
        seed = 6401
        sc = SCENARIOS[sid]
        rr_direct = run_simulated_transfer(sc, "rr", seed=seed, record_timeline=True, record_trace=True)
        ta_direct = run_simulated_transfer(sc, "tams_adaptive", seed=seed, record_timeline=True, record_trace=True)

        tr = build_simulated_comparison_trace(sid, seed=seed, tams_policy="tams_adaptive", root_dir=ROOT)
        self.assertEqual(tr["mode"], "simulated")
        self.assertFalse(tr["is_live"])
        self.assertFalse(tr["snapshot_only"])
        self.assertFalse(tr["is_packet_capture"])

        # Exact parity with direct simulation
        self.assertEqual(tr["rr"]["completion_time_s"], rr_direct.completion_time_s)
        self.assertEqual(tr["rr"]["goodput_mbps"], rr_direct.goodput_mbps)
        self.assertEqual(tr["rr"]["retry_count"], rr_direct.retry_count)
        self.assertEqual(tr["tams"]["completion_time_s"], ta_direct.completion_time_s)
        self.assertEqual(tr["tams"]["goodput_mbps"], ta_direct.goodput_mbps)
        self.assertEqual(tr["tams"]["retry_count"], ta_direct.retry_count)
        for route in tr["tams"]["routes"]:
            rk = route["route_key"]
            self.assertEqual(route["bytes_sent"], ta_direct.per_route_bytes.get(rk, 0))
            self.assertEqual(route["chunks_ok"], ta_direct.per_route_chunks.get(rk, 0))

        # Shared chart scales & timeline boundaries
        cs = tr["chart_scales"]
        self.assertEqual(cs["time_max_s"], round(max(rr_direct.completion_time_s, ta_direct.completion_time_s, 0.1), 4))
        self.assertGreater(cs["goodput_max_mbps"], max(rr_direct.goodput_mbps, ta_direct.goodput_mbps))
        self.assertEqual(cs["bytes_max"], sc.total_bytes)
        self.assertEqual(cs["units"], {"time": "s", "throughput": "Mbps", "latency": "ms", "bytes": "B"})
        for side in (tr["rr"], tr["tams"]):
            self.assertGreaterEqual(len(side["timeline"]), 2)
            self.assertEqual(side["timeline"][0]["t"], 0.0)
            self.assertEqual(side["timeline"][-1]["cum_bytes"], sc.total_bytes)
            self.assertIsNotNone(side["avg_latency_ms"])

    def test_disruption_recovery_and_missing_metrics_markers(self) -> None:
        tr_out = build_simulated_comparison_trace("temporary_outage", seed=6401, root_dir=ROOT)
        kinds = {e["kind"] for e in tr_out["network_events"]}
        self.assertIn("outage_start", kinds)
        self.assertIn("outage_end", kinds)
        self.assertTrue(
            tr_out["rr"]["recovery_time_available"] or tr_out["tams"]["recovery_time_available"]
            or "recovery_time_seconds" in tr_out["missing_metrics"]
        )

        tr_rec = build_simulated_comparison_trace("route_recovery", seed=6401, root_dir=ROOT)
        rec_kinds = {e["kind"] for e in tr_rec["network_events"]}
        self.assertIn("slowdown", rec_kinds)
        self.assertIn("speedup", rec_kinds)

        # Rate-limit run produces explicit recovery milestone when a disrupted route succeeds again
        tr_rl = build_simulated_comparison_trace("rate_limit_responses", seed=6401, root_dir=ROOT)
        ms_kinds_rr = {m["kind"] for m in tr_rl["rr"]["milestones"]}
        ms_kinds_ta = {m["kind"] for m in tr_rl["tams"]["milestones"]}
        self.assertIn("rate_limit", ms_kinds_rr | ms_kinds_ta)
        self.assertIn("recovery", ms_kinds_rr | ms_kinds_ta)

        # Non-disruption baseline honestly reports recovery_time_seconds missing/N/A
        tr_bal = build_simulated_comparison_trace("equal_speeds", seed=6401, root_dir=ROOT)
        self.assertFalse(tr_bal["tams"]["recovery_time_available"])
        self.assertIn("recovery_time_seconds", tr_bal["tams"]["missing_metrics"])

    def test_large_sampled_workload_preserves_full_totals(self) -> None:
        tr_big = build_simulated_comparison_trace("large_transfers", seed=6401, max_events=40, root_dir=ROOT)
        self.assertTrue(tr_big["rr"]["events_sampled"])
        self.assertTrue(tr_big["tams"]["events_sampled"])
        self.assertLessEqual(len(tr_big["rr"]["events"]), 40)
        self.assertLessEqual(len(tr_big["tams"]["events"]), 40)
        self.assertGreater(tr_big["rr"]["events_total"], len(tr_big["rr"]["events"]))
        self.assertEqual(tr_big["rr"]["total_chunks"], 64)
        self.assertEqual(tr_big["tams"]["total_bytes"], 128 * 1024 * 1024)
        self.assertEqual(tr_big["tams"]["timeline"][-1]["cum_bytes"], 128 * 1024 * 1024)

    def test_live_mock_idle_separation_and_auth_enforcement(self) -> None:
        idle = build_live_telemetry_snapshot(
            active_status={"active": False, "state": "idle"},
            destinations=[],
        )
        self.assertEqual(idle["mode_class"], "idle")
        self.assertTrue(idle["snapshot_only"])
        self.assertFalse(idle["is_packet_capture"])
        self.assertFalse(idle["has_configured_routes"])
        self.assertIn("per_chunk_latency_ms", idle["missing_metrics"])
        prov_keys = [p["provider"] for p in idle["configured_providers"]]
        for req in ("discord", "telegram", "r2", "seaweedfs"):
            self.assertIn(req, prov_keys)

        mock_act = build_live_telemetry_snapshot(
            active_status={"active": True, "state": "uploading", "mode": "mock", "bytes_uploaded": 4096},
            destinations=[
                {"id": "discord:d1", "provider": "discord", "alias": "d1", "configured": True},
                {"id": "r2:b1", "provider": "r2", "alias": "b1", "configured": True},
            ],
        )
        self.assertEqual(mock_act["mode"], "mock")
        self.assertEqual(mock_act["mode_class"], "mock")
        self.assertFalse(mock_act["is_live"])
        self.assertTrue(mock_act["snapshot_only"])
        self.assertTrue(mock_act["has_configured_routes"])
        by_p = {p["provider"]: p for p in mock_act["configured_providers"]}
        self.assertTrue(by_p["discord"]["configured"])
        self.assertTrue(by_p["r2"]["configured"])
        self.assertFalse(by_p["telegram"]["configured"])

        live_act = build_live_telemetry_snapshot(
            active_status={"active": True, "state": "uploading", "mode": "live"},
            destinations=[],
        )
        self.assertEqual(live_act["mode_class"], "live")
        self.assertTrue(live_act["is_live"])

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            svc = TransferService(
                config_path=base / "m.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "s.json",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
            port = server.server_address[1]
            base_url = f"http://127.0.0.1:{port}"
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                # All visualizer endpoints remain protected behind Admin Auth
                for ep in (
                    "/api/visualizer/scenarios",
                    "/api/visualizer/trace?scenario=one_fast_two_slow",
                    "/api/visualizer/live",
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(f"{base_url}{ep}")
                    self.assertEqual(ctx.exception.code, 401, f"Expected 401 for {ep}")
                    ctx.exception.close()

                with configured_admin_env():
                    cookie = login_admin_cookie(base_url)
                    payload = json.loads(
                        admin_get(
                            f"{base_url}/api/visualizer/trace?scenario=temporary_outage&policy=tams_adaptive&seed=6401",
                            cookie,
                        ).decode("utf-8")
                    )
                    self.assertTrue(payload["ok"])
                    self.assertIn("chart_scales", payload["trace"])
                    self.assertEqual(redact_secrets(json.dumps(payload)), json.dumps(payload))
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_markers_and_secret_hygiene(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        for marker in (
            "vizErrorBanner",
            "vizSampledBanner",
            "vizReducedNote",
            "vizTimelineChart",
            "vizComparisonTable",
            "vizEventScope",
            "vizShowAllEvents",
            "visibilitychange",
            "_vizReducedTimer",
            "_renderTimelineChart",
            "retryVizCurrentMode",
            "Snapshot-only telemetry",
            "not literal packet capture",
        ):
            self.assertIn(marker, html, f"Missing ui_static.html marker: {marker}")
        for marker in (
            ".viz-mode-badge.is-mock",
            ".viz-mode-badge.is-idle",
            ".viz-error-banner",
            ".viz-sampled-banner",
            ".viz-chart-svg",
            ".viz-compare-table",
            ".viz-provider-pills",
        ):
            self.assertIn(marker, css, f"Missing ui_theme.css marker: {marker}")
        for path in (
            ROOT / "src" / "tams" / "network_visualizer.py",
            ROOT / "src" / "tams" / "ui_static.html",
            ROOT / "src" / "tams" / "ui_theme.css",
            Path(__file__),
        ):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(text), text, f"Secret pattern flagged in {path.name}")


if __name__ == "__main__":
    unittest.main()
