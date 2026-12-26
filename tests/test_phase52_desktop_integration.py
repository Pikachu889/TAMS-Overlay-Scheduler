"""Phase 52 tests: desktop capabilities, folder shortcuts, native notifications, tray flag, UI wiring."""

from __future__ import annotations

import json
import subprocess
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

from tams.desktop import (
    desktop_capabilities,
    resolve_managed_folder,
    send_native_notification,
)
from tams.security import redact_secrets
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


class TestPhase52DesktopIntegration(unittest.TestCase):
    def test_capabilities_across_platforms(self) -> None:
        win = desktop_capabilities("win32")
        self.assertTrue(win["background_transfers"])
        self.assertTrue(win["folder_shortcuts"])
        self.assertIn("tray", win["tray_note"].lower())

        mac = desktop_capabilities("darwin")
        self.assertTrue(mac["background_transfers"])
        self.assertTrue(mac["folder_shortcuts"])
        self.assertFalse(mac["system_tray"])

        lin = desktop_capabilities("linux")
        self.assertTrue(lin["background_transfers"])
        self.assertFalse(lin["system_tray"])

    def test_notification_redaction_and_disabled_toggle(self) -> None:
        disabled = send_native_notification("TAMS", "Done", enabled=False, dry_run=True)
        self.assertTrue(disabled["ok"])
        self.assertFalse(disabled["sent"])
        self.assertEqual(disabled["reason"], "disabled")

        fake_hook = "https://discord.com/api/" + "webhooks/42/" + "topsecretval"
        res = send_native_notification(
            "TAMS\nAlert",
            f"Error on {fake_hook}",
            enabled=True,
            dry_run=True,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["sent"])
        self.assertNotIn("topsecretval", res["message"])
        self.assertNotIn("\n", res["title"])

    def test_desktop_endpoints_and_folder_security(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_dir = base / "runs"
            work_dir.mkdir()
            recent_dir = base / "saved_downloads"
            recent_dir.mkdir()
            unmanaged = base / "outside_dir"
            unmanaged.mkdir()

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=work_dir,
                settings_path=base / "settings.json",
            )
            service.settings_store.record_recent_output_dir(str(recent_dir))

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"

                # 1. Status endpoint returns capabilities, shortcuts, background metadata
                code, st = _req_json(f"{url}/api/desktop/status")
                self.assertEqual(code, 200)
                self.assertTrue(st["ok"])
                self.assertTrue(st["background_transfers"]["continues_when_tab_closed"])
                ids = {s["id"] for s in st["shortcuts"]}
                self.assertTrue({"downloads", "workspace", "data", "recent"}.issubset(ids))
                raw_st = json.dumps(st)
                self.assertEqual(redact_secrets(raw_st), raw_st)

                # 2. Managed folders allowed in dry-run
                for tgt in ("downloads", "workspace", "data"):
                    c, r = _req_json(f"{url}/api/desktop/open_folder", "POST", {"target": tgt, "dry_run": True})
                    self.assertEqual(c, 200, msg=tgt)
                    self.assertTrue(r["ok"])
                    self.assertTrue(r["dry_run"])

                c_rec, r_rec = _req_json(
                    f"{url}/api/desktop/open_folder",
                    "POST",
                    {"target": "recent", "path": str(recent_dir), "dry_run": True},
                )
                self.assertEqual(c_rec, 200)
                self.assertEqual(Path(r_rec["opened"]), recent_dir.resolve())

                # 3. Unknown target, traversal, and unmanaged folder rejected
                c_unk, _ = _req_json(f"{url}/api/desktop/open_folder", "POST", {"target": "system32", "dry_run": True})
                self.assertEqual(c_unk, 400)

                c_trav, _ = _req_json(
                    f"{url}/api/desktop/open_folder",
                    "POST",
                    {"target": "recent", "path": str(recent_dir / ".." / "outside_dir"), "dry_run": True},
                )
                self.assertEqual(c_trav, 400)

                c_unm, _ = _req_json(
                    f"{url}/api/desktop/open_folder",
                    "POST",
                    {"target": "recent", "path": str(unmanaged), "dry_run": True},
                )
                self.assertEqual(c_unm, 403)

                # 4. Test notification honors disabled -> enabled toggle
                c_off, r_off = _req_json(f"{url}/api/desktop/test_notification", "POST", {"dry_run": True})
                self.assertEqual(c_off, 200)
                self.assertFalse(r_off["sent"])
                self.assertEqual(r_off["reason"], "disabled")

                cfg = service.settings_store.load()
                cfg["desktop_notifications"] = True
                service.settings_store.save(cfg)
                c_on, r_on = _req_json(f"{url}/api/desktop/test_notification", "POST", {"dry_run": True})
                self.assertEqual(c_on, 200)
                self.assertTrue(r_on["sent"])
            finally:
                server.shutdown()
                server.server_close()

    def test_launcher_supports_tray_flag(self) -> None:
        res = subprocess.run(
            [sys.executable, "-m", "tams.launcher", "--help"],
            capture_output=True,
            text=True,
            env={**__import__("os").environ, "PYTHONPATH": str(ROOT / "src")},
            timeout=10,
        )
        self.assertEqual(res.returncode, 0)
        self.assertIn("--tray", res.stdout)

    def test_ui_desktop_wiring_and_no_secrets(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        py = (ROOT / "src" / "tams" / "desktop.py").read_text(encoding="utf-8")
        for blob in (html, css, py):
            self.assertEqual(redact_secrets(blob), blob)

        for token in (
            'id="desktopIntegrationCard"',
            'id="desktopCapList"',
            'id="desktopShortcuts"',
            'id="notifPermStatus"',
            "Open Downloads Folder",
            "Send Test Notification",
            "Request Permission",
            "Background mode:",
            "async function loadDesktopStatus()",
            "async function openManagedFolder(",
            "async function requestBrowserNotifPermission()",
            "async function sendTestNotification(",
            "/api/desktop/status",
            "/api/desktop/open_folder",
        ):
            self.assertIn(token, html, msg=f"missing {token}")

        self.assertIn(".desktop-cap-row", css)
        self.assertIn(".shortcut-row", css)


if __name__ == "__main__":
    unittest.main()
