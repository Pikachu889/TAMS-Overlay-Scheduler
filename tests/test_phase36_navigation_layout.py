"""Phase 36 tests: sidebar navigation, dedicated Settings, Admin sub-pages, and expandable diagnostics."""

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


class TestPhase36NavigationLayout(unittest.TestCase):
    def test_sidebar_settings_admin_subpages_and_diagnostics(self) -> None:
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
                css = urllib.request.urlopen(f"{url}/ui_theme.css").read().decode("utf-8")
                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")

                # Secret safety
                self.assertEqual(redact_secrets(css), css)
                self.assertEqual(redact_secrets(html), html)

                # Phase 36 layout classes in CSS
                for marker in (
                    ".app-shell",
                    ".sidebar",
                    ".main-col",
                    ".page-header",
                    ".overview-grid",
                    ".diag-details",
                    ".filter-bar",
                ):
                    self.assertIn(marker, css)

                # Compact sidebar + User tabs (Upload, Library, Activity, Settings)
                for marker in (
                    'class="app-shell"',
                    'class="sidebar"',
                    'id="userTabs"',
                    'id="adminTabs"',
                    'id="tab-upload"',
                    'id="tab-library"',
                    'id="tab-activity"',
                    'id="tab-settings"',
                    'id="viewSettings"',
                    'id="admin-tab-overview"',
                    'id="admin-tab-providers"',
                    'id="admin-tab-experiments"',
                    'id="admin-tab-reports"',
                    'id="adminViewOverview"',
                    'id="adminViewProviders"',
                    'id="adminViewExperiments"',
                    'id="adminViewReports"',
                    "ArrowDown",
                    "ArrowUp",
                    "ArrowRight",
                    "ArrowLeft",
                    "Home",
                    "End",
                ):
                    self.assertIn(marker, html)

                # Dedicated Settings view houses preference controls
                settings_start = html.index('id="viewSettings"')
                settings_end = html.index('id="wsAdmin"')
                settings_slice = html[settings_start:settings_end]
                for ctrl in ('id="setScheduler"', 'id="setChunkSize"', 'id="setTheme"', 'id="setOutputDir"'):
                    self.assertIn(ctrl, settings_slice)

                # Admin Overview is concise and links to detailed pages (no full tables/chunk grids)
                ov_start = html.index('id="adminViewOverview"')
                ov_end = html.index('id="adminViewProviders"')
                ov_slice = html[ov_start:ov_end]
                self.assertIn("switchAdminView('providers')", ov_slice)
                self.assertIn("switchAdminView('experiments')", ov_slice)
                self.assertIn("switchAdminView('reports')", ov_slice)
                self.assertNotIn('id="dashTable"', ov_slice)
                self.assertNotIn('id="adminProviderTable"', ov_slice)
                self.assertNotIn('id="chunkGrid"', ov_slice)

                # Expandable diagnostic details in Upload and Providers
                upload_slice = html[html.index('id="viewUpload"') : html.index('id="viewLibrary"')]
                self.assertIn('<details class="diag-details">', upload_slice)
                providers_slice = html[html.index('id="adminViewProviders"') : html.index('id="adminViewExperiments"')]
                self.assertIn('<details class="diag-details">', providers_slice)
                self.assertIn('id="chunkGrid"', providers_slice)

                # Navigation functions must preserve selection (never call clearSelectedFiles)
                nav_start = html.index("function switchWorkspace(ws)")
                nav_end = html.index("function refreshAdminOverview()")
                nav_slice = html[nav_start:nav_end]
                self.assertNotIn("clearSelectedFiles", nav_slice)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
