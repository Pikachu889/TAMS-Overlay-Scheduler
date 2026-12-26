"""Phase 11 File Library tests: migration, search/filter/sort, retrieve, import/export, .wav staging."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.manifest import ChunkRecord, ChunkState, TransferManifest, TransferState
from tams.ui_service import HistoryStore, TransferService, make_handler


class TestPhase11Library(unittest.TestCase):
    def test_non_destructive_migration_preserves_existing_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            # Create pre-Phase 11 table without 'category' column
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
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO transfers VALUES ('tx-old','song.wav',100,50,2,'tams','live','verified',100,100,100,NULL,NULL,NULL,NULL,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
                )
                conn.commit()

            store = HistoryStore(db)
            rows = store.query()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["transfer_id"], "tx-old")
            self.assertEqual(rows[0]["category"], "")

    def test_library_endpoints_and_wav_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "lib.db",
                work_dir=base / "runs",
            )
            verified_file = base / "verified_track.wav"
            wav_bytes = b"RIFF" + b"\x00" * 64 + b"WAVEfmt "
            verified_file.write_bytes(wav_bytes)

            service.history.upsert({
                "transfer_id": "tx-ver",
                "filename": "track.wav",
                "size_bytes": len(wav_bytes),
                "chunk_size_bytes": 1024,
                "chunk_count": 1,
                "policy": "tams",
                "mode": "mock",
                "state": "verified",
                "bytes_uploaded": len(wav_bytes),
                "bytes_downloaded": len(wav_bytes),
                "bytes_verified": len(wav_bytes),
                "whole_file_sha256": "a" * 64,
                "output_path": str(verified_file),
                "manifest_path": None,
                "error": None,
                "category": "Audio",
                "created_at": "2026-12-23T01:00:00Z",
                "updated_at": "2026-12-23T01:00:00Z",
            })
            service.history.upsert({
                "transfer_id": "tx-inc",
                "filename": "report.pdf",
                "size_bytes": 5000,
                "chunk_size_bytes": 2500,
                "chunk_count": 2,
                "policy": "tams",
                "mode": "mock",
                "state": "interrupted",
                "bytes_uploaded": 2500,
                "bytes_downloaded": 0,
                "bytes_verified": 0,
                "whole_file_sha256": None,
                "output_path": None,
                "manifest_path": None,
                "error": "Interrupted",
                "category": "Docs",
                "created_at": "2026-12-23T02:00:00Z",
                "updated_at": "2026-12-23T02:00:00Z",
            })

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"

                # 1. Search / filter / sort
                res = json.loads(urllib.request.urlopen(f"{url}/api/library?search=track&state=verified&category=audio").read().decode())
                self.assertEqual([r["transfer_id"] for r in res["transfers"]], ["tx-ver"])
                self.assertTrue(res["transfers"][0]["can_retrieve"])

                res_sort = json.loads(urllib.request.urlopen(f"{url}/api/library?sort=size_desc").read().decode())
                self.assertEqual([r["transfer_id"] for r in res_sort["transfers"]], ["tx-inc", "tx-ver"])

                # 2. Retrieve verified file succeeds
                got = urllib.request.urlopen(f"{url}/api/library/retrieve?transfer_id=tx-ver").read()
                self.assertEqual(got, wav_bytes)

                # 3. Retrieve incomplete file rejected
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{url}/api/library/retrieve?transfer_id=tx-inc")
                self.assertEqual(ctx.exception.code, 400)

                # 4. Import manifest with missing remote refs flags honestly
                mf = TransferManifest(
                    transfer_id="tx-imp",
                    original_filename="clip.wav",
                    size_bytes=2000,
                    chunk_size_bytes=1000,
                    chunk_count=2,
                    state=TransferState.VERIFIED,
                    chunks=[
                        ChunkRecord(0, 0, 1000, sha256="b" * 64, state=ChunkState.UPLOADED),
                        ChunkRecord(1, 1000, 1000, sha256="c" * 64, state=ChunkState.PENDING),
                    ],
                )
                req_imp = urllib.request.Request(
                    f"{url}/api/library/import",
                    data=json.dumps({"manifest": mf.to_dict(), "category": "Audio"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                imp = json.loads(urllib.request.urlopen(req_imp).read().decode())
                self.assertTrue(imp["ok"])
                self.assertNotEqual(imp["state"], "verified")
                self.assertEqual(imp["missing_remote_ref_chunks"], [0, 1])

                # 5. Export manifest returns valid JSON
                exported = json.loads(urllib.request.urlopen(f"{url}/api/library/export?transfer_id=tx-imp").read().decode())
                self.assertEqual(exported["transfer_id"], "tx-imp")

                # 6. .wav drag-and-drop staging works cleanly
                req_wav = urllib.request.Request(
                    f"{url}/api/stage_file?filename=my%20song.wav",
                    data=wav_bytes,
                    headers={"Content-Type": "application/octet-stream"},
                    method="POST",
                )
                staged = json.loads(urllib.request.urlopen(req_wav).read().decode())
                self.assertTrue(staged["ok"])
                self.assertEqual(staged["size_bytes"], len(wav_bytes))
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
