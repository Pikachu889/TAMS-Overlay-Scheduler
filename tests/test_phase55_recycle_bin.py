"""Phase 55 tests: Recycle Bin soft delete, restore, permanent delete confirmation, provider limitations."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import sqlite3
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

from tams.contracts import (
    DestinationRef,
    ProviderError,
    ProviderErrorCode,
    ProviderOperation,
    ProviderResult,
    RemoteObjectRef,
)
from tams.local_store import load_manifest
from tams.manifest import ChunkRecord, ChunkState, TransferManifest, TransferState
from tams.security import redact_secrets
from tams.ui_service import HistoryStore, TransferService, make_handler


def _req_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestPhase55RecycleBin(unittest.TestCase):
    def test_pre_phase55_db_migration_preserves_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy55.db"
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    """
                    CREATE TABLE transfers (
                        transfer_id TEXT PRIMARY KEY,
                        filename TEXT NOT NULL,
                        size_bytes INTEGER NOT NULL,
                        chunk_size_bytes INTEGER NOT NULL,
                        chunk_count INTEGER NOT NULL,
                        policy TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        state TEXT NOT NULL,
                        bytes_uploaded INTEGER NOT NULL DEFAULT 0,
                        bytes_downloaded INTEGER NOT NULL DEFAULT 0,
                        bytes_verified INTEGER NOT NULL DEFAULT 0,
                        whole_file_sha256 TEXT,
                        output_path TEXT,
                        manifest_path TEXT,
                        error TEXT,
                        category TEXT NOT NULL DEFAULT '',
                        availability_state TEXT NOT NULL DEFAULT 'unknown',
                        last_retrieved_at TEXT,
                        is_favorite INTEGER NOT NULL DEFAULT 0,
                        collection_id TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO transfers (
                        transfer_id, filename, size_bytes, chunk_size_bytes, chunk_count,
                        policy, mode, state, whole_file_sha256, created_at, updated_at
                    ) VALUES ('tx-old', 'notes.txt', 100, 1024, 1, 'tams', 'mock', 'uploaded',
                              'abc', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')
                    """
                )
                conn.commit()
            store = HistoryStore(db_path)
            row = store.get_by_id("tx-old")
            assert row is not None
            self.assertIsNone(row["deleted_at"])
            self.assertEqual(store.count_trash(), 0)
            self.assertEqual(len(store.query()), 1)

    def test_soft_delete_restore_and_confirmed_permanent_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_dir = base / "runs"
            work_dir.mkdir()
            custom_dir = base / "external_saved"
            custom_dir.mkdir()

            f1 = base / "report.bin"
            f2 = base / "temp_item.bin"
            payload1 = b"phase55-keep-restore-" * 400
            payload2 = b"phase55-delete-forever-" * 300
            f1.write_bytes(payload1)
            f2.write_bytes(payload2)
            sha1 = hashlib.sha256(payload1).hexdigest()

            service = TransferService(
                config_path=base / "missing.json",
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

                def upload(src: Path) -> str:
                    _, st = _req_json(
                        f"{url}/api/start",
                        "POST",
                        {
                            "source_path": str(src),
                            "chunk_size_bytes": 4096,
                            "policy": "tams",
                            "destinations": ["mock:tams-mock-1"],
                        },
                    )
                    for _ in range(80):
                        _, cur = _req_json(f"{url}/api/status")
                        if cur.get("state") in ("uploaded", "verified", "failed"):
                            break
                        time.sleep(0.03)
                    return st["transfer_id"]

                tid1 = upload(f1)
                tid2 = upload(f2)

                # Save a copy of f2 in external custom folder -> must NOT be removed on permanent delete
                _, dl2 = _req_json(
                    f"{url}/api/library/download",
                    "POST",
                    {"transfer_id": tid2, "output_dir": str(custom_dir)},
                )
                self.assertTrue(dl2["verified"])
                ext_copy = Path(dl2["output_path"])
                self.assertTrue(ext_copy.is_file())

                # Put tid1 in a collection
                _, col_res = _req_json(f"{url}/api/collections", "POST", {"name": "Projects"})
                col_id = col_res["collection"]["collection_id"]
                _req_json(f"{url}/api/library/move", "POST", {"transfer_id": tid1, "collection_id": col_id})

                # Cannot permanently delete directly before moving to Recycle Bin
                c_direct, _ = _req_json(
                    f"{url}/api/library/delete_permanent",
                    "POST",
                    {"transfer_id": tid1, "confirm": True},
                )
                self.assertEqual(c_direct, 400)

                # 1. Soft delete tid1 -> hidden from Library, Collection counts, and Storage Overview
                c_tr, r_tr = _req_json(f"{url}/api/library/trash", "POST", {"transfer_id": tid1})
                self.assertEqual(c_tr, 200)
                self.assertEqual(r_tr["trash_count"], 1)

                _, lib = _req_json(f"{url}/api/library")
                self.assertEqual([x["transfer_id"] for x in lib["transfers"]], [tid2])
                _, cols = _req_json(f"{url}/api/collections")
                self.assertEqual(cols["total_files"], 1)
                self.assertEqual(cols["trash_count"], 1)
                self.assertEqual(cols["collections"][0]["file_count"], 0)
                _, ov = _req_json(f"{url}/api/storage/overview")
                self.assertEqual(ov["catalog"]["total_files"], 1)

                # Appears in Recycle Bin with honest provider deletion limitations
                _, trash = _req_json(f"{url}/api/library/trash")
                self.assertEqual(trash["count"], 1)
                self.assertEqual(trash["transfers"][0]["transfer_id"], tid1)
                lim_provs = {x["provider"] for x in trash["provider_limitations"]}
                self.assertTrue({"local", "discord", "telegram", "r2"}.issubset(lim_provs))

                # 2. Restore tid1 -> returns to original collection with intact hash & download
                c_res, r_res = _req_json(f"{url}/api/library/restore", "POST", {"transfer_id": tid1})
                self.assertEqual(c_res, 200)
                self.assertEqual(r_res["collection_id"], col_id)
                self.assertEqual(r_res["trash_count"], 0)
                _, dl1 = _req_json(f"{url}/api/library/download", "POST", {"transfer_id": tid1})
                self.assertTrue(dl1["verified"])
                self.assertEqual(hashlib.sha256(Path(dl1["output_path"]).read_bytes()).hexdigest(), sha1)

                # 3. Soft delete tid1, delete its collection, restore -> falls back safely to Unfiled
                _req_json(f"{url}/api/library/trash", "POST", {"transfer_id": tid1})
                _req_json(f"{url}/api/collections/delete", "POST", {"collection_id": col_id})
                _, r_res2 = _req_json(f"{url}/api/library/restore", "POST", {"transfer_id": tid1})
                self.assertIsNone(r_res2["collection_id"])

                # 4. Permanent delete requires confirm=true; removes local workspace dir, preserves external copy
                _req_json(f"{url}/api/library/trash", "POST", {"transfer_id": tid2})
                c_noconf, _ = _req_json(
                    f"{url}/api/library/delete_permanent",
                    "POST",
                    {"transfer_id": tid2, "confirm": False},
                )
                self.assertEqual(c_noconf, 400)

                tx2_dir = work_dir / tid2
                self.assertTrue(tx2_dir.is_dir())
                mf2 = load_manifest(tx2_dir / "manifest.json")
                refs2 = [ref for ch in mf2.chunks for ref in ch.remote_refs]
                self.assertGreater(len(refs2), 0)
                for ref in refs2:
                    self.assertIsNotNone(service._shared_mock_adapter._read_blob(ref.remote_id))

                c_del, r_del = _req_json(
                    f"{url}/api/library/delete_permanent",
                    "POST",
                    {"transfer_id": tid2, "confirm": True},
                )
                self.assertEqual(c_del, 200)
                self.assertTrue(r_del["local_workspace_removed"])
                self.assertTrue(r_del["remote_deleted"])
                self.assertEqual(r_del["remote_delete_summary"]["attempted"], len(refs2))
                self.assertEqual(r_del["remote_delete_summary"]["deleted"], len(refs2))
                self.assertEqual(r_del["remote_delete_summary"]["failed"], 0)
                for ref in refs2:
                    self.assertIsNone(service._shared_mock_adapter._read_blob(ref.remote_id))
                self.assertFalse(tx2_dir.exists())
                self.assertTrue(ext_copy.is_file())
                self.assertIsNone(service.history.get_by_id(tid2))

                # 5. Empty Recycle Bin requires confirm=true and calls remote delete APIs
                _req_json(f"{url}/api/library/trash", "POST", {"transfer_id": tid1})
                c_emp_no, _ = _req_json(f"{url}/api/library/trash/empty", "POST", {"confirm": False})
                self.assertEqual(c_emp_no, 400)
                c_emp, r_emp = _req_json(f"{url}/api/library/trash/empty", "POST", {"confirm": True})
                self.assertEqual(c_emp, 200)
                self.assertEqual(r_emp["deleted_count"], 1)
                self.assertTrue(r_emp["remote_deleted"])
                self.assertGreater(r_emp["remote_delete_summary"]["deleted"], 0)
                self.assertEqual(service.history.count_trash(), 0)
            finally:
                server.shutdown()
                server.server_close()

    def test_permanent_delete_calls_provider_adapter_apis_and_handles_failures(self) -> None:
        class _FakeDeleteAdapter:
            def __init__(self, should_fail: bool = False) -> None:
                self.should_fail = should_fail
                self.deleted_ids: list[str] = []

            async def delete(self, remote_ref: RemoteObjectRef) -> ProviderResult[bool]:
                now = time.time()
                dest = DestinationRef(remote_ref.provider, remote_ref.destination_alias)
                if self.should_fail:
                    return ProviderResult(
                        ProviderOperation.DELETE,
                        dest,
                        False,
                        now,
                        now,
                        1.0,
                        status_code=403,
                        error=ProviderError(
                            code=ProviderErrorCode.PERMISSION_DENIED,
                            message="Simulated permission denied",
                            retryable=False,
                        ),
                    )
                self.deleted_ids.append(remote_ref.remote_id)
                return ProviderResult(
                    ProviderOperation.DELETE,
                    dest,
                    True,
                    now,
                    now,
                    1.0,
                    value=True,
                    status_code=204,
                )

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_dir = base / "runs"
            tx_dir = work_dir / "tx-multi"
            tx_dir.mkdir(parents=True)
            mf_path = tx_dir / "manifest.json"
            digest = hashlib.sha256(b"abc").hexdigest()
            mf = TransferManifest(
                transfer_id="tx-multi",
                original_filename="multi.bin",
                size_bytes=3,
                chunk_size_bytes=4096,
                chunk_count=1,
                whole_file_sha256=digest,
                state=TransferState.UPLOADED,
                chunks=[
                    ChunkRecord(
                        chunk_id=0,
                        offset=0,
                        size_bytes=3,
                        sha256=digest,
                        state=ChunkState.UPLOADED,
                        attempts=1,
                        remote_refs=[
                            RemoteObjectRef(provider="discord", destination_alias="tams-test-1", remote_id="msg-123"),
                            RemoteObjectRef(provider="r2", destination_alias="tams-r2-1", remote_id="transfers/tx-multi/chunk_00000000.bin"),
                            RemoteObjectRef(provider="telegram", destination_alias="tams-test-1", remote_id="tg-file-1", container_id="77"),
                        ],
                    )
                ],
            )
            mf_path.write_text(json.dumps(mf.to_dict(), indent=2), encoding="utf-8")

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=work_dir,
                settings_path=base / "settings.json",
            )
            d_fake = _FakeDeleteAdapter(should_fail=False)
            r_fake = _FakeDeleteAdapter(should_fail=False)
            t_fake = _FakeDeleteAdapter(should_fail=True)

            summary = asyncio.run(
                service._delete_remote_chunks(
                    mf_path,
                    adapter_overrides={"discord": d_fake, "r2": r_fake, "telegram": t_fake},
                )
            )
            self.assertEqual(summary["attempted"], 3)
            self.assertEqual(summary["deleted"], 2)
            self.assertEqual(summary["failed"], 1)
            self.assertEqual(d_fake.deleted_ids, ["msg-123"])
            self.assertEqual(r_fake.deleted_ids, ["transfers/tx-multi/chunk_00000000.bin"])
            self.assertEqual(summary["by_provider"]["discord"]["deleted"], 1)
            self.assertEqual(summary["by_provider"]["r2"]["deleted"], 1)
            self.assertEqual(summary["by_provider"]["telegram"]["failed"], 1)

            # Unconfigured providers fail gracefully without blocking local permanent delete
            service.history.upsert(
                {
                    "transfer_id": "tx-multi",
                    "filename": "multi.bin",
                    "size_bytes": 3,
                    "chunk_size_bytes": 4096,
                    "chunk_count": 1,
                    "policy": "tams",
                    "mode": "live",
                    "state": "uploaded",
                    "bytes_uploaded": 3,
                    "whole_file_sha256": digest,
                    "manifest_path": str(mf_path),
                    "created_at": "2026-12-20T00:00:00Z",
                    "updated_at": "2026-12-20T00:00:00Z",
                }
            )
            service.soft_delete_transfer("tx-multi")
            res = service.permanent_delete_transfer("tx-multi", confirm=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["local_workspace_removed"])
            self.assertFalse(res["remote_deleted"])
            self.assertEqual(res["remote_delete_summary"]["attempted"], 3)
            self.assertEqual(res["remote_delete_summary"]["failed"], 3)
            self.assertEqual(redact_secrets(json.dumps(res)), json.dumps(res))

    def test_ui_recycle_bin_wiring_and_no_secrets(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        js = (ROOT / "src" / "tams" / "ui_shared.js").read_text(encoding="utf-8")

        for blob in (html, css, js):
            self.assertEqual(redact_secrets(blob), blob)

        for token in (
            'id="colBtnTrash"',
            'id="colCountTrash"',
            'id="libTrashBar"',
            'id="trashLimitationNote"',
            'id="btnEmptyTrash"',
            "function _renderTrashLibrary(",
            "async function moveToTrash(",
            "async function restoreFromTrash(",
            "async function permanentDeleteFromTrash(",
            "async function emptyTrashPrompt()",
            "Provider deletion limitations",
            "Move to Recycle Bin",
            "/api/library/trash",
            "/api/library/restore",
            "/api/library/delete_permanent",
        ):
            self.assertIn(token, html, msg=f"missing {token}")

        self.assertIn(".trash-banner", css)
        self.assertIn("trash:", js)


if __name__ == "__main__":
    unittest.main()
