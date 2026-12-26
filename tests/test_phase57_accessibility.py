"""Phase 57 tests: accessibility (keyboard nav, focus states, SR labels, reduced motion, responsive)."""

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

from tams.security import redact_secrets
from tams.settings import ALLOWED_REDUCED_MOTION, SettingsStore, default_settings
from tams.ui_service import TransferService, make_handler


def _req_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestPhase57Accessibility(unittest.TestCase):
    def test_reduced_motion_setting_and_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            settings_path = base / "settings.json"
            store = SettingsStore(settings_path)
            self.assertEqual(default_settings()["reduced_motion"], "system")
            self.assertEqual(ALLOWED_REDUCED_MOTION, ("system", "reduce", "normal"))

            saved = store.set_reduced_motion("reduce")
            self.assertEqual(saved["reduced_motion"], "reduce")
            self.assertEqual(SettingsStore(settings_path).load()["reduced_motion"], "reduce")

            with self.assertRaises(ValueError):
                store.set_reduced_motion("bounce")
            self.assertEqual(SettingsStore(settings_path).load()["reduced_motion"], "reduce")

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=settings_path,
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"
                c_ok, r_ok = _req_json(
                    f"{url}/api/settings/reduced_motion", "POST", {"reduced_motion": "normal"}
                )
                self.assertEqual(c_ok, 200)
                self.assertEqual(r_ok["reduced_motion"], "normal")
                self.assertEqual(SettingsStore(settings_path).load()["reduced_motion"], "normal")

                c_bad, _ = _req_json(
                    f"{url}/api/settings/reduced_motion", "POST", {"reduced_motion": "invalid"}
                )
                self.assertEqual(c_bad, 400)
                self.assertEqual(SettingsStore(settings_path).load()["reduced_motion"], "normal")

                _, r_reset = _req_json(f"{url}/api/settings/reset", "POST", {})
                self.assertEqual(r_reset["settings"]["reduced_motion"], "system")
            finally:
                server.shutdown()
                server.server_close()

    def test_keyboard_aria_focus_trap_and_sr_markup(self) -> None:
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
                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                css = urllib.request.urlopen(f"{url}/ui_theme.css").read().decode("utf-8")

                self.assertEqual(redact_secrets(html), html)
                self.assertEqual(redact_secrets(css), css)

                for marker in (
                    '<main id="mainContent" class="main-col" tabindex="-1">',
                    'id="srAnnouncer" class="sr-only" role="status" aria-live="polite" aria-atomic="true"',
                    'id="wsBtnUser" type="button" class="sec" onclick="switchWorkspace(\'user\')" hidden>Back to User Workspace',
                    'id="wsBtnAdmin" type="button" class="sec" onclick="switchWorkspace(\'admin\')">Admin Studio',
                    'aria-controls="appSidebar" aria-expanded="true"',
                    "_sidebar.setAttribute('aria-modal', 'true')",
                    "_trapFocusInContainer(_sidebar, e)",
                    'id="tab-upload" class="nav-item" type="button" role="tab" tabindex="0"',
                    'id="tab-library" class="nav-item" type="button" role="tab" tabindex="-1"',
                    'id="admin-tab-overview" class="nav-item" type="button" role="tab" tabindex="0"',
                    'id="admin-tab-providers" class="nav-item" type="button" role="tab" tabindex="-1"',
                    'aria-label="Choose files to upload"',
                    'aria-label="Import manifest JSON file"',
                    "onclick=\"document.getElementById('importManifestInput').click()\"",
                    'aria-haspopup="menu"',
                    'id="tamsDialogInput" type="text" aria-label="Dialog input value"',
                    'id="tamsDialogSelect" class="dialog-select" aria-label="Dialog selection"',
                    'id="setReducedMotion"',
                    "function applyReducedMotion(",
                    "function announceSr(",
                    "function _trapFocusInContainer(",
                    "_trapFocusInContainer(document.getElementById('shortcutsModal'), e)",
                    "_trapFocusInContainer(document.getElementById('previewModal'), e)",
                    "_trapFocusInContainer(document.getElementById('libDetails'), e)",
                    '<caption class="sr-only">',
                    '<th scope="col">',
                ):
                    self.assertIn(marker, html, msg=f"missing HTML marker: {marker}")

                for css_marker in (
                    ".sr-only",
                    'main[tabindex="-1"]:focus',
                    "[data-reduced-motion=\"reduce\"]",
                    "@media (prefers-reduced-motion: reduce)",
                    "@media (forced-colors: active)",
                    "width: min(440px, 100vw);",
                    "width: min(460px, calc(100vw - 24px));",
                    "overflow-x: auto;",
                ):
                    self.assertIn(css_marker, css, msg=f"missing CSS marker: {css_marker}")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
