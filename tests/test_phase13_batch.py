"""Phase 13 Batch Transfer Queue tests: enqueue, controls, isolation, restart recovery."""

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

from tams.batch_queue import BatchQueueStore
from tams.ui_service import TransferService, make_handler


class TestPhase13BatchQueue(unittest.TestCase):
    def test_restart_recovery_keeps_verified_and_pauses_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "batch.db"
            store = BatchQueueStore(db)
            j_done = store.enqueue(source_path=__file__, destinations=["mock:tams-mock-1"])
            store.update_job(j_done["job_id"], state="verified", bytes_verified=j_done["size_bytes"])

            j_run = store.enqueue(source_path=__file__, destinations=["mock:tams-mock-1"])
            store.update_job(j_run["job_id"], state="running")

            # Simulate restart by instantiating a fresh store on the same DB
            restarted = BatchQueueStore(db)
            self.assertEqual(restarted.get_job(j_done["job_id"])["state"], "verified")
            self.assertEqual(restarted.get_job(j_run["job_id"])["state"], "paused")

    def test_batch_enqueue_failure_isolation_and_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            f1 = base / "a.bin"
            f2 = base / "b.bin"
            missing = base / "does_not_exist.bin"
            f1.write_bytes(b"A" * 262_144)
            f2.write_bytes(b"B" * 262_144)

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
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
                        "source_paths": [str(f1), str(missing), str(f2)],
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                        "policy": "tams",
                        "chunk_size_bytes": 131_072,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                enq = json.loads(urllib.request.urlopen(req).read().decode("utf-8"))
                self.assertTrue(enq["ok"])
                self.assertEqual(enq["enqueued"], 3)

                batch = {}
                for _ in range(60):
                    batch = json.loads(urllib.request.urlopen(f"{url}/api/batch").read().decode("utf-8"))
                    states = [j["state"] for j in batch["jobs"]]
                    if all(s in ("uploaded", "verified", "failed", "cancelled") for s in states):
                        break
                    time.sleep(0.1)

                by_name = {j["filename"]: j for j in batch["jobs"]}
                self.assertEqual(by_name["a.bin"]["state"], "uploaded")
                self.assertEqual(by_name["b.bin"]["state"], "uploaded")
                self.assertEqual(by_name["does_not_exist.bin"]["state"], "failed")
                self.assertEqual(batch["summary"]["counts"]["uploaded"], 2)
                self.assertEqual(batch["summary"]["counts"]["failed"], 1)
                self.assertEqual(batch["summary"]["bytes_uploaded"], 524_288)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
