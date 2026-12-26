"""Phase 27 tests: User vs Admin workspace separation, shared nav, and non-regression."""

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

from tams.ui_service import TransferService, make_handler


class TestPhase27Workspaces(unittest.TestCase):
    def test_workspace_isolation_navigation_and_notice(self) -> None:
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
                html = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode("utf-8")
                # Shared nav + tabs + keyboard arrows
                for marker in (
                    'role="tablist"',
                    'id="tab-upload"',
                    'id="tab-library"',
                    'id="tab-activity"',
                    'id="wsBtnUser"',
                    'id="wsBtnAdmin"',
                    'id="wsUser"',
                    'id="wsAdmin" hidden',
                    'id="viewUpload"',
                    'id="viewLibrary"',
                    'id="viewActivity"',
                    "ArrowRight",
                    "ArrowLeft",
                    "renderStatusBadge",
                    "adminLoginGate",
                    "adminProtectedContent",
                ):
                    self.assertIn(marker, html)

                # Confirm experiment/admin controls live inside wsAdmin, NOT inside viewUpload
                upload_start = html.index('id="viewUpload"')
                upload_end = html.index('id="viewLibrary"')
                upload_slice = html[upload_start:upload_end]
                self.assertNotIn("verifyRoundTrip", upload_slice)
                self.assertNotIn("dashTable", upload_slice)
                self.assertNotIn("storageSummary", upload_slice)

                admin_slice = html[html.index('id="wsAdmin"'):]
                self.assertIn("verifyRoundTrip", admin_slice)
                self.assertIn("dashTable", admin_slice)
                self.assertIn("storageSummary", admin_slice)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
