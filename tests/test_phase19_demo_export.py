"""Phase 19 tests: demo workspace generation and verbatim Markdown report export."""

from __future__ import annotations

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

from tams.demo_workspace import export_markdown_report, setup_demo_workspace
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


class TestPhase19DemoAndReport(unittest.TestCase):
    def test_demo_workspace_creates_samples_and_clean_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "demo-ws"
            res = setup_demo_workspace(ws)
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["samples"]), 3)
            for s in res["samples"]:
                p = Path(s["path"])
                self.assertTrue(p.is_file())
                self.assertEqual(p.stat().st_size, s["size_bytes"])

            cfg_raw = Path(res["config_path"]).read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(cfg_raw), cfg_raw)
            cfg = json.loads(cfg_raw)
            self.assertEqual(len(cfg["presets"]), 3)

    def test_markdown_report_labels_scope_and_missing_metrics(self) -> None:
        md = export_markdown_report(ROOT, mode="live", policy="tams", run_label="Demo Check")
        self.assertIn("# Demo Check", md)
        self.assertIn("`mode=live`", md)
        self.assertIn("live_headline_12mib_resume", md)
        self.assertIn("12582912", md)
        self.assertIn("—", md)
        self.assertIn("upload_duration_s", md)
        self.assertIn("not designed for storage", md)
        self.assertEqual(redact_secrets(md), md)

    def test_demo_http_endpoints(self) -> None:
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
                from tests._admin_test_helper import admin_get, configured_admin_env, login_admin_cookie

                url = f"http://127.0.0.1:{port}"
                with configured_admin_env():
                    cookie = login_admin_cookie(url)
                    md_text = admin_get(f"{url}/api/demo/report?mode=simulated&policy=rr&label=SimRR", cookie).decode("utf-8")
                self.assertIn("# SimRR", md_text)
                self.assertIn("`simulated`", md_text)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
