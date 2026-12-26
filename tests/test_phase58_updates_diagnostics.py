"""Phase 58 tests: version display, release info, and secret-free diagnostic exports."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.diagnostics import DIAGNOSTIC_SCHEMA_VERSION
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


class TestPhase58UpdatesAndDiagnostics(unittest.TestCase):
    def test_version_and_secret_free_diagnostics_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_hook = "https://discord.com/api/webhooks/123456789/" + "abcDEF987654321"
            fake_tg_tok = "987654321:" + "AAHfakeTelegramValueForTest"
            fake_r2_key = "R2FAKEACCESSKEY999"
            fake_r2_sec = "R2FAKESECRETVALUE999"
            cfg_path = base / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "webhooks": [fake_hook],
                        "telegram-bot-api": [fake_tg_tok],
                        "telegram-chat-ids": {"tams-test-1": "-1001234567890"},
                        "cloudflare-r2": {
                            "endpoint_url": "https://example.r2.cloudflarestorage.com",
                            "bucket": "tams-test-bucket",
                            "access_key_id": fake_r2_key,
                            "secret_access_key": fake_r2_sec,
                        },
                    }
                ),
                encoding="utf-8",
            )

            secret_output_dir = base / "private_user_folder_xyz"
            secret_output_dir.mkdir()
            sample = base / "doc.bin"
            payload_marker = b"RAW_FILE_BODY_MUST_NOT_APPEAR_58"
            sample.write_bytes(payload_marker * 128)

            service = TransferService(
                config_path=cfg_path,
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            service.settings_store.save({"output_dir": str(secret_output_dir)})

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"

                # 1. Release info on /api/version preserves legacy keys and adds Phase 58 fields
                ver = json.loads(urllib.request.urlopen(f"{url}/api/version").read().decode("utf-8"))
                for key in (
                    "app",
                    "version",
                    "release_date",
                    "release_channel",
                    "python_version",
                    "platform",
                    "architecture",
                    "mode",
                    "update_policy",
                    "release_notes",
                ):
                    self.assertIn(key, ver)
                    self.assertTrue(ver[key])
                self.assertEqual(ver["release_channel"], "local-desktop")
                self.assertIsInstance(ver["release_notes"], list)
                self.assertGreaterEqual(len(ver["release_notes"]), 1)

                # Upload a mock transfer so catalog & activity sections have real entries
                req_start = urllib.request.Request(
                    f"{url}/api/start",
                    data=json.dumps(
                        {
                            "source_path": str(sample),
                            "destinations": ["mock:tams-mock-1"],
                            "chunk_size_bytes": 4096,
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(req_start).read()
                for _ in range(80):
                    st = json.loads(urllib.request.urlopen(f"{url}/api/status").read().decode("utf-8"))
                    if st.get("state") in ("uploaded", "verified", "failed"):
                        break
                    time.sleep(0.03)

                # 2. JSON diagnostic export
                with urllib.request.urlopen(f"{url}/api/diagnostics?format=json&download=1") as resp:
                    self.assertIn("attachment; filename=\"tams-diagnostics-", resp.headers.get("Content-Disposition", ""))
                    self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                    raw_json = resp.read().decode("utf-8")
                diag = json.loads(raw_json)
                self.assertEqual(diag["schema_version"], DIAGNOSTIC_SCHEMA_VERSION)
                self.assertFalse(diag["privacy_guarantee"]["credentials_included"])
                self.assertTrue(diag["settings_summary"]["custom_output_dir_configured"])
                self.assertEqual(diag["catalog"]["total_files"], 1)

                # 3. Readable text diagnostic export
                with urllib.request.urlopen(f"{url}/api/diagnostics?format=txt&download=1") as resp:
                    self.assertIn("text/plain", resp.headers.get("Content-Type", ""))
                    self.assertIn(".txt\"", resp.headers.get("Content-Disposition", ""))
                    raw_txt = resp.read().decode("utf-8")
                self.assertIn("TAMS Desktop Diagnostic Report", raw_txt)
                self.assertIn("Privacy & Redaction Guarantee", raw_txt)
                self.assertIn("Configured (path omitted)", raw_txt)

                # 4. Strict isolation: NO secrets, NO raw file bytes, NO local folder path
                for blob in (raw_json, raw_txt):
                    self.assertEqual(redact_secrets(blob), blob)
                    for forbidden in (
                        fake_hook,
                        fake_tg_tok,
                        fake_r2_key,
                        fake_r2_sec,
                        payload_marker.decode("ascii"),
                        "private_user_folder_xyz",
                        str(secret_output_dir),
                    ):
                        self.assertNotIn(forbidden, blob)
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_updates_and_diagnostics_wiring(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        diag_py = (ROOT / "src" / "tams" / "diagnostics.py").read_text(encoding="utf-8")

        for blob in (html, css, diag_py):
            self.assertEqual(redact_secrets(blob), blob)

        for marker in (
            'id="aboutChannel"',
            'id="aboutUpdatePolicy"',
            'id="aboutReleaseNotesDetails"',
            'id="aboutReleaseNotes"',
            'id="btnPreviewDiagnostics"',
            'id="btnExportDiagTxt"',
            'id="btnExportDiagJson"',
            'id="btnCopyDiag"',
            'id="diagPreviewBox"',
            'id="diagPreviewText"',
            "async function previewDiagnostics(",
            "function exportDiagnostics(",
            "async function copyDiagnosticsPreview(",
            "/api/diagnostics",
        ):
            self.assertIn(marker, html, msg=f"missing {marker}")

        for css_marker in (".release-notes-list", ".diag-privacy-note", ".diag-preview-box", ".diag-preview-pre"):
            self.assertIn(css_marker, css, msg=f"missing {css_marker}")


if __name__ == "__main__":
    unittest.main()
