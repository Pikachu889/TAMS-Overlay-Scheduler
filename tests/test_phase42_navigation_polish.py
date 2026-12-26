"""Phase 42 tests: navigation cohesion, breadcrumbs, toasts, skeletons, DPI scaling, and secret safety."""

from __future__ import annotations

import re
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


class TestPhase42NavigationPolish(unittest.TestCase):
    def test_icons_breadcrumbs_toasts_skeletons_and_dpi_scaling(self) -> None:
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
                css = urllib.request.urlopen(f"{url}/ui_theme.css").read().decode("utf-8")
                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")

                # Secret safety
                self.assertEqual(redact_secrets(js), js)
                self.assertEqual(redact_secrets(css), css)
                self.assertEqual(redact_secrets(html), html)

                # Shared JS skeleton helpers & expanded consistent icons
                for sym in (
                    "renderSkeletonRows",
                    "renderSkeletonCards",
                    "renderSkeletonList",
                    "brand:",
                    "list:",
                    "grid:",
                    "refresh:",
                    "sun:",
                    "moon:",
                    "chevron:",
                    "check:",
                    "alert:",
                    "info:",
                    "download:",
                ):
                    self.assertIn(sym, js)

                # CSS: DPI scaling, breadcrumbs, toasts, skeletons, brand mark & reduced motion
                for marker in (
                    "font-size: 100%;",
                    "minmax(14rem, 15.5rem)",
                    ".brand-mark",
                    ".breadcrumb",
                    ".breadcrumb-link",
                    ".breadcrumb-current",
                    ".btn-link",
                    ".toast-stack",
                    ".toast",
                    "tamsToastIn",
                    ".skeleton-line",
                    ".skeleton-card",
                    ".skeleton-list",
                    "tamsSkeletonPulse",
                    "@media (max-width: 900px)",
                    "@media (prefers-reduced-motion: reduce)",
                ):
                    self.assertIn(marker, css)

                # HTML: breadcrumb nav, toast stack, skeletons, cohesive button-links & brand mark
                for marker in (
                    'id="appBreadcrumb"',
                    'aria-label="Breadcrumb"',
                    "updateBreadcrumb",
                    'id="toastStack"',
                    'role="region"',
                    "showToast",
                    "renderSkeletonRows",
                    "renderSkeletonCards",
                    "renderSkeletonList",
                    "brand-mark",
                    'class="btn-link"',
                    'data-icon="list"',
                    'data-icon="grid"',
                ):
                    self.assertIn(marker, html)

                # Zero native blocking prompt()/confirm()
                self.assertIsNone(re.search(r"\bprompt\s*\(", html))
                self.assertIsNone(re.search(r"\bconfirm\s*\(", html))
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
