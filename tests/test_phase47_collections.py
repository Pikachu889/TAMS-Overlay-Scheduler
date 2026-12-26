"""Phase 47 tests: collections/folders CRUD, migration, identity preservation, UI wiring."""

from __future__ import annotations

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

from tams.security import redact_secrets
from tams.ui_service import HistoryStore, TransferService, make_handler


def _json_req(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, json.loads(body) if body else {}


class TestPhase47Collections(unittest.TestCase):
    def test_pre_phase47_db_migration_preserves_existing_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(db_path)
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
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO transfers (
                    transfer_id, filename, size_bytes, chunk_size_bytes, chunk_count,
                    policy, mode, state, whole_file_sha256, category, created_at, updated_at
                ) VALUES ('tx-legacy', 'old.pdf', 2048, 1024, 2, 'tams', 'mock', 'uploaded',
                          'abc123', 'archive', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')
                """
            )
            conn.commit()
            conn.close()

            store = HistoryStore(db_path)
            row = store.get_by_id("tx-legacy")
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row["filename"], "old.pdf")
            self.assertEqual(row["whole_file_sha256"], "abc123")
            self.assertIsNone(row["collection_id"])
            total, unfiled = store.count_collection_overview()
            self.assertEqual((total, unfiled), (1, 1))
            self.assertEqual(store.list_collections(), [])

    def test_collections_crud_cycle_protection_and_identity_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_dir = base / "runs"
            work_dir.mkdir()
            src = base / "notes.bin"
            payload = b"phase47-integrity-payload-" * 500
            src.write_bytes(payload)
            orig_sha = hashlib.sha256(payload).hexdigest()

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=work_dir,
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"

                # Upload one real mock file so we can verify download works after moving.
                code, started = _json_req(
                    f"{url}/api/start",
                    method="POST",
                    payload={
                        "source_path": str(src),
                        "chunk_size_bytes": 4096,
                        "policy": "tams",
                        "destinations": ["mock:dest-1"],
                    },
                )
                self.assertEqual(code, 200)
                tid = started["transfer_id"]
                for _ in range(80):
                    _, st = _json_req(f"{url}/api/status")
                    if st.get("state") in ("uploaded", "verified", "failed"):
                        break
                    time.sleep(0.05)
                before = service.history.get_by_id(tid)
                assert before is not None
                self.assertEqual(before["state"], "uploaded")

                # 1. Create root and nested collections; validate bad names and duplicate siblings
                code, c_bad = _json_req(f"{url}/api/collections", "POST", {"name": "bad/name"})
                self.assertEqual(code, 400)
                self.assertFalse(c_bad["ok"])

                code, c_empty = _json_req(f"{url}/api/collections", "POST", {"name": "   "})
                self.assertEqual(code, 400)

                code, c_root_res = _json_req(f"{url}/api/collections", "POST", {"name": "Coursework"})
                self.assertEqual(code, 200)
                c_root = c_root_res["collection"]

                code, c_dup = _json_req(f"{url}/api/collections", "POST", {"name": "coursework"})
                self.assertEqual(code, 409)

                code, c_other_res = _json_req(f"{url}/api/collections", "POST", {"name": "Backups"})
                self.assertEqual(code, 200)
                c_other = c_other_res["collection"]

                code, c_sub_res = _json_req(
                    f"{url}/api/collections",
                    "POST",
                    {"name": "Networks", "parent_id": c_root["collection_id"]},
                )
                self.assertEqual(code, 200)
                c_sub = c_sub_res["collection"]
                self.assertEqual(c_sub["path_label"], "Coursework / Networks")
                self.assertEqual(c_sub["depth"], 1)

                # 2. Move file into nested subfolder and verify identity metadata is untouched
                code, mv = _json_req(
                    f"{url}/api/library/move",
                    "POST",
                    {"transfer_id": tid, "collection_id": c_sub["collection_id"]},
                )
                self.assertEqual(code, 200)
                self.assertEqual(mv["collection_path"], "Coursework / Networks")

                after = service.history.get_by_id(tid)
                assert after is not None
                for key in (
                    "transfer_id",
                    "filename",
                    "size_bytes",
                    "whole_file_sha256",
                    "manifest_path",
                    "output_path",
                    "state",
                    "updated_at",
                ):
                    self.assertEqual(after[key], before[key], msg=f"{key} changed after move")

                # Upsert must preserve collection_id
                service.history.upsert({**after, "bytes_downloaded": 0})
                self.assertEqual(
                    service.history.get_by_id(tid)["collection_id"], c_sub["collection_id"]
                )

                # 3. Filter queries
                _, lib_all = _json_req(f"{url}/api/library")
                self.assertEqual(len(lib_all["transfers"]), 1)
                _, lib_sub = _json_req(f"{url}/api/library?collection_id={c_sub['collection_id']}")
                self.assertEqual([x["transfer_id"] for x in lib_sub["transfers"]], [tid])
                _, lib_unf = _json_req(f"{url}/api/library?collection_id=__unfiled__")
                self.assertEqual(lib_unf["transfers"], [])
                _, col_list = _json_req(f"{url}/api/collections")
                by_id = {c["collection_id"]: c for c in col_list["collections"]}
                self.assertEqual(by_id[c_root["collection_id"]]["total_file_count"], 1)
                self.assertEqual(by_id[c_sub["collection_id"]]["file_count"], 1)

                # 4. Rename parent updates nested path label cleanly
                code, ren = _json_req(
                    f"{url}/api/collections/rename",
                    "POST",
                    {"collection_id": c_root["collection_id"], "name": "University"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(ren["collection"]["name"], "University")
                _, item_res = _json_req(f"{url}/api/library/item?transfer_id={tid}")
                self.assertEqual(item_res["item"]["collection_path"], "University / Networks")

                # 5. Move folder cycle check and valid re-parent
                code, cyc = _json_req(
                    f"{url}/api/collections/move",
                    "POST",
                    {"collection_id": c_root["collection_id"], "parent_id": c_sub["collection_id"]},
                )
                self.assertEqual(code, 400)
                self.assertFalse(cyc["ok"])

                code, mv_col = _json_req(
                    f"{url}/api/collections/move",
                    "POST",
                    {"collection_id": c_sub["collection_id"], "parent_id": c_other["collection_id"]},
                )
                self.assertEqual(code, 200)
                self.assertEqual(mv_col["collection"]["path_label"], "Backups / Networks")

                # 6. Moved file still downloads & verifies byte-for-byte
                code, dl = _json_req(f"{url}/api/library/download", "POST", {"transfer_id": tid})
                self.assertEqual(code, 200)
                self.assertTrue(dl["verified"])
                self.assertEqual(
                    hashlib.sha256(Path(dl["output_path"]).read_bytes()).hexdigest(), orig_sha
                )
                # collection_id preserved even after state transition to verified
                self.assertEqual(
                    service.history.get_by_id(tid)["collection_id"], c_sub["collection_id"]
                )

                # 7. Delete parent promotes child collection; delete child moves file to parent/unfiled
                code, del_sub = _json_req(
                    f"{url}/api/collections/delete",
                    "POST",
                    {"collection_id": c_sub["collection_id"]},
                )
                self.assertEqual(code, 200)
                self.assertEqual(del_sub["moved_files"], 1)
                self.assertEqual(
                    service.history.get_by_id(tid)["collection_id"], c_other["collection_id"]
                )

                code, del_other = _json_req(
                    f"{url}/api/collections/delete",
                    "POST",
                    {"collection_id": c_other["collection_id"]},
                )
                self.assertEqual(code, 200)
                self.assertIsNone(service.history.get_by_id(tid)["collection_id"])
                self.assertEqual(service.history.count_collection_overview(), (1, 1))
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_collections_wiring_and_no_secrets(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        js = (ROOT / "src" / "tams" / "ui_shared.js").read_text(encoding="utf-8")

        for blob in (html, css, js):
            self.assertEqual(redact_secrets(blob), blob)

        for token in (
            'class="lib-layout"',
            'class="lib-collections-rail"',
            'id="libCollectionTree"',
            'id="libCollectionBar"',
            'id="libSubfolders"',
            'id="tamsDialogSelectWrap"',
            "function openSelectDialog(",
            "async function loadCollections()",
            "async function createCollectionPrompt(",
            "async function renameCollectionPrompt(",
            "async function moveCollectionPrompt(",
            "async function deleteCollectionPrompt(",
            "async function moveFilePrompt(",
            "Move to collection…",
            "/api/library/move",
        ):
            self.assertIn(token, html, msg=f"missing {token}")

        self.assertIn(".lib-layout", css)
        self.assertIn(".lib-collections-rail", css)
        self.assertIn("folder:", js)
        self.assertIn("folder_plus:", js)


if __name__ == "__main__":
    unittest.main()
