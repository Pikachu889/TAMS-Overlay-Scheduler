"""Phase 40 tests: transfer cards, live batch enrichment, retry endpoints, and cross-page indicator."""

from __future__ import annotations

import json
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


class TestPhase40TransferExperience(unittest.TestCase):
    def test_three_file_cards_enrichment_retry_and_markup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            f1 = base / "one_small.bin"
            f2 = base / "two_medium.bin"
            f3 = base / "three_later.bin"
            f1.write_bytes(b"1" * 16_384)
            f2.write_bytes(b"2" * 160_000)
            # f3 does not exist yet -> starts failed, then retried after creation!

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

                # 1. Enqueue 3 files (1 missing to exercise failed -> retry)
                code, enq = _post_json(
                    f"{url}/api/batch/enqueue",
                    {
                        "source_paths": [str(f1), str(f2), str(f3)],
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                        "policy": "tams",
                        "chunk_size_bytes": 65_536,
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(enq["enqueued"], 3)

                batch: dict = {}
                for _ in range(100):
                    batch = json.loads(urllib.request.urlopen(f"{url}/api/batch").read().decode("utf-8"))
                    if all(j["state"] in ("uploaded", "verified", "failed", "cancelled") for j in batch["jobs"]):
                        break
                    time.sleep(0.03)

                by_name = {j["filename"]: j for j in batch["jobs"]}
                self.assertEqual(by_name["one_small.bin"]["display_state"], "uploaded")
                self.assertEqual(by_name["one_small.bin"]["percent"], 100.0)
                self.assertEqual(by_name["two_medium.bin"]["display_state"], "uploaded")
                self.assertEqual(by_name["two_medium.bin"]["percent"], 100.0)
                self.assertEqual(by_name["three_later.bin"]["state"], "failed")
                self.assertIn("throughput_mbps", batch["summary"])
                self.assertIn("eta_seconds", batch["summary"])

                # 2. Restore missing file and retry via POST /api/batch/retry
                f3.write_bytes(b"3" * 80_000)
                job3_id = by_name["three_later.bin"]["job_id"]
                rc, rres = _post_json(f"{url}/api/batch/retry", {"job_id": job3_id})
                self.assertEqual(rc, 200)
                self.assertTrue(rres["ok"])

                for _ in range(100):
                    batch = json.loads(urllib.request.urlopen(f"{url}/api/batch").read().decode("utf-8"))
                    j3 = {j["filename"]: j for j in batch["jobs"]}["three_later.bin"]
                    if j3["state"] in ("uploaded", "verified", "failed"):
                        break
                    time.sleep(0.03)
                self.assertEqual(j3["state"], "uploaded")
                self.assertEqual(j3["percent"], 100.0)
                self.assertIsNone(j3["error"])
                self.assertEqual(batch["summary"]["completed_chunks"], sum(j["completed_chunks"] for j in batch["jobs"]))

                # 3. POST /api/retry safely rejects when no failed active transfer exists
                r_act_code, r_act = _post_json(f"{url}/api/retry", {})
                self.assertEqual(r_act_code, 400)
                self.assertFalse(r_act["ok"])

                # 4. Shared JS, CSS & HTML markers + secret safety
                js = urllib.request.urlopen(f"{url}/ui_shared.js").read().decode("utf-8")
                css = urllib.request.urlopen(f"{url}/ui_theme.css").read().decode("utf-8")
                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                for text in (js, css, html):
                    self.assertEqual(redact_secrets(text), text)

                for sym in ("renderTransferCard", "queued", "uploading", "uploaded", "downloading", "verifying", "completed", "paused", "failed"):
                    self.assertIn(sym, js)
                self.assertNotIn("source_path", js[js.index("function renderTransferCard"):])

                for marker in (".tx-card", ".tx-card-list", ".tx-card-details", ".sidebar-status-bar"):
                    self.assertIn(marker, css)

                for marker in (
                    'id="batchProgBar"',
                    'id="batchCardList"',
                    'id="btnRetryActive"',
                    'id="sidebarLiveFill"',
                    "retryBatchJob",
                    "retryActiveTx",
                    "updateSidebarIndicator",
                    "window.TamsShared.renderTransferCard",
                ):
                    self.assertIn(marker, html)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
