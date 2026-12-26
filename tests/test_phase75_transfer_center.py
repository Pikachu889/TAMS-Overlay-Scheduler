"""Phase 75 tests: Adaptive Studio Transfer Center grouping, chunk persistence, and UI contracts."""

from __future__ import annotations

import asyncio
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
from tams.contracts import DestinationRef
from tams.local_store import chunk_filename, save_manifest_atomic, split_file_streaming
from tams.manifest import ChunkState, TransferState, utc_now_iso
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


def _req_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read().decode("utf-8"))
        finally:
            err.close()


class TestPhase75TransferCenter(unittest.TestCase):
    def test_three_file_batch_grouping_partial_failure_retry_and_no_source_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            f1 = base / "alpha.bin"
            f2 = base / "beta.bin"
            f3 = base / "gamma.bin"  # missing initially -> partial failure
            f1.write_bytes(b"A" * 10_000)  # 3 chunks at 4096
            f2.write_bytes(b"B" * 2_048)   # 1 chunk at 4096

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{port}"
                sub_id = "11112222333344445555666677778888"
                code, enq = _req_json(
                    f"{url}/api/batch/enqueue",
                    "POST",
                    {
                        "source_paths": [str(f1), str(f2), str(f3)],
                        "destinations": ["mock:dest-a", "mock:dest-b"],
                        "chunk_size_bytes": 4096,
                        "policy": "tams",
                        "submission_id": sub_id,
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(enq["enqueued"], 3)

                q: dict = {}
                for _ in range(100):
                    _, q = _req_json(f"{url}/api/transfers/queue")
                    if all(j["state"] in ("uploaded", "verified", "failed", "cancelled") for j in q["jobs"]):
                        break
                    time.sleep(0.03)

                # Confirm source_path is never leaked in public queue/batch responses
                raw_q = json.dumps(q)
                self.assertNotIn("source_path", raw_q)
                self.assertNotIn(str(base), raw_q)

                self.assertIn("batches", q)
                self.assertIn("updated_at", q)
                self.assertEqual(len(q["batches"]), 1)
                batch = q["batches"][0]
                self.assertEqual(batch["batch_id"], sub_id)
                self.assertTrue(batch["is_multi_file"])
                self.assertEqual(batch["job_count"], 3)
                self.assertEqual(batch["counts"]["completed"], 2)
                self.assertEqual(batch["counts"]["failed"], 1)
                self.assertEqual(batch["completed_chunks"], 4)
                self.assertEqual(batch["total_chunks"], 4)
                self.assertEqual(sum(batch["per_destination_chunks"].values()), 4)

                by_name = {j["filename"]: j for j in q["jobs"]}
                self.assertEqual(by_name["alpha.bin"]["state"], "uploaded")
                self.assertEqual(by_name["alpha.bin"]["total_chunks"], 3)
                self.assertEqual(by_name["beta.bin"]["state"], "uploaded")
                self.assertEqual(by_name["beta.bin"]["total_chunks"], 1)
                self.assertEqual(by_name["gamma.bin"]["state"], "failed")
                self.assertEqual(by_name["gamma.bin"]["size_bytes"], 0)
                self.assertTrue(by_name["gamma.bin"]["can_retry"])

                # Restore gamma.bin and retry -> size_bytes & total_chunks refresh cleanly
                f3.write_bytes(b"C" * 8_192)  # 2 chunks at 4096
                rcode, rres = _req_json(
                    f"{url}/api/batch/retry",
                    "POST",
                    {"job_id": by_name["gamma.bin"]["job_id"]},
                )
                self.assertEqual(rcode, 200)
                self.assertTrue(rres["ok"])

                for _ in range(100):
                    _, q = _req_json(f"{url}/api/transfers/queue")
                    if all(j["state"] in ("uploaded", "verified", "failed", "cancelled") for j in q["jobs"]):
                        break
                    time.sleep(0.03)

                batch_after = q["batches"][0]
                self.assertEqual(batch_after["counts"]["completed"], 3)
                self.assertEqual(batch_after["counts"]["failed"], 0)
                self.assertEqual(batch_after["total_bytes"], 10_000 + 2_048 + 8_192)
                self.assertEqual(batch_after["bytes_uploaded"], 10_000 + 2_048 + 8_192)
                self.assertEqual(batch_after["completed_chunks"], 6)
                self.assertEqual(batch_after["total_chunks"], 6)
                self.assertEqual(batch_after["percent"], 100.0)
                self.assertEqual(sum(batch_after["per_destination_chunks"].values()), 6)
                # Ordinary upload leaves downloaded & verified bytes at 0
                self.assertEqual(batch_after["bytes_downloaded"], 0)
                self.assertEqual(batch_after["bytes_verified"], 0)
            finally:
                server.shutdown()
                server.server_close()

    def test_restart_recovery_preserves_batch_grouping_and_confirmed_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db = base / "h.db"
            runs = base / "runs"
            settings = base / "settings.json"
            src = base / "resume_me.bin"
            chunk_sz = 4096
            payload = b"R" * (chunk_sz * 3)
            src.write_bytes(payload)

            s1 = TransferService(
                config_path=base / "missing.json",
                db_path=db,
                work_dir=runs,
                settings_path=settings,
                persist_mock=True,
            )
            created = s1.batch_queue.enqueue_many(
                source_paths=[str(src)],
                destinations=["mock:tams-mock-1"],
                chunk_size_bytes=chunk_sz,
                policy="tams",
                replication_factor=1,
                submission_id="aaaabbbbccccddddeeeeffff00001111",
            )
            job = created[0]
            tx_id = "tx-p75-resume"
            tx_dir = runs / tx_id
            chunks_dir = tx_dir / "chunks"
            mf_path = tx_dir / "manifest.json"
            mf = split_file_streaming(src, chunks_dir, mf_path, chunk_sz, transfer_id=tx_id)
            dest = DestinationRef("mock", "tams-mock-1")
            up_res = asyncio.run(
                s1._shared_mock_adapter.upload(
                    dest, 0, (chunks_dir / chunk_filename(0)).read_bytes(), transfer_id=tx_id
                )
            )
            self.assertTrue(up_res.ok)
            mf.chunks[0].state = ChunkState.UPLOADED
            mf.chunks[0].remote_refs = [up_res.value]
            mf.state = TransferState.UPLOADING
            save_manifest_atomic(mf, mf_path)

            s1.batch_queue.update_job(
                job["job_id"],
                state="running",
                transfer_id=tx_id,
                bytes_uploaded=chunk_sz,
                completed_chunks=1,
                total_chunks=3,
                per_destination_chunks={"mock:tams-mock-1": 1},
            )
            now = utc_now_iso()
            s1.history.upsert(
                {
                    "transfer_id": tx_id,
                    "filename": src.name,
                    "size_bytes": len(payload),
                    "chunk_size_bytes": chunk_sz,
                    "chunk_count": 3,
                    "policy": "tams",
                    "mode": "mock",
                    "state": "uploading",
                    "bytes_uploaded": chunk_sz,
                    "manifest_path": str(mf_path),
                    "source_path": str(src),
                    "destinations_json": json.dumps(["mock:tams-mock-1"]),
                    "replication_factor": 1,
                    "verify_round_trip": 0,
                    "operation_kind": "upload",
                    "recovery_dismissed": 0,
                    "created_at": now,
                    "updated_at": now,
                }
            )

            # Simulate restart: running job downgrades to paused, confirmed chunk counts stay intact
            s2 = TransferService(
                config_path=base / "missing.json",
                db_path=db,
                work_dir=runs,
                settings_path=settings,
                persist_mock=True,
            )
            q_after_restart = s2.get_transfer_center_status()
            self.assertEqual(len(q_after_restart["jobs"]), 1)
            restarted = q_after_restart["jobs"][0]
            self.assertEqual(restarted["state"], "paused")
            self.assertEqual(restarted["batch_id"], "aaaabbbbccccddddeeeeffff00001111")
            self.assertEqual(restarted["completed_chunks"], 1)
            self.assertEqual(restarted["total_chunks"], 3)
            self.assertEqual(restarted["per_destination_chunks"], {"mock:tams-mock-1": 1})

            # Resume completes under same transfer_id with no duplicate history entries
            res = s2.resume_batch_job(job["job_id"])
            self.assertTrue(res["ok"])
            for _ in range(100):
                st = s2.get_transfer_center_status()
                if st["jobs"][0]["state"] in ("uploaded", "verified", "failed"):
                    break
                time.sleep(0.03)
            done_job = st["jobs"][0]
            self.assertEqual(done_job["state"], "uploaded")
            self.assertEqual(done_job["completed_chunks"], 3)
            self.assertEqual(done_job["bytes_uploaded"], len(payload))
            self.assertEqual(len(s2.history.list_recent(limit=10)), 1)

    def test_ui_contracts_and_secret_hygiene(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        js = (ROOT / "src" / "tams" / "ui_shared.js").read_text(encoding="utf-8")

        for blob in (html, css, js):
            self.assertEqual(redact_secrets(blob), blob)

        for marker in (
            'id="viewTransfers" class="single-col" data-design="adaptive"',
            'id="tcStatusNotice"',
            "tc-batch-group",
            "tc-batch-details",
            "_tcReqSeq",
            "_tcInFlight",
            "_tcOpenDetails",
            "_tcStale",
            "async function tcJobAction(",
            "function applyBatchSnapshot(",
            "function _renderBatchGroupHtml(",
            "_recInFlight",
        ):
            self.assertIn(marker, html, f"Missing HTML marker: {marker}")

        for marker in (
            "data-tc-details-key",
            "data-tc-focus-key",
            "tcJobAction(",
            "formatActionableError(j.error",
            "tx-card-next",
        ):
            self.assertIn(marker, js, f"Missing JS marker: {marker}")
        self.assertNotIn("source_path", js[js.index("function renderTransferCard"):])

        for marker in (
            ".tc-batch-group",
            ".tc-batch-head",
            ".tc-batch-details",
            ".tx-card-next",
        ):
            self.assertIn(marker, css, f"Missing CSS marker: {marker}")


if __name__ == "__main__":
    unittest.main()
