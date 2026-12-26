"""Phase 32 tests: shared UI abstraction module serving and Admin/User reuse."""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


class TestPhase32Abstractions(unittest.TestCase):
    def test_shared_js_served_secret_free_and_referenced(self) -> None:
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
                js = urllib.request.urlopen(f"{url}/ui_shared.js").read().decode("utf-8")
                self.assertEqual(redact_secrets(js), js)
                for symbol in (
                    "formatBytes",
                    "formatDate",
                    "formatEta",
                    "renderStatusBadge",
                    "normalizeProgress",
                    "renderProviderSummaryRows",
                ):
                    self.assertIn(symbol, js)

                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                self.assertIn('<script src="/ui_shared.js"></script>', html)
                self.assertIn("window.TamsShared.renderStatusBadge", html)
                self.assertIn("window.TamsShared.formatBytes", html)
                self.assertIn("window.TamsShared.renderProviderSummaryRows", html)
                self.assertIn("adminProviderTable", html)
                self.assertIn("adminLoginGate", html)
                self.assertIn("btnAdminLogout", html)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
