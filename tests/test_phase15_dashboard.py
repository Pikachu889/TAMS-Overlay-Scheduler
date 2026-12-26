"""Phase 15 tests: verbatim metric parsing, missing-value honesty, filtering, and export."""

from __future__ import annotations

import csv
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.dashboard import export_records_csv, filter_records, load_saved_evaluation_data
from tams.ui_service import TransferService, make_handler


class TestPhase15Dashboard(unittest.TestCase):
    def test_loads_saved_artifacts_verbatim_without_zero_filling(self) -> None:
        data = load_saved_evaluation_data(ROOT)
        records = data["records"]
        self.assertGreaterEqual(len(records), 11)

        headline = next(r for r in records if r["case_id"] == "live_headline_12mib_resume")
        self.assertEqual(headline["mode"], "live")
        self.assertEqual(headline["bytes_uploaded"], 12_582_912)
        self.assertEqual(headline["bytes_downloaded"], 12_582_912)
        self.assertEqual(headline["bytes_verified"], 12_582_912)
        # Missing metrics in phase8 must remain None, never zero-filled!
        self.assertIsNone(headline["upload_duration_s"])
        self.assertIsNone(headline["download_duration_s"])
        self.assertIn("upload_duration_s", headline["missing_metrics"])

        live_only = filter_records(records, mode="live")
        self.assertTrue(all(r["mode"] == "live" for r in live_only))
        rr_sim = filter_records(records, mode="simulated", policy="rr")
        self.assertTrue(rr_sim and all(r["mode"] == "simulated" and r["policy"] == "rr" for r in rr_sim))

        csv_text = export_records_csv(live_only)
        parsed = list(csv.DictReader(io.StringIO(csv_text)))
        self.assertEqual(len(parsed), len(live_only))
        # Empty string in CSV represents missing value (not "0")
        p8_row = next(r for r in parsed if r["case_id"] == "live_headline_12mib_resume")
        self.assertEqual(p8_row["upload_duration_s"], "")

    def test_dashboard_http_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                from tests._admin_test_helper import admin_get, configured_admin_env, login_admin_cookie

                url = f"http://127.0.0.1:{port}"
                with configured_admin_env():
                    cookie = login_admin_cookie(url)
                    res = json.loads(admin_get(f"{url}/api/dashboard?mode=live&policy=tams", cookie).decode())
                    self.assertTrue(res["records"])
                    self.assertTrue(all(r["mode"] == "live" and r["policy"] == "tams" for r in res["records"]))

                    exp_json = json.loads(admin_get(f"{url}/api/dashboard/export?mode=mock&policy=rr&format=json", cookie).decode())
                    self.assertTrue(all(r["mode"] == "mock" and r["policy"] == "rr" for r in exp_json["records"]))

                    exp_csv = admin_get(f"{url}/api/dashboard/export?mode=simulated&policy=all&format=csv", cookie).decode()
                    self.assertIn("bytes_verified", exp_csv.splitlines()[0])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
