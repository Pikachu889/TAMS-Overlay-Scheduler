"""Phase 26 tests: recent save folders, reveal safety, and non-regression."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.settings import SettingsStore
from tams.ui_service import TransferService, make_handler


class TestPhase26Workflow(unittest.TestCase):
    def test_recent_output_dirs_persistence_dedup_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "settings.json"
            store = SettingsStore(p)
            store.record_recent_output_dir("C:\\Out\\A")
            store.record_recent_output_dir("C:\\Out\\B")
            store.record_recent_output_dir("C:\\Out\\A")
            reloaded = SettingsStore(p).load()
            self.assertEqual(reloaded["recent_output_dirs"], ["C:\\Out\\A", "C:\\Out\\B"])

            with self.assertRaises(ValueError):
                store.save({"recent_output_dirs": ["../escape"]})

    def test_reveal_enforces_managed_path_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_dir = base / "runs"
            tx_dir = work_dir / "tx-ok"
            tx_dir.mkdir(parents=True)
            inside = tx_dir / "verified_a.bin"
            inside.write_bytes(b"ok")

            outside = base / "outside.bin"
            outside.write_bytes(b"no")

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=work_dir,
                settings_path=base / "settings.json",
            )
            for tid, path in (("tx-ok", inside), ("tx-out", outside)):
                service.history.upsert({
                    "transfer_id": tid,
                    "filename": path.name,
                    "size_bytes": 2,
                    "chunk_size_bytes": 2,
                    "chunk_count": 1,
                    "policy": "tams",
                    "mode": "mock",
                    "state": "verified",
                    "bytes_uploaded": 2,
                    "bytes_downloaded": 2,
                    "bytes_verified": 2,
                    "whole_file_sha256": "a" * 64,
                    "output_path": str(path),
                    "manifest_path": None,
                    "error": None,
                    "category": "",
                    "created_at": "2026-12-25T00:00:00Z",
                    "updated_at": "2026-12-25T00:00:00Z",
                })

            # Outside managed root rejected (403)
            res_out = service.reveal_saved_file("tx-out")
            self.assertFalse(res_out["ok"])
            self.assertEqual(res_out["status_code"], 403)

            # Inside managed root invokes explorer without shell=True
            with mock.patch("tams.ui_service.subprocess.Popen") as popen_mock:
                res_ok = service.reveal_saved_file("tx-ok")
                self.assertTrue(res_ok["ok"])
                popen_mock.assert_called_once()
                _, kwargs = popen_mock.call_args
                self.assertFalse(kwargs.get("shell", False))


if __name__ == "__main__":
    unittest.main()
