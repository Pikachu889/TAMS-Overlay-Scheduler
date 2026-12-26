"""Phase 43 tests: onboarding persistence, remembered download folder, destination guidance, grouped settings."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import tempfile
import threading
import time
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


def _post_json(url: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestPhase43OnboardingSettings(unittest.TestCase):
    def test_onboarding_persistence_validation_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            store = SettingsStore(path)
            self.assertFalse(store.load()["onboarding_completed"])

            store.save(
                {
                    "default_scheduler": "rr",
                    "preferred_chunk_size_bytes": 1_048_576,
                    "theme": "light",
                    "library_view": "grid",
                    "output_dir": "",
                }
            )
            saved = store.set_onboarding_completed(True)
            self.assertTrue(saved["onboarding_completed"])

            reloaded = SettingsStore(path).load()
            self.assertTrue(reloaded["onboarding_completed"])
            self.assertEqual(reloaded["theme"], "light")
            self.assertEqual(reloaded["library_view"], "grid")
            self.assertEqual(reloaded["default_scheduler"], "rr")

            with self.assertRaises(ValueError):
                store.save({"onboarding_completed": "yes"})

            rst = store.reset()
            self.assertEqual(rst, default_settings())
            self.assertFalse(rst["onboarding_completed"])

    def test_remembered_download_folder_destinations_version_and_ui(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_path = base / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "webhooks": ["PASTE_WEBHOOK_URL_HERE"],
                        "telegram-chat-ids": {"tams-test-1": "-1000000000001"},
                        "telegram-bot-api": [],
                        "cloudflare-r2": {
                            "endpoint_url": "PASTE_R2_ENDPOINT",
                            "bucket": "PASTE_BUCKET",
                            "access_key_id": "PASTE_KEY",
                            "secret_access_key": "PASTE_SECRET",
                        },
                    }
                ),
                encoding="utf-8",
            )
            pref_dir = base / "preferred_downloads"
            service = TransferService(
                config_path=cfg_path,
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

                # 1. Version endpoint returns app info and Python runtime
                ver = json.loads(urllib.request.urlopen(f"{url}/api/version").read().decode())
                for key in ("app", "version", "release_date", "python_version", "mode"):
                    self.assertIn(key, ver)
                    self.assertTrue(ver[key])

                # 2. Destinations include plain-language summaries & unavailable guidance
                dests = json.loads(urllib.request.urlopen(f"{url}/api/destinations").read().decode())["destinations"]
                by_id = {d["id"]: d for d in dests}
                self.assertTrue(by_id["mock:tams-mock-1"]["configured"])
                self.assertIn("Offline local simulator", by_id["mock:tams-mock-1"]["summary"])
                self.assertEqual(by_id["mock:tams-mock-1"]["unavailable_reason"], "")

                for unavail_id in ("discord:tams-test-1", "telegram:tams-test-1", "r2:tams-r2-1"):
                    self.assertFalse(by_id[unavail_id]["configured"])
                    self.assertIn("Unavailable", by_id[unavail_id]["unavailable_reason"])

                # 3. Onboarding completion endpoint persists cleanly
                code_onb, onb = _post_json(f"{url}/api/onboarding/complete", {"completed": True})
                self.assertEqual(code_onb, 200)
                self.assertTrue(onb["onboarding_completed"])

                # 4. Save preferred download folder; Download without explicit output_dir uses it
                code_set, _ = _post_json(
                    f"{url}/api/settings",
                    {
                        "output_dir": str(pref_dir),
                        "onboarding_completed": True,
                    },
                )
                self.assertEqual(code_set, 200)

                src = base / "hello_guide.bin"
                payload = b"G" * 98_304
                src.write_bytes(payload)
                _, started = _post_json(
                    f"{url}/api/start",
                    {
                        "source_path": str(src),
                        "destinations": ["mock:tams-mock-1"],
                        "chunk_size_bytes": 65_536,
                    },
                )
                tid = started["transfer_id"]
                for _ in range(50):
                    if service.history.get_by_id(tid)["state"] == "uploaded":
                        break
                    time.sleep(0.04)

                code_dl, dl = _post_json(f"{url}/api/library/download", {"transfer_id": tid})
                self.assertEqual(code_dl, 200)
                self.assertTrue(dl["verified"])
                self.assertTrue(dl["saved_to_custom_dir"])
                out_path = Path(dl["output_path"])
                self.assertEqual(out_path.parent.resolve(), pref_dir.resolve())
                self.assertEqual(hashlib.sha256(out_path.read_bytes()).hexdigest(), hashlib.sha256(payload).hexdigest())

                # 5. UI markup & secret safety checks
                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                css = urllib.request.urlopen(f"{url}/ui_theme.css").read().decode("utf-8")
                self.assertEqual(redact_secrets(html), html)
                self.assertEqual(redact_secrets(css), css)

                for marker in (
                    'id="welcomeCard"',
                    "runGuidedSampleUpload",
                    "completeOnboarding",
                    "replayOnboarding",
                    "Restore default settings?",
                    'id="settingsGroupTransfers"',
                    'id="settingsGroupAppearance"',
                    'id="settingsGroupGuidance"',
                    'id="settingsGroupAbout"',
                    'id="recentFoldersChips"',
                    'id="destHelpNote"',
                    "dest-unavailable-note",
                    'id="aboutAppVersion"',
                ):
                    self.assertIn(marker, html)
                self.assertIn(".welcome-card", css)
                self.assertIn(".settings-stack", css)
                self.assertIn(".about-grid", css)
                self.assertIsNone(re.search(r"\bprompt\s*\(", html))
                self.assertIsNone(re.search(r"\bconfirm\s*\(", html))
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
