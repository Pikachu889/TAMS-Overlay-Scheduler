"""Phase 76 tests: Adaptive Studio motion and interaction system contracts and safety."""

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


class TestPhase76MotionInteractions(unittest.TestCase):
    def test_all_eight_interactions_wired_reduced_motion_and_secret_free(self) -> None:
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
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{port}"
                js = urllib.request.urlopen(f"{url}/ui_shared.js").read().decode("utf-8")
                css = urllib.request.urlopen(f"{url}/ui_theme.css").read().decode("utf-8")
                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")

                # Zero secrets across served assets & this test file
                self.assertEqual(redact_secrets(js), js)
                self.assertEqual(redact_secrets(css), css)
                self.assertEqual(redact_secrets(html), html)
                self_txt = Path(__file__).read_text(encoding="utf-8")
                self.assertEqual(redact_secrets(self_txt), self_txt)

                # 1. Shared JS motion helpers exported & source_path never added after renderTransferCard
                for sym in (
                    "prefersReducedMotion",
                    "bindToggleSquash",
                    "bindHoldToConfirm",
                    "syncPillGlide",
                    "bindPillGlide",
                    "setButtonProgressState",
                    "animateFlipReorder",
                    "renderHeartIcon",
                ):
                    self.assertIn(sym, js, f"Missing shared JS helper: {sym}")
                self.assertNotIn("source_path", js[js.index("function renderTransferCard"):])

                # 2. CSS keyframes & classes for all 8 effects + supporting polish + reduced motion
                for css_marker in (
                    "tamsToggleSquashOn",
                    "tamsToggleSquashOff",
                    ".hold-confirm-btn",
                    ".hold-ring-progress",
                    ".has-pill-glide",
                    ".pill-glide-indicator",
                    ".handoff-enter",
                    "tamsHandoffFade",
                    'button[data-btn-state="indeterminate"]',
                    'button[data-btn-state="determinate"]',
                    'button[data-btn-state="success"]',
                    'button[data-btn-state="retry"]',
                    "tamsMenuPop",
                    "--menu-origin-x",
                    "--menu-origin-y",
                    ".search-expand-dialog",
                    "tamsSearchExpand",
                    "tamsHeartFill",
                    "tamsHeartRipple",
                    "tamsPanelSlideIn",
                    "tamsSuccessPulse",
                    '[data-reduced-motion="reduce"] .fav-ripple',
                    "prefers-reduced-motion: reduce",
                ):
                    self.assertIn(css_marker, css, f"Missing CSS marker: {css_marker}")

                # 3. HTML wiring for all 8 interactions & accessible alternatives
                for html_marker in (
                    'class="studio-toggle"',
                    'id="setKeyboardShortcuts" type="checkbox" role="switch"',
                    'id="setDesktopNotif" type="checkbox" role="switch"',
                    "bindToggleSquash(document)",
                    "bindHoldToConfirm(",
                    "data-hold-delete-tid",
                    "function _executePermanentDelete(",
                    "function _executeEmptyTrash()",
                    "function syncAllPillGlides()",
                    "bindPillGlide(",
                    "handoff-enter",
                    "skeletonShown",
                    "setButtonProgressState(",
                    "--menu-origin-x",
                    "--menu-origin-y",
                    'id="searchExpandDialog"',
                    'id="searchExpandInput"',
                    'id="searchExpandList"',
                    "_searchExpandSeq",
                    "_searchExpandAbort",
                    "renderHeartIcon(",
                    "is-heart-animating",
                    "animateFlipReorder(",
                ):
                    self.assertIn(html_marker, html, f"Missing HTML marker: {html_marker}")

                # Zero native blocking prompt() / confirm()
                self.assertIsNone(re.search(r"\bprompt\s*\(", html))
                self.assertIsNone(re.search(r"\bconfirm\s*\(", html))
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
