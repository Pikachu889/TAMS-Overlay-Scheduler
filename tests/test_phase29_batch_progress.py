"""Phase 29 tests: per-file & batch chunk/byte reconciliation (sub-chunk & partial)."""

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


class TestPhase29BatchProgress(unittest.TestCase):
    def test_three_file_mixed_size_batch_reconciles_totals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            chunk = 128 * 1024  # 131,072 B
            f_sub = base / "sub_chunk.bin"      # 10 KiB -> 1 chunk
            f_part = base / "partial.bin"       # 300 KiB -> 3 chunks (2 full + 1 partial)
            f_exact = base / "exact.bin"        # 256 KiB -> 2 chunks
            f_sub.write_bytes(b"1" * (10 * 1024))
            f_part.write_bytes(b"2" * (300 * 1024))
            f_exact.write_bytes(b"3" * (256 * 1024))
            expected_bytes = (10 + 300 + 256) * 1024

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
                req = urllib.request.Request(
                    f"{url}/api/batch/enqueue",
                    data=json.dumps({
                        "source_paths": [str(f_sub), str(f_part), str(f_exact)],
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                        "policy": "tams",
                        "chunk_size_bytes": chunk,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                enq = json.loads(urllib.request.urlopen(req).read().decode())
                self.assertTrue(enq["ok"])

                batch = {}
                for _ in range(80):
                    batch = json.loads(urllib.request.urlopen(f"{url}/api/batch").read().decode())
                    if all(j["state"] in ("uploaded", "verified", "failed", "cancelled") for j in batch["jobs"]):
                        break
                    time.sleep(0.05)

                by_name = {j["filename"]: j for j in batch["jobs"]}
                self.assertEqual(by_name["sub_chunk.bin"]["completed_chunks"], 1)
                self.assertEqual(by_name["sub_chunk.bin"]["total_chunks"], 1)
                self.assertEqual(by_name["partial.bin"]["completed_chunks"], 3)
                self.assertEqual(by_name["partial.bin"]["total_chunks"], 3)
                self.assertEqual(by_name["exact.bin"]["completed_chunks"], 2)
                self.assertEqual(by_name["exact.bin"]["total_chunks"], 2)

                # Batch totals must reconcile 100% with per-file totals
                s = batch["summary"]
                self.assertEqual(s["completed_chunks"], 6)
                self.assertEqual(s["total_chunks"], 6)
                self.assertEqual(s["bytes_uploaded"], expected_bytes)
                self.assertEqual(s["total_bytes"], expected_bytes)
                self.assertEqual(s["uploaded_percent"], 100.0)
                self.assertEqual(sum(s["per_destination_chunks"].values()), 6)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
