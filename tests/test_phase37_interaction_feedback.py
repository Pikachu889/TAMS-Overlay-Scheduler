"""Phase 37 tests: restrained transitions, contextual dialogs, loading states, actionable errors, and icons."""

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


class TestPhase37InteractionFeedback(unittest.TestCase):
    def test_dialogs_loading_errors_empty_states_icons_and_motion(self) -> None:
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

                # Shared JS exports
                for sym in ("formatActionableError", "renderIcon", "nav-icon"):
                    self.assertIn(sym, js)

                # CSS motion, feedback bar, icon & reduced-motion rules
                for marker in (
                    "tamsDialogIn",
                    "tamsViewFade",
                    ".sidebar-status",
                    ".feedback-bar",
                    ".banner-close",
                    ".banner-next",
                    ".nav-icon",
                    "scroll-behavior: auto !important;",
                ):
                    self.assertIn(marker, css)

                # Accessible contextual modal dialog & zero native blocking prompt()/confirm()
                for marker in (
                    'id="tamsDialogBackdrop"',
                    'role="dialog"',
                    'aria-modal="true"',
                    "openConfirmDialog",
                    "openPromptDialog",
                    "Escape",
                    "prevFocus.focus()",
                    "setButtonLoading",
                    "aria-busy",
                    "window.TamsShared.renderLoadingState",
                    "window.TamsShared.formatActionableError",
                    "aria-invalid",
                    "No matching files",
                    "No saved runs match this filter",
                    'id="sidebarLiveStatus"',
                    "nav-icon-slot",
                    "window.TamsShared.renderIcon",
                ):
                    self.assertIn(marker, html)

                # Ensure blocking native prompt()/confirm() calls are gone
                self.assertIsNone(re.search(r"\bprompt\s*\(", html))
                self.assertIsNone(re.search(r"\bconfirm\s*\(", html))

                # Global feedback bar appears before wsUser so feedback is visible on all pages
                self.assertLess(html.index('id="statusBanner"'), html.index('id="wsUser"'))
                self.assertLess(html.index('id="errorBanner"'), html.index('id="wsUser"'))
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
