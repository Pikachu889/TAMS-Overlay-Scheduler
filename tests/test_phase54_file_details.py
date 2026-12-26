"""Phase 54 tests: File Details side panel API enrichment, chunk list, verification, UI wiring."""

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

from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


def _req_json(url: str, method: str = "GET", payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


class TestPhase54FileDetails(unittest.TestCase):
    def test_library_item_returns_verification_dates_and_chunk_details(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "archive_notes.txt"
            src.write_bytes(b"hello-phase-54-" * 800)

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
                started = _req_json(
                    f"{url}/api/start",
                    "POST",
                    {
                        "source_path": str(src),
                        "chunk_size_bytes": 4096,
                        "policy": "tams",
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                    },
                )
                tid = started["transfer_id"]
                for _ in range(80):
                    st = _req_json(f"{url}/api/status")
                    if st.get("state") in ("uploaded", "verified", "failed"):
                        break
                    time.sleep(0.03)

                # 1. Uploaded state details
                res_up = _req_json(f"{url}/api/library/item?transfer_id={tid}")
                self.assertTrue(res_up["ok"])
                it = res_up["item"]
                self.assertEqual(redact_secrets(json.dumps(it)), json.dumps(it))
                self.assertEqual(it["verification"]["status"], "uploaded")
                self.assertEqual(it["verification"]["tone"], "ok")
                self.assertEqual(it["verification"]["bytes_verified"], 0)
                self.assertGreater(it["verification"]["bytes_uploaded"], 0)
                self.assertIsNotNone(it["dates"]["created_at"])
                self.assertIsNotNone(it["dates"]["updated_at"])
                self.assertIsNone(it["dates"]["last_retrieved_at"])
                self.assertEqual(it["chunks_total"], it["chunks_with_refs"])
                self.assertEqual(len(it["chunks"]), it["chunks_total"])
                self.assertFalse(it["chunks_truncated"])
                self.assertTrue(it["providers_used"])
                for ch in it["chunks"]:
                    self.assertTrue(ch["has_remote_ref"])
                    self.assertEqual(len(ch["sha256_prefix"]), 12)
                    self.assertTrue(all(d.startswith("mock:") for d in ch["destinations"]))

                # 2. After download & SHA-256 verification
                dl = _req_json(f"{url}/api/library/download", "POST", {"transfer_id": tid})
                self.assertTrue(dl["verified"])
                res_ver = _req_json(f"{url}/api/library/item?transfer_id={tid}")
                iv = res_ver["item"]
                self.assertEqual(iv["verification"]["status"], "verified")
                self.assertEqual(iv["verification"]["bytes_verified"], src.stat().st_size)
                self.assertIsNotNone(iv["dates"]["last_retrieved_at"])
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_details_drawer_wiring_and_no_secrets(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")

        for blob in (html, css):
            self.assertEqual(redact_secrets(blob), blob)

        for token in (
            'id="libDetailsBackdrop"',
            'class="details-drawer"',
            'id="libDetailsTitle"',
            "function closeDetailsPanel(restoreFocus = true)",
            "target.focus({ preventScroll: true })",
            "function _copyTextValue(",
            "Verification status",
            "Chunk information",
            "Last retrieved",
            "Copy SHA-256",
            "Per-chunk list",
            "Not retrieved yet",
        ):
            self.assertIn(token, html, msg=f"missing {token}")

        self.assertIn(".details-drawer", css)
        self.assertIn(".app-shell[data-details-open]", css)
        self.assertIn(".details-chunk-table", css)


if __name__ == "__main__":
    unittest.main()
