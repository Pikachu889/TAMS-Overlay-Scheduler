"""Phase 38 tests: atomic batch snapshot reconciliation, long-filename wrapping, and counter scope labels."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


class TestPhase38UsabilityReview(unittest.TestCase):
    def test_atomic_batch_snapshot_long_filename_and_scope_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            chunk = 64 * 1024  # 64 KiB
            long_name = ("long_unbroken_desktop_usability_review_file_" * 3) + "report.bin"
            self.assertGreaterEqual(len(long_name), 130)

            f_long = base / long_name
            f_small = base / "small_note.bin"
            f_med = base / "medium_sample.bin"
            b_long = b"L" * (chunk + 1024)       # 2 chunks
            b_small = b"S" * 4096                # 1 chunk
            b_med = b"M" * (2 * chunk)           # 2 chunks
            f_long.write_bytes(b_long)
            f_small.write_bytes(b_small)
            f_med.write_bytes(b_med)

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

                # 1. CSS/HTML long-filename wrapping, counter scope clarity & secret safety
                css = urllib.request.urlopen(f"{url}/ui_theme.css").read().decode("utf-8")
                js = urllib.request.urlopen(f"{url}/ui_shared.js").read().decode("utf-8")
                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                self.assertEqual(redact_secrets(css), css)
                self.assertEqual(redact_secrets(js), js)
                self.assertEqual(redact_secrets(html), html)

                self.assertIn(".filename-cell", css)
                self.assertIn("overflow-wrap: anywhere", css)
                self.assertIn('class="filename-cell"', html)
                self.assertIn("Active File", html)
                self.assertIn("Per Destination", html)
                self.assertIn("Batch totals:", html)
                lib_slice = html[html.index("async function loadLibrary(") : html.index("async function checkAvail(")]
                self.assertIn("revealItem(", lib_slice)
                self.assertIn('role="menuitem" type="button" onclick="revealItem(${id})">Reveal in Explorer</button>', lib_slice)
                self.assertIn("Reveal in Explorer", html)

                # 2. Enqueue 3 files (including 130+ char filename) and assert atomic snapshot consistency on every poll
                req = urllib.request.Request(
                    f"{url}/api/batch/enqueue",
                    data=json.dumps({
                        "source_paths": [str(f_long), str(f_small), str(f_med)],
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                        "policy": "tams",
                        "chunk_size_bytes": chunk,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                enq = json.loads(urllib.request.urlopen(req).read().decode("utf-8"))
                self.assertTrue(enq["ok"])
                self.assertEqual(enq["enqueued"], 3)

                batch: dict = {}
                for _ in range(100):
                    batch = json.loads(urllib.request.urlopen(f"{url}/api/batch").read().decode("utf-8"))
                    jobs = batch["jobs"]
                    summary = batch["summary"]
                    # Summary MUST match the jobs snapshot returned in the same response every single time
                    self.assertEqual(summary["completed_chunks"], sum(int(j["completed_chunks"]) for j in jobs))
                    self.assertEqual(summary["total_chunks"], sum(int(j["total_chunks"]) for j in jobs))
                    self.assertEqual(summary["bytes_uploaded"], sum(int(j["bytes_uploaded"]) for j in jobs))
                    if all(j["state"] in ("uploaded", "verified", "failed", "cancelled") for j in jobs):
                        break
                    time.sleep(0.03)

                self.assertEqual(batch["summary"]["completed_chunks"], 5)
                self.assertEqual(batch["summary"]["total_chunks"], 5)
                self.assertEqual(batch["summary"]["bytes_uploaded"], len(b_long) + len(b_small) + len(b_med))

                # 3. Search long filename in library & retrieve on demand with SHA-256 verification
                q = urllib.parse.urlencode({"search": "unbroken_desktop_usability"})
                lib = json.loads(urllib.request.urlopen(f"{url}/api/library?{q}").read().decode("utf-8"))
                self.assertEqual(len(lib["transfers"]), 1)
                long_item = lib["transfers"][0]
                self.assertEqual(long_item["filename"], long_name)

                out_dir = base / "retrieved"
                ret_req = urllib.request.Request(
                    f"{url}/api/retrieve",
                    data=json.dumps({"transfer_id": long_item["transfer_id"], "output_dir": str(out_dir)}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ret = json.loads(urllib.request.urlopen(ret_req).read().decode("utf-8"))
                self.assertTrue(ret["ok"])
                actual_sha = hashlib.sha256(Path(ret["output_path"]).read_bytes()).hexdigest()
                self.assertEqual(actual_sha, hashlib.sha256(b_long).hexdigest())

                # Unretrieved files remain strictly 'uploaded'
                all_lib = json.loads(urllib.request.urlopen(f"{url}/api/library").read().decode("utf-8"))
                states_by_name = {x["filename"]: x["state"] for x in all_lib["transfers"]}
                self.assertEqual(states_by_name[long_name], "verified")
                self.assertEqual(states_by_name["small_note.bin"], "uploaded")
                self.assertEqual(states_by_name["medium_sample.bin"], "uploaded")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
