"""Phase 28 tests: unified multi-file Browse/drop parity, duplicates, cancel preservation."""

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

from tams.ui_service import TransferService, make_handler


class TestPhase28MultiFileSelection(unittest.TestCase):
    def test_selection_list_markup_and_three_file_enqueue_parity(self) -> None:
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
                for marker in (
                    'id="filePicker" type="file" multiple',
                    'id="selectedFilesList"',
                    "window._selectedFiles",
                    "removeSelectedFile",
                    "clearSelectedFiles",
                    "getActiveSourcePaths",
                    "Picker cancelled",
                    "dupNote",
                    "e.target.value = ''",
                ):
                    self.assertIn(marker, html)

                # Confirm selection list renders filename + size only, NOT source_path
                start = html.index("function renderSelectedFiles()")
                end = html.index("function removeSelectedFile")
                render_fn = html[start:end]
                self.assertNotIn("source_path", render_fn)
                self.assertIn("it.filename", render_fn)
                self.assertIn("it.size_bytes", render_fn)

                # Stage 3 files (including duplicate filename) and enqueue them
                staged = []
                for name, data in (
                    ("one.bin", b"1" * 1024),
                    ("two.bin", b"2" * 2048),
                    ("one.bin", b"3" * 1024),
                ):
                    req = urllib.request.Request(
                        f"{url}/api/stage_file?filename={name}",
                        data=data,
                        headers={"Content-Type": "application/octet-stream"},
                        method="POST",
                    )
                    res = json.loads(urllib.request.urlopen(req).read().decode())
                    self.assertTrue(res["ok"])
                    self.assertEqual(Path(res["source_path"]).name, name)
                    self.assertEqual(Path(res["source_path"]).read_bytes(), data)
                    staged.append(res["source_path"])

                def enqueue(paths):
                    req = urllib.request.Request(
                        f"{url}/api/batch/enqueue",
                        data=json.dumps({
                            "source_paths": paths,
                            "destinations": ["mock:tams-mock-1"],
                            "submission_id": "123456781234123412341234567890ab",
                        }).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req) as response:
                        return json.loads(response.read().decode())

                enq = enqueue(staged)
                self.assertTrue(enq["ok"])
                self.assertEqual(enq["enqueued"], 3)
                self.assertEqual(len(set(staged)), 3)
                self.assertEqual([job["filename"] for job in enq["jobs"]], ["one.bin", "two.bin", "one.bin"])
                replay = enqueue(staged)
                self.assertEqual([job["job_id"] for job in replay["jobs"]], [job["job_id"] for job in enq["jobs"]])
                with self.assertRaises(urllib.error.HTTPError) as conflict:
                    enqueue(staged[:2])
                self.assertEqual(conflict.exception.code, 409)
                conflict.exception.close()
                for _ in range(100):
                    jobs = service.get_batch_status()["jobs"]
                    if all(job["state"] not in ("running", "queued") for job in jobs):
                        break
                    time.sleep(0.025)
                self.assertEqual(len(jobs), 3)
                self.assertEqual({job["state"] for job in jobs}, {"uploaded"})
                self.assertEqual(sum(job["bytes_downloaded"] for job in jobs), 0)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
