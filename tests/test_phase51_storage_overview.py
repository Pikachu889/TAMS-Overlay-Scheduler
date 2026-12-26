"""Phase 51 tests: Storage Overview usage totals, file types, local disk, honest provider capacity."""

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


class TestPhase51StorageOverview(unittest.TestCase):
    def test_storage_overview_endpoint_and_honest_capacity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_dir = base / "runs"
            work_dir.mkdir()
            fake_cfg = base / "config.json"
            fake_hook = "https://discord.com/api/" + "webhooks/999/" + "donotleakthis"
            fake_cfg.write_text(
                json.dumps(
                    {
                        "webhooks": [fake_hook],
                        "telegram-bot-api": ["123456:FAKE_TG_VALUE_XYZ"],
                        "telegram-chat-ids": {"tams-test-1": -1001},
                        "cloudflare-r2": {
                            "endpoint_url": "https://example.r2.cloudflarestorage.com",
                            "bucket": "demo-bucket",
                            "access_key_id": "AKIA_FAKE_KEY",
                            "secret_access_key": "SECRET_FAKE_VALUE",
                        },
                    }
                ),
                encoding="utf-8",
            )

            f_img = base / "pic.png"
            f_img.write_bytes(b"I" * 10_000)
            f_pdf = base / "doc.pdf"
            f_pdf.write_bytes(b"P" * 20_000)

            service = TransferService(
                config_path=fake_cfg,
                db_path=base / "h.db",
                work_dir=work_dir,
                settings_path=base / "settings.json",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"

                # Upload 2 mock files (image + pdf) so manifests populate provider usage
                for src in (f_img, f_pdf):
                    res = _req_json(
                        f"{url}/api/start",
                        "POST",
                        {
                            "source_path": str(src),
                            "chunk_size_bytes": 4096,
                            "policy": "tams",
                            "destinations": ["mock:tams-mock-1"],
                        },
                    )
                    self.assertTrue(res["ok"])
                    for _ in range(80):
                        st = _req_json(f"{url}/api/status")
                        if st.get("state") in ("uploaded", "verified", "failed"):
                            break
                        time.sleep(0.03)

                # Download the PDF so ready_locally vs stored_remotely are both tested
                lib = _req_json(f"{url}/api/library")
                pdf_tid = next(x["transfer_id"] for x in lib["transfers"] if x["filename"] == "doc.pdf")
                dl = _req_json(f"{url}/api/library/download", "POST", {"transfer_id": pdf_tid})
                self.assertTrue(dl["verified"])

                ov = _req_json(f"{url}/api/storage/overview")
                self.assertTrue(ov["ok"])

                # Zero secrets leaked
                raw_json = json.dumps(ov)
                self.assertNotIn("donotleakthis", raw_json)
                self.assertNotIn("FAKE_TG_VALUE_XYZ", raw_json)
                self.assertNotIn("SECRET_FAKE_VALUE", raw_json)
                self.assertEqual(redact_secrets(raw_json), raw_json)

                # Catalog totals
                cat = ov["catalog"]
                self.assertEqual(cat["total_files"], 2)
                self.assertEqual(cat["total_recorded_bytes"], 30_000)
                self.assertEqual(cat["ready_locally_count"], 1)
                self.assertEqual(cat["ready_locally_bytes"], 20_000)
                self.assertEqual(cat["stored_remotely_count"], 1)
                self.assertEqual(cat["stored_remotely_bytes"], 10_000)

                # File type breakdown sorted by bytes DESC
                by_t = ov["by_file_type"]
                self.assertEqual([x["category"] for x in by_t], ["pdf", "image"])
                self.assertAlmostEqual(by_t[0]["share_percent"] + by_t[1]["share_percent"], 100.0, places=0)

                # Local disk reported honestly
                disk = ov["local_disk"]
                self.assertTrue(disk["available_reported"])
                self.assertGreater(disk["total_bytes"], 0)
                self.assertGreaterEqual(disk["free_bytes"], 0)

                # Provider usage & honest capacity reporting
                provs = {p["provider"]: p for p in ov["providers"]}
                self.assertEqual(provs["mock"]["file_count"], 2)
                self.assertGreaterEqual(provs["mock"]["recorded_chunks"], 2)
                self.assertEqual(provs["mock"]["recorded_bytes"], 30_000)
                self.assertTrue(provs["mock"]["capacity_reported"])
                self.assertEqual(provs["mock"]["available_bytes"], disk["free_bytes"])

                for remote_p in ("discord", "telegram", "r2"):
                    self.assertIn(remote_p, provs)
                    self.assertFalse(provs[remote_p]["capacity_reported"], msg=remote_p)
                    self.assertIsNone(provs[remote_p]["available_bytes"], msg=remote_p)
                    self.assertTrue(provs[remote_p]["capacity_note"], msg=remote_p)
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_storage_overview_wiring_and_no_secrets(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        js = (ROOT / "src" / "tams" / "ui_shared.js").read_text(encoding="utf-8")

        for blob in (html, css, js):
            self.assertEqual(redact_secrets(blob), blob)

        for token in (
            'id="tab-storage"',
            'id="viewStorage"',
            'id="storKpiTotal"',
            'id="storKpiLocal"',
            'id="storKpiCache"',
            'id="storKpiDiskFree"',
            'id="storTypeBreakdown"',
            'id="storDiskCard"',
            'id="storProviderList"',
            "async function loadStorageOverview(",
            "function openStorageTypeInLibrary(",
            "/api/storage/overview",
            "Capacity not reported by provider",
            "storage: 'Storage'",
        ):
            self.assertIn(token, html, msg=f"missing {token}")

        self.assertIn(".stor-grid", css)
        self.assertIn(".stor-prov-card", css)
        self.assertIn("storage:", js)


if __name__ == "__main__":
    unittest.main()
