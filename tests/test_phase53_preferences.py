"""Phase 53 tests: density, keyboard shortcuts toggle, legacy migration, partial setters, UI wiring."""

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
from tams.settings import SettingsStore, default_settings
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


class TestPhase53Preferences(unittest.TestCase):
    def test_defaults_legacy_migration_validation_and_partial_setters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tams_settings.json"
            # Pre-Phase 53 file without density or keyboard_shortcuts_enabled
            path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "default_scheduler": "rr",
                        "preferred_chunk_size_bytes": 1_048_576,
                        "theme": "light",
                        "output_dir": "",
                        "desktop_notifications": True,
                        "locale": "en",
                        "library_view": "grid",
                    }
                ),
                encoding="utf-8",
            )
            store = SettingsStore(path)
            loaded = store.load()
            self.assertEqual(loaded["density"], "comfortable")
            self.assertTrue(loaded["keyboard_shortcuts_enabled"])
            self.assertEqual(loaded["theme"], "light")
            self.assertTrue(loaded["desktop_notifications"])
            self.assertEqual(loaded["library_view"], "grid")

            # Partial setters preserve all other fields
            after_density = store.set_density("compact")
            self.assertEqual(after_density["density"], "compact")
            self.assertEqual(after_density["theme"], "light")
            self.assertTrue(after_density["desktop_notifications"])

            after_sc = store.set_keyboard_shortcuts_enabled(False)
            self.assertFalse(after_sc["keyboard_shortcuts_enabled"])
            self.assertEqual(after_sc["density"], "compact")
            self.assertEqual(after_sc["library_view"], "grid")

            # Restart simulation
            reloaded = SettingsStore(path).load()
            self.assertEqual(reloaded["density"], "compact")
            self.assertFalse(reloaded["keyboard_shortcuts_enabled"])

            # Invalid values rejected without overwriting valid saved state
            for bad in (
                {"density": "tiny"},
                {"keyboard_shortcuts_enabled": "yes"},
                {"keyboard_shortcuts_enabled": 1},
            ):
                with self.assertRaises(ValueError):
                    store.save({**reloaded, **bad})
            self.assertEqual(SettingsStore(path).load(), reloaded)

            # Reset restores defaults
            reset_vals = store.reset()
            self.assertEqual(reset_vals, default_settings())
            self.assertEqual(reset_vals["density"], "comfortable")
            self.assertTrue(reset_vals["keyboard_shortcuts_enabled"])

    def test_preferences_http_endpoints(self) -> None:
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

                code, cur = _req_json(f"{url}/api/settings")
                self.assertEqual(code, 200)
                self.assertEqual(cur["settings"]["density"], "comfortable")
                self.assertTrue(cur["settings"]["keyboard_shortcuts_enabled"])

                # Save full settings with custom output_dir, density, shortcuts, notifications
                out_dir = str(base / "dl")
                c_save, r_save = _req_json(
                    f"{url}/api/settings",
                    "POST",
                    {
                        "default_scheduler": "rr",
                        "preferred_chunk_size_bytes": 1_048_576,
                        "theme": "light",
                        "output_dir": out_dir,
                        "recent_output_dirs": [out_dir],
                        "desktop_notifications": True,
                        "density": "compact",
                        "keyboard_shortcuts_enabled": False,
                    },
                )
                self.assertEqual(c_save, 200)
                self.assertEqual(r_save["settings"]["density"], "compact")
                self.assertFalse(r_save["settings"]["keyboard_shortcuts_enabled"])

                # Partial endpoints
                c_d, r_d = _req_json(f"{url}/api/settings/density", "POST", {"density": "comfortable"})
                self.assertEqual(c_d, 200)
                self.assertEqual(r_d["density"], "comfortable")
                self.assertEqual(r_d["settings"]["theme"], "light")
                self.assertEqual(r_d["settings"]["recent_output_dirs"], [out_dir])

                c_theme, r_theme = _req_json(f"{url}/api/settings/theme", "POST", {"theme": "system"})
                self.assertEqual(c_theme, 200)
                self.assertEqual(r_theme["theme"], "system")
                self.assertEqual(r_theme["settings"]["recent_output_dirs"], [out_dir])
                self.assertEqual(service.settings_store.load()["theme"], "system")
                c_bad_theme, _ = _req_json(f"{url}/api/settings/theme", "POST", {"theme": "automatic"})
                self.assertEqual(c_bad_theme, 400)
                self.assertEqual(service.settings_store.load()["theme"], "system")

                c_dbad, _ = _req_json(f"{url}/api/settings/density", "POST", {"density": "ultra"})
                self.assertEqual(c_dbad, 400)

                c_s, r_s = _req_json(
                    f"{url}/api/settings/shortcuts", "POST", {"keyboard_shortcuts_enabled": True}
                )
                self.assertEqual(c_s, 200)
                self.assertTrue(r_s["keyboard_shortcuts_enabled"])

                c_sbad, _ = _req_json(
                    f"{url}/api/settings/shortcuts", "POST", {"keyboard_shortcuts_enabled": "nope"}
                )
                self.assertEqual(c_sbad, 400)

                c_rst, r_rst = _req_json(f"{url}/api/settings/reset", "POST", {})
                self.assertEqual(c_rst, 200)
                self.assertEqual(r_rst["settings"], default_settings())
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_preferences_wiring_and_no_secrets(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        py = (ROOT / "src" / "tams" / "settings.py").read_text(encoding="utf-8")

        for blob in (html, css, py):
            self.assertEqual(redact_secrets(blob), blob)

        for token in (
            'id="setDensity"',
            'id="setKeyboardShortcuts"',
            'id="settingsGroupShortcuts"',
            'id="shortcutsModalBackdrop"',
            'id="settingsShortcutsBody"',
            'id="modalShortcutsBody"',
            "const _SHORTCUT_DEFS =",
            "function applyDensity(",
            "function applyShortcutsEnabled(",
            "function openShortcutsModal()",
            "function closeShortcutsModal()",
            "recent_output_dirs: window._recentOutputDirs",
            "keyboard_shortcuts_enabled: chosenShortcuts",
            "density: chosenDensity",
        ):
            self.assertIn(token, html, msg=f"missing {token}")

        self.assertIn('[data-density="compact"]', css)
        self.assertIn("kbd.kbd-key", css)
        self.assertIn(".shortcuts-table", css)


if __name__ == "__main__":
    unittest.main()
