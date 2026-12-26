"""Phase 70 tests: Interactive Network Visualizer (trace invariance, sim vs live, sampling, API, UI)."""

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

from tams.network_sim import SCENARIOS, run_simulated_transfer
from tams.network_visualizer import (
    build_live_telemetry_snapshot,
    build_simulated_comparison_trace,
    list_visualizer_scenarios,
)
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


class TestPhase70NetworkVisualizer(unittest.TestCase):
    def test_record_trace_preserves_exact_determinism(self) -> None:
        sc = SCENARIOS["rate_limit_responses"]
        base_r = run_simulated_transfer(sc, "tams_adaptive", seed=6401, record_trace=False)
        tr_r = run_simulated_transfer(sc, "tams_adaptive", seed=6401, record_trace=True)
        self.assertEqual(base_r.completion_time_s, tr_r.completion_time_s)
        self.assertEqual(base_r.goodput_mbps, tr_r.goodput_mbps)
        self.assertEqual(base_r.retry_count, tr_r.retry_count)
        self.assertEqual(base_r.per_route_bytes, tr_r.per_route_bytes)
        self.assertTrue(tr_r.integrity_verified)
        self.assertEqual(base_r.trace_events, [])
        self.assertGreater(len(tr_r.trace_events), 0)

    def test_simulated_comparison_traces_faults_and_large_workload_sampling(self) -> None:
        scens = list_visualizer_scenarios(ROOT)
        self.assertEqual(len(scens), 10)
        one_fast = next(s for s in scens if s["scenario_id"] == "one_fast_two_slow")
        self.assertIsNotNone(one_fast["saved_benchmark"])

        for sid in ("one_fast_two_slow", "sudden_slowdown", "temporary_outage", "rate_limit_responses", "route_recovery"):
            tr = build_simulated_comparison_trace(sid, seed=6401, root_dir=ROOT)
            self.assertEqual(tr["mode"], "simulated")
            self.assertFalse(tr["is_live"])
            self.assertEqual(tr["mode_badge"], "SIMULATED EXPERIMENT")
            self.assertTrue(tr["rr"]["integrity_verified"])
            self.assertTrue(tr["tams"]["integrity_verified"])
            self.assertGreater(tr["duration_max_s"], 0.0)
            if sid in ("sudden_slowdown", "temporary_outage", "route_recovery"):
                self.assertGreater(len(tr["network_events"]), 0)

        # Large transfer (128 MiB) sampling respects max_events cap
        tr_big = build_simulated_comparison_trace("large_transfers", seed=6401, max_events=40, root_dir=ROOT)
        self.assertTrue(tr_big["rr"]["events_sampled"])
        self.assertLessEqual(len(tr_big["rr"]["events"]), 40)
        self.assertEqual(tr_big["rr"]["total_chunks"], 64)
        self.assertEqual(tr_big["tams"]["total_bytes"], 128 * 1024 * 1024)

    def test_live_telemetry_snapshot_strictly_separated_from_simulated(self) -> None:
        idle = build_live_telemetry_snapshot(
            active_status={"active": False, "state": "idle"},
            destinations=[{"id": "discord:tams-test-1", "provider": "discord", "alias": "tams-test-1", "configured": True, "max_chunk_mib": 8}],
        )
        self.assertEqual(idle["mode"], "live")
        self.assertEqual(idle["mode_badge"], "IDLE (LIVE VIEW)")
        self.assertFalse(idle["active"])

        active_live = build_live_telemetry_snapshot(
            active_status={
                "active": True,
                "state": "uploading",
                "mode": "live",
                "filename": "C:\\secret_path\\demo.bin",
                "per_destination_chunks": {"discord:tams-test-1": 5},
                "cooldowns": {"discord:tams-test-1": "active"},
                "throughput_mbps": 12.5,
                "bytes_uploaded": 1_310_720,
            },
            destinations=[{"id": "discord:tams-test-1", "provider": "discord", "alias": "tams-test-1", "configured": True, "max_chunk_mib": 8}],
        )
        self.assertTrue(active_live["is_live"])
        self.assertEqual(active_live["mode_badge"], "LIVE TELEMETRY")
        self.assertEqual(active_live["filename"], "demo.bin")
        self.assertNotIn("secret_path", json.dumps(active_live))
        self.assertEqual(active_live["nodes"][0]["chunks_sent"], 5)

    def test_http_api_roundtrip_and_ui_markers(self) -> None:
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
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                from tests._admin_test_helper import admin_get, configured_admin_env, login_admin_cookie

                base_url = f"http://127.0.0.1:{port}"
                with configured_admin_env():
                    cookie = login_admin_cookie(base_url)
                    sd = json.loads(admin_get(f"{base_url}/api/visualizer/scenarios", cookie).decode("utf-8"))
                    self.assertTrue(sd["ok"])
                    self.assertEqual(len(sd["scenarios"]), 10)

                    td = json.loads(
                        admin_get(
                            f"{base_url}/api/visualizer/trace?scenario=rate_limit_responses&policy=tams_adaptive&seed=6401",
                            cookie,
                        ).decode("utf-8")
                    )
                    self.assertTrue(td["ok"])
                    self.assertEqual(td["trace"]["mode"], "simulated")
                    self.assertGreater(td["trace"]["rr"]["rate_limited_attempts"], 0)

                    ld = json.loads(admin_get(f"{base_url}/api/visualizer/live", cookie).decode("utf-8"))
                    self.assertTrue(ld["ok"])
                    self.assertEqual(ld["snapshot"]["mode"], "live")

                    bad_req = urllib.request.Request(
                        f"{base_url}/api/visualizer/trace?scenario=does_not_exist",
                        headers={"Cookie": cookie},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(bad_req)
                    self.assertEqual(ctx.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()

        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        # Strictly inside Admin Workspace (after #adminViewExperiments, not in #wsUser)
        user_slice = html[: html.index('id="wsAdmin"')]
        self.assertNotIn("adminNetworkVisualizerCard", user_slice)
        for marker in (
            "adminNetworkVisualizerCard",
            "Interactive Network Visualizer",
            "SIMULATED EXPERIMENT",
            "btnVizPlay",
            "btnVizReplay",
            "vizSpeed",
            "vizScrubber",
            "vizPaneRR",
            "vizPaneTams",
            "vizEventsFeed",
            "/api/visualizer/scenarios",
            "/api/visualizer/trace",
            "/api/visualizer/live",
        ):
            self.assertIn(marker, html, f"Missing UI marker: {marker}")
        self.assertIn('[data-reduced-motion="reduce"] .viz-packet', css)

        for path in (
            ROOT / "src" / "tams" / "network_visualizer.py",
            ROOT / "src" / "tams" / "ui_theme.css",
            ROOT / "docs" / "agent_handoff.md",
            Path(__file__),
        ):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(text), text, f"Secret pattern flagged in {path.name}")


if __name__ == "__main__":
    unittest.main()
