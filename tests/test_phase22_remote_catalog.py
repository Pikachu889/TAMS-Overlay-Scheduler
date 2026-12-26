"""Phase 22 tests: remote catalog persistence, migration, missing refs, availability."""

from __future__ import annotations

import contextlib
import json
import sqlite3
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

from tams.manifest import ChunkRecord, ChunkState, RemoteObjectRef, TransferManifest, TransferState
from tams.ui_service import HistoryStore, TransferService, make_handler


class TestPhase22RemoteCatalog(unittest.TestCase):
    def test_migration_preserves_verified_records_with_unknown_availability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            with contextlib.closing(sqlite3.connect(db)) as conn:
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
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO transfers VALUES ('tx-v','a.bin',10,10,1,'tams','live','verified',10,10,10,NULL,NULL,NULL,NULL,'','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
                )
                conn.commit()

            store = HistoryStore(db)
            row = store.get_by_id("tx-v")
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row["state"], "verified")
            self.assertEqual(row["availability_state"], "unknown")
            self.assertIsNone(row["last_retrieved_at"])

    def test_uploaded_visible_after_restart_without_local_copy_and_check_availability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "remote_only.bin"
            src.write_bytes(b"R" * 131_072)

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

            # In-session availability check sees uploaded mock object as available
            chk = s1.check_availability(tid)
            self.assertTrue(chk["ok"])
            self.assertEqual(chk["availability_state"], "available")

            # Simulate restart (fresh TransferService on same DB & work_dir, no local output)
            s2 = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            items = s2.get_library()
            self.assertEqual(len(items), 1)
            it = items[0]
            self.assertEqual(it["transfer_id"], tid)
            self.assertEqual(it["state"], "uploaded")
            self.assertFalse(it["has_local_output"])
            self.assertEqual(it["remote_refs_present"], 1)
            self.assertEqual(it["remote_refs_expected"], 1)
            self.assertTrue(it["can_retrieve_remote"])

            # Failed retrieval after restart preserves catalog entry intact
            fail_ret = s2.retrieve_transfer(tid)
            self.assertFalse(fail_ret["ok"])
            still = s2.history.get_by_id(tid)
            self.assertIsNotNone(still)
            assert still is not None
            self.assertEqual(still["availability_state"], "unavailable")
            self.assertTrue(Path(still["manifest_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
