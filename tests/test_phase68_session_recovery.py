"""Phase 68 tests: Session Recovery across multiple interruption stages and restarts."""

from __future__ import annotations

import asyncio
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

from tams.contracts import DestinationRef
from tams.local_store import (
    chunk_filename,
    load_manifest,
    save_manifest_atomic,
    split_file_streaming,
)
from tams.manifest import ChunkState, TransferState, utc_now_iso
from tams.security import redact_secrets
from tams.session_recovery import (
    find_incomplete_temp_files,
    normalize_manifest_for_resume,
)
from tams.ui_service import TransferService, make_handler


class TestPhase68SessionRecovery(unittest.TestCase):
    def _seed_partial_upload(
        self,
        base: Path,
        svc: TransferService,
        *,
        tid: str,
        uploaded_indices: tuple[int, ...],
        db_state: str = "uploading",
        chunk_count: int = 4,
        leave_tmp: bool = True,
    ) -> tuple[Path, Path, str]:
        chunk_sz = 65_536
        payload = b"".join(bytes([65 + i]) * chunk_sz for i in range(chunk_count))
        src = base / f"{tid}_file.bin"
        src.write_bytes(payload)
        orig_sha = hashlib.sha256(payload).hexdigest()

        tx_dir = svc.work_dir / tid
        chunks_dir = tx_dir / "chunks"
        mf_path = tx_dir / "manifest.json"
        mf = split_file_streaming(src, chunks_dir, mf_path, chunk_sz, transfer_id=tid)

        dest = DestinationRef("mock", "tams-mock-1")
        for idx in uploaded_indices:
            data = (chunks_dir / chunk_filename(idx)).read_bytes()
            up_res = asyncio.run(
                svc._shared_mock_adapter.upload(dest, idx, data, transfer_id=tid)
            )
            self.assertTrue(up_res.ok)
            mf.chunks[idx].state = ChunkState.UPLOADED
            mf.chunks[idx].remote_refs = [up_res.value]
        mf.state = TransferState.UPLOADING
        save_manifest_atomic(mf, mf_path)

        if leave_tmp:
            (chunks_dir / ".chunk_partial.tmp").write_bytes(b"half")

        now = utc_now_iso()
        svc.history.upsert(
            {
                "transfer_id": tid,
                "filename": src.name,
                "size_bytes": len(payload),
                "chunk_size_bytes": chunk_sz,
                "chunk_count": chunk_count,
                "policy": "tams",
                "mode": "mock",
                "state": db_state,
                "bytes_uploaded": len(uploaded_indices) * chunk_sz,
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
        return src, mf_path, orig_sha

    def test_mid_upload_restart_resumes_without_reuploading_confirmed_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db, runs, settings = base / "h.db", base / "runs", base / "s.json"
            s1 = TransferService(
                config_path=base / "m.json",
                db_path=db,
                work_dir=runs,
                settings_path=settings,
                persist_mock=True,
            )
            src, mf_path, orig_sha = self._seed_partial_upload(
                base, s1, tid="tx-mid-up", uploaded_indices=(0, 1)
            )
            self.assertEqual(len(find_incomplete_temp_files(runs / "tx-mid-up")), 1)

            # Simulate application restart
            s2 = TransferService(
                config_path=base / "m.json",
                db_path=db,
                work_dir=runs,
                settings_path=settings,
                persist_mock=True,
            )
            rec_row = s2.history.get_by_id("tx-mid-up")
            self.assertEqual(rec_row["state"], "interrupted")

            sessions = s2.list_recoverable_sessions()
            self.assertEqual(sessions["counts"]["resumable"], 1)
            diag = sessions["sessions"][0]
            self.assertEqual(diag["recovery_status"], "resumable")
            self.assertEqual(diag["confirmed_chunks"], 2)
            self.assertEqual(diag["remaining_chunks"], 2)
            self.assertEqual(diag["incomplete_tmp_files"], 1)
            self.assertNotIn(str(src.parent), diag["explanation"])

            # Spy on mock upload calls to prove chunks 0 & 1 are NOT re-uploaded
            uploaded_cids: list[int] = []
            orig_upload = s2._shared_mock_adapter.upload

            async def _spy_upload(dest, chunk_id, data, **kwargs):
                uploaded_cids.append(int(chunk_id))
                return await orig_upload(dest, chunk_id, data, **kwargs)

            s2._shared_mock_adapter.upload = _spy_upload  # type: ignore[method-assign]
            res = s2.resume_session("tx-mid-up")
            self.assertTrue(res["ok"])
            self.assertEqual(res["action"], "resumed")
            self.assertEqual(res["cleaned_tmp_files"], 1)

            for _ in range(80):
                if s2.history.get_by_id("tx-mid-up")["state"] == "uploaded":
                    break
                time.sleep(0.05)

            self.assertEqual(sorted(uploaded_cids), [2, 3])
            self.assertEqual(len(s2.history.list_recent(limit=20)), 1)
            self.assertEqual(find_incomplete_temp_files(runs / "tx-mid-up"), [])

            # End-to-end retrieve verifies byte-for-byte integrity
            ret = s2.retrieve_transfer("tx-mid-up")
            self.assertTrue(ret["ok"])
            out_sha = hashlib.sha256(Path(ret["output_path"]).read_bytes()).hexdigest()
            self.assertEqual(out_sha, orig_sha)

    def test_uncertain_completion_reconciles_and_bad_chunk_state_repairs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db, runs, settings = base / "h.db", base / "runs", base / "s.json"
            s1 = TransferService(
                config_path=base / "m.json", db_path=db, work_dir=runs, settings_path=settings, persist_mock=True
            )
            # Case A: all 4 chunks uploaded before crash, DB row still 'uploading'
            self._seed_partial_upload(base, s1, tid="tx-uncertain", uploaded_indices=(0, 1, 2, 3), leave_tmp=False)

            # Restart detects uncertain_completion and reconciles with 0 re-uploads
            s2 = TransferService(
                config_path=base / "m.json", db_path=db, work_dir=runs, settings_path=settings, persist_mock=True
            )
            sessions = s2.list_recoverable_sessions()
            self.assertEqual(sessions["counts"]["uncertain_completion"], 1)
            rec = s2.resume_session("tx-uncertain")
            self.assertTrue(rec["ok"])
            self.assertEqual(rec["action"], "reconciled")
            self.assertEqual(rec["reuploaded_chunks"], 0)
            self.assertEqual(s2.history.get_by_id("tx-uncertain")["state"], "uploaded")
            self.assertEqual(s2.list_recoverable_sessions()["counts"]["total"], 0)

            # Case B: chunk marked UPLOADED with empty remote_refs -> reset to PENDING
            _, mf_bad_path, _ = self._seed_partial_upload(base, s2, tid="tx-bad-state", uploaded_indices=(0,), leave_tmp=False)
            mf_bad = load_manifest(mf_bad_path)
            mf_bad.chunks[1].state = ChunkState.UPLOADED  # no remote_refs!
            mf_bad.chunks[0].remote_refs.append(mf_bad.chunks[0].remote_refs[0])  # duplicate ref
            save_manifest_atomic(mf_bad, mf_bad_path)

            rep = normalize_manifest_for_resume(mf_bad_path)
            self.assertTrue(rep["repaired"])
            # split_file_streaming marks local chunks UPLOADED before remote upload;
            # chunks 1, 2, and 3 all lack remote_refs and are safely reset to PENDING.
            self.assertEqual(rep["reset_chunks"], 3)
            self.assertEqual(rep["deduplicated_refs"], 1)
            fixed_mf = load_manifest(mf_bad_path)
            self.assertEqual(fixed_mf.chunks[1].state, ChunkState.PENDING)
            self.assertEqual(len(fixed_mf.chunks[0].remote_refs), 1)

    def test_corrupt_manifest_retry_and_unrecoverable_discard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db, runs, settings = base / "h.db", base / "runs", base / "s.json"
            s1 = TransferService(
                config_path=base / "m.json", db_path=db, work_dir=runs, settings_path=settings, persist_mock=True
            )
            # 1) Corrupt manifest + source intact -> retryable -> Retry succeeds under same transfer_id
            src_r, mf_r, sha_r = self._seed_partial_upload(base, s1, tid="tx-corrupt", uploaded_indices=(), db_state="splitting")
            mf_r.write_text("{broken json", encoding="utf-8")

            s2 = TransferService(
                config_path=base / "m.json", db_path=db, work_dir=runs, settings_path=settings, persist_mock=True
            )
            sess_map = {x["transfer_id"]: x for x in s2.list_recoverable_sessions()["sessions"]}
            self.assertEqual(sess_map["tx-corrupt"]["recovery_status"], "retryable")
            self.assertFalse(sess_map["tx-corrupt"]["can_resume"])
            self.assertTrue(sess_map["tx-corrupt"]["can_retry"])

            r_res = s2.retry_session("tx-corrupt")
            self.assertTrue(r_res["ok"])
            self.assertEqual(r_res["action"], "retried")
            for _ in range(80):
                if s2.history.get_by_id("tx-corrupt")["state"] == "uploaded":
                    break
                time.sleep(0.05)
            ret = s2.retrieve_transfer("tx-corrupt")
            self.assertTrue(ret["ok"])
            self.assertEqual(hashlib.sha256(Path(ret["output_path"]).read_bytes()).hexdigest(), sha_r)

            # 2) Unrecoverable: incomplete upload + missing source file -> Discard
            src_u, _, _ = self._seed_partial_upload(base, s2, tid="tx-lost", uploaded_indices=(0,))
            src_u.unlink()
            diag_lost = {x["transfer_id"]: x for x in s2.list_recoverable_sessions()["sessions"]}["tx-lost"]
            self.assertEqual(diag_lost["recovery_status"], "unrecoverable")
            self.assertFalse(diag_lost["can_resume"])
            self.assertFalse(diag_lost["can_retry"])
            self.assertTrue(diag_lost["can_discard"])
            bad_res = s2.resume_session("tx-lost")
            self.assertFalse(bad_res["ok"])
            self.assertEqual(bad_res["status_code"], 400)

            disc = s2.discard_session("tx-lost")
            self.assertTrue(disc["ok"])
            self.assertEqual(s2.history.get_by_id("tx-lost")["state"], "cancelled")
            self.assertEqual(s2.list_recoverable_sessions()["counts"]["total"], 0)

    def test_mid_download_recovery_reuses_valid_and_refetches_corrupt_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db, runs, settings = base / "h.db", base / "runs", base / "s.json"
            s1 = TransferService(
                config_path=base / "m.json", db_path=db, work_dir=runs, settings_path=settings, persist_mock=True
            )
            src, mf_path, orig_sha = self._seed_partial_upload(
                base, s1, tid="tx-dl-rec", uploaded_indices=(0, 1, 2), chunk_count=3, db_state="downloading"
            )
            # Delete source file — retrieval recovery does NOT need the original source!
            src.unlink()
            s1.history.set_operation_kind("tx-dl-rec", "download", state="downloading")

            # Seed chunk 0 valid, chunk 1 corrupt, chunk 2 missing
            dl_dir = runs / "tx-dl-rec" / "downloaded"
            dl_dir.mkdir(parents=True, exist_ok=True)
            chunks_dir = runs / "tx-dl-rec" / "chunks"
            (dl_dir / chunk_filename(0)).write_bytes((chunks_dir / chunk_filename(0)).read_bytes())
            (dl_dir / chunk_filename(1)).write_bytes(b"X" * 65_536)  # same size, corrupt content

            # Restart & verify diagnosis + recovery
            s2 = TransferService(
                config_path=base / "m.json", db_path=db, work_dir=runs, settings_path=settings, persist_mock=True
            )
            diag = s2.list_recoverable_sessions()["sessions"][0]
            self.assertEqual(diag["recovery_status"], "resumable")
            self.assertEqual(diag["operation_kind"], "download")
            self.assertEqual(diag["confirmed_chunks"], 1)  # chunk 0 valid
            self.assertEqual(diag["corrupt_local_chunks"], 1)  # chunk 1 corrupt

            rec = s2.resume_session("tx-dl-rec")
            self.assertTrue(rec["ok"])
            self.assertEqual(rec["action"], "resumed_download")
            self.assertTrue(rec["verified"])
            self.assertEqual(hashlib.sha256(Path(rec["output_path"]).read_bytes()).hexdigest(), orig_sha)

    def test_http_api_roundtrip_ui_markers_and_secret_hygiene(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db, runs, settings = base / "h.db", base / "runs", base / "s.json"
            svc = TransferService(
                config_path=base / "m.json", db_path=db, work_dir=runs, settings_path=settings, persist_mock=True
            )
            src, _, _ = self._seed_partial_upload(base, svc, tid="tx-api", uploaded_indices=(0, 1))
            src.unlink()
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/recovery/sessions") as r:
                    data = json.loads(r.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["counts"]["unrecoverable"], 1)

                req_d = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/recovery/discard",
                    data=json.dumps({"transfer_id": "tx-api"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_d) as r:
                    disc = json.loads(r.read().decode("utf-8"))
                self.assertTrue(disc["ok"])
            finally:
                server.shutdown()
                server.server_close()

        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        for marker in (
            "uploadRecoveryBanner",
            "sessionRecoveryCard",
            "loadRecoverySessions",
            "/api/recovery/sessions",
            "/api/recovery/resume",
            "/api/recovery/retry",
            "/api/recovery/discard",
        ):
            self.assertIn(marker, html, f"Missing UI marker: {marker}")

        for path in (
            ROOT / "src" / "tams" / "session_recovery.py",
            ROOT / "src" / "tams" / "ui_theme.css",
            ROOT / "docs" / "agent_handoff.md",
            Path(__file__),
        ):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(text), text, f"Secret pattern flagged in {path.name}")


if __name__ == "__main__":
    unittest.main()
