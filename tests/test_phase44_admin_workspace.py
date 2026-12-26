"""Phase 44 tests: professional Admin workspace summaries, separate bytes, mode clarity, on-demand details."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


def _post_json(url: str, payload: dict) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


class TestPhase44AdminWorkspace(unittest.TestCase):
    def test_admin_summary_separate_bytes_usage_and_markup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"

                # Seed and complete one mock upload + download
                src = base / "admin_sample.bin"
                payload = b"M" * 131_072
                src.write_bytes(payload)
                started = _post_json(
                    f"{url}/api/start",
                    {
                        "source_path": str(src),
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                        "chunk_size_bytes": 65_536,
                    },
                )
                tid = started["transfer_id"]
                for _ in range(50):
                    if service.history.get_by_id(tid)["state"] == "uploaded":
                        break
                    time.sleep(0.04)

                dl = _post_json(f"{url}/api/library/download", {"transfer_id": tid})
                self.assertTrue(dl["verified"])

                # 1. Verify /api/admin/summary separates bytes, usage, and evaluation modes
                from tests._admin_test_helper import admin_get, configured_admin_env, login_admin_cookie

                with configured_admin_env():
                    cookie = login_admin_cookie(url)
                    raw_sum = admin_get(f"{url}/api/admin/summary", cookie).decode("utf-8")
                self.assertEqual(redact_secrets(raw_sum), raw_sum)
                summary = json.loads(raw_sum)

                self.assertEqual(summary["local_transfer_count"], 1)
                self.assertEqual(summary["local_bytes_uploaded"], len(payload))
                self.assertEqual(summary["local_bytes_downloaded"], len(payload))
                self.assertEqual(summary["local_bytes_verified"], len(payload))

                provs = {p["provider"]: p for p in summary["providers"]}
                self.assertIn("mock", provs)
                self.assertEqual(provs["mock"]["status"], "available")
                self.assertGreaterEqual(provs["mock"]["chunks_recorded"], 2)
                self.assertEqual(provs["mock"]["transfers_using"], 1)

                ec = summary["evaluation_counts"]
                self.assertGreater(ec["live"], 0)
                self.assertGreater(ec["simulated"] + ec["mock"], 0)
                eb = summary["evaluation_bytes"]
                self.assertGreater(eb["uploaded"], 0)
                self.assertGreater(eb["downloaded"], 0)
                self.assertGreater(eb["verified"], 0)
                self.assertIn("live", summary["evaluation_by_mode"])
                self.assertIn("simulated_or_mock", summary["evaluation_by_mode"])

                # 2. Verify UI markup & uncluttered Admin sub-pages
                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                js = urllib.request.urlopen(f"{url}/ui_shared.js").read().decode("utf-8")
                css = urllib.request.urlopen(f"{url}/ui_theme.css").read().decode("utf-8")
                self.assertEqual(redact_secrets(html), html)
                self.assertEqual(redact_secrets(js), js)
                self.assertEqual(redact_secrets(css), css)

                for sym in ("renderModeBadge", "summarizeComparison", "renderProviderSummaryRows"):
                    self.assertIn(sym, js)
                for cls in (".byte-strip", ".compare-grid", ".compare-card", ".report-filter-bar"):
                    self.assertIn(cls, css)

                ov_slice = html[html.index('id="adminViewOverview"') : html.index('id="adminViewProviders"')]
                self.assertNotIn('id="dashTable"', ov_slice)
                self.assertNotIn('id="adminProviderTable"', ov_slice)
                self.assertNotIn('id="chunkGrid"', ov_slice)
                for id_mark in ('id="ovBytesUploaded"', 'id="ovBytesDownloaded"', 'id="ovBytesVerified"'):
                    self.assertIn(id_mark, ov_slice)

                prov_slice = html[html.index('id="adminViewProviders"') : html.index('id="adminViewExperiments"')]
                self.assertIn("Recorded Usage", prov_slice)
                self.assertIn('<details class="diag-details">', prov_slice)
                self.assertIn('id="chunkGrid"', prov_slice)

                exp_slice = html[html.index('id="adminViewExperiments"') : html.index('id="adminViewReports"')]
                self.assertIn('id="expComparisonGrid"', exp_slice)
                self.assertIn('id="expByteStrip"', exp_slice)
                self.assertIn('id="expScopeBadge"', exp_slice)
                self.assertIn('id="expDetailsTable"', exp_slice)
                self.assertIn("Detailed run-by-run metrics (on demand)", exp_slice)
                self.assertLess(exp_slice.index('id="expDetailsTable"'), exp_slice.index('id="dashTable"'))

                rep_slice = html[html.index('id="adminViewReports"') : html.index('id="toastStack"')]
                self.assertIn('id="reportSvg"', rep_slice)
                self.assertIn('id="reportMetricsSummary"', rep_slice)
                self.assertIn('id="repMode"', rep_slice)
                self.assertIn('id="repPolicy"', rep_slice)
                self.assertIn('id="dashExportCsv"', rep_slice)
                self.assertIn('id="dashExportMd"', rep_slice)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
