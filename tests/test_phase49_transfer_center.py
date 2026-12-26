"""Phase 49 tests: Transfer Center unified queue, bulk controls, clear_finished safety, UI wiring."""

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

from tams.batch_queue import BatchQueueStore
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


class TestPhase49TransferCenter(unittest.TestCase):
    def test_clear_finished_only_removes_finished_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            q = BatchQueueStore(base / "q.db")
            existing = base / "a.bin"
            existing.write_bytes(b"x" * 2048)

            j_up = q.enqueue(source_path=str(existing), destinations=["mock:1"])
            j_ver = q.enqueue(source_path=str(existing), destinations=["mock:1"])
            j_can = q.enqueue(source_path=str(existing), destinations=["mock:1"])
            j_pau = q.enqueue(source_path=str(existing), destinations=["mock:1"])
            j_fail = q.enqueue(source_path=str(existing), destinations=["mock:1"])
            j_que = q.enqueue(source_path=str(existing), destinations=["mock:1"])

            q.update_job(j_up["job_id"], state="uploaded")
            q.update_job(j_ver["job_id"], state="verified")
            q.update_job(j_can["job_id"], state="cancelled")
            q.update_job(j_pau["job_id"], state="paused")
            q.update_job(j_fail["job_id"], state="failed")

            cleared = q.clear_finished()
            self.assertEqual(cleared, 3)
            remaining = {j["job_id"] for j in q.list_jobs()}
            self.assertEqual(remaining, {j_pau["job_id"], j_fail["job_id"], j_que["job_id"]})

    def test_transfer_center_queue_and_bulk_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            f_ok = base / "ok_file.bin"
            f_ok.write_bytes(b"A" * 16_384)
            f_late = base / "late_file.bin"  # missing initially -> failed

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

                # 1. Enqueue one valid file and one missing file
                code, enq = _req_json(
                    f"{url}/api/batch/enqueue",
                    "POST",
                    {
                        "source_paths": [str(f_ok), str(f_late)],
                        "destinations": ["mock:dest-1"],
                        "chunk_size_bytes": 4096,
                        "policy": "tams",
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(enq["enqueued"], 2)

                for _ in range(100):
                    _, q = _req_json(f"{url}/api/transfers/queue")
                    if all(j["state"] in ("uploaded", "verified", "failed", "cancelled") for j in q["jobs"]):
                        break
                    time.sleep(0.03)

                by_name = {j["filename"]: j for j in q["jobs"]}
                self.assertEqual(by_name["ok_file.bin"]["state"], "uploaded")
                self.assertFalse(by_name["ok_file.bin"]["can_pause"])
                self.assertFalse(by_name["ok_file.bin"]["can_retry"])
                self.assertEqual(by_name["late_file.bin"]["state"], "failed")
                self.assertTrue(by_name["late_file.bin"]["can_retry"])
                self.assertEqual(q["counts"]["completed"], 1)
                self.assertEqual(q["counts"]["failed"], 1)

                # 2. Pause a manually queued job via pause_all, then resume via resume_all
                j_pause_test = service.batch_queue.enqueue(
                    source_path=str(f_ok), destinations=["mock:dest-1"], chunk_size_bytes=4096
                )
                code, pa = _req_json(f"{url}/api/transfers/pause_all", "POST", {})
                self.assertEqual(code, 200)
                self.assertGreaterEqual(pa["paused_jobs"], 1)
                self.assertEqual(service.batch_queue.get_job(j_pause_test["job_id"])["state"], "paused")

                code, ra = _req_json(f"{url}/api/transfers/resume_all", "POST", {})
                self.assertEqual(code, 200)
                self.assertGreaterEqual(ra["resumed_jobs"], 1)

                # 3. Restore missing file and run retry_failed
                f_late.write_bytes(b"B" * 8192)
                code, rf = _req_json(f"{url}/api/transfers/retry_failed", "POST", {})
                self.assertEqual(code, 200)
                self.assertEqual(rf["retried_jobs"], 1)

                for _ in range(100):
                    _, q = _req_json(f"{url}/api/transfers/queue")
                    if all(j["state"] in ("uploaded", "verified", "failed") for j in q["jobs"]):
                        break
                    time.sleep(0.03)
                self.assertEqual(q["counts"]["failed"], 0)
                self.assertEqual(q["counts"]["completed"], 3)

                # 4. clear_finished clears queue rows without removing Library history
                hist_before = len(service.history.query())
                code, cf = _req_json(f"{url}/api/transfers/clear_finished", "POST", {})
                self.assertEqual(code, 200)
                self.assertEqual(cf["cleared"], 3)
                _, q_after = _req_json(f"{url}/api/transfers/queue")
                self.assertEqual(q_after["jobs"], [])
                self.assertEqual(len(service.history.query()), hist_before)
                self.assertGreaterEqual(hist_before, 2)
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_transfer_center_wiring_and_no_secrets(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        js = (ROOT / "src" / "tams" / "ui_shared.js").read_text(encoding="utf-8")

        for blob in (html, css, js):
            self.assertEqual(redact_secrets(blob), blob)

        for token in (
            'id="tab-transfers"',
            'id="navTransfersBadge"',
            'id="viewTransfers"',
            'id="tcQueueList"',
            'id="tcFilterPills"',
            "async function loadTransferCenter(",
            "function setTransferCenterFilter(",
            "async function tcPauseAll(",
            "async function tcResumeAll(",
            "async function tcRetryFailed(",
            "async function tcClearFinished(",
            "/api/transfers/queue",
            "Open Transfer Center",
            "transfers: 'Transfers'",
        ):
            self.assertIn(token, html, msg=f"missing {token}")

        self.assertIn(".nav-count-badge", css)
        self.assertIn(".tc-toolbar", css)
        self.assertIn("transfers:", js)


if __name__ == "__main__":
    unittest.main()
