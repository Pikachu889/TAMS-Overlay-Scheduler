"""Phase 21 tests: decoupled upload vs on-demand retrieve, restart, and failure safety."""

from __future__ import annotations

import hashlib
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

from tams.ui_service import TransferService, make_handler


class TestPhase21UploadAndRetrieve(unittest.TestCase):
    def test_upload_stops_without_download_then_retrieves_on_demand(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "track.bin"
            payload = bytes((i * 19) % 256 for i in range(256 * 1024))
            src.write_bytes(payload)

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
                    f"{url}/api/start",
                    data=json.dumps({
                        "source_path": str(src),
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                        "policy": "tams",
                        "chunk_size_bytes": 128 * 1024,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                started = json.loads(urllib.request.urlopen(req).read().decode("utf-8"))
                self.assertTrue(started["ok"])
                tid = started["transfer_id"]

                status = {}
                for _ in range(50):
                    status = json.loads(urllib.request.urlopen(f"{url}/api/status").read().decode("utf-8"))
                    if status.get("state") in ("uploaded", "verified", "failed"):
                        break
                    time.sleep(0.05)

                # Must stop at 'uploaded' with ZERO downloads
                self.assertEqual(status["state"], "uploaded")
                self.assertEqual(status["bytes_uploaded"], len(payload))
                self.assertEqual(status["bytes_downloaded"], 0)
                self.assertEqual(status["bytes_verified"], 0)
                self.assertFalse(status["verified"])

                # On-demand Retrieve downloads, reassembles, and verifies SHA-256
                req_ret = urllib.request.Request(
                    f"{url}/api/retrieve",
                    data=json.dumps({"transfer_id": tid}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ret = json.loads(urllib.request.urlopen(req_ret).read().decode("utf-8"))
                self.assertTrue(ret["ok"])
                self.assertEqual(ret["state"], "verified")
                self.assertTrue(ret["verified"])
                self.assertEqual(ret["bytes_downloaded"], len(payload))
                self.assertEqual(ret["bytes_verified"], len(payload))
                out_file = Path(ret["output_path"])
                self.assertEqual(hashlib.sha256(out_file.read_bytes()).hexdigest(), hashlib.sha256(payload).hexdigest())
            finally:
                server.shutdown()
                server.server_close()

    def test_failed_retrieval_after_restart_never_marks_verified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "file.bin"
            src.write_bytes(b"Z" * 131_072)

            s1 = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            started = s1.start_transfer(
                source_path=str(src),
                destinations=["mock:tams-mock-1"],
                chunk_size_bytes=131_072,
            )
            tid = started["transfer_id"]
            for _ in range(50):
                if s1.get_status().get("state") == "uploaded":
                    break
                time.sleep(0.05)

            # Simulate restart with empty in-memory mock store -> retrieval must FAIL cleanly
            s2 = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            res = s2.retrieve_transfer(tid)
            self.assertFalse(res["ok"])
            self.assertEqual(res["state"], "failed")
            self.assertEqual(s2.history.get_by_id(tid)["state"], "failed")


if __name__ == "__main__":
    unittest.main()
