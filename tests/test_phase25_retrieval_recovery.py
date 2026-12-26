"""Phase 25 tests: retrieval resume, corrupt-chunk re-fetch, overwrite, missing refs."""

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

from tams.contracts import (
    DestinationRef,
    ProviderCapabilities,
    ProviderOperation,
    ProviderResult,
    RemoteObjectRef,
)
from tams.local_store import (
    chunk_filename,
    load_manifest,
    reassemble_file_streaming,
    save_manifest_atomic,
    split_file_streaming,
    verify_reassembled_file,
)
from tams.manifest import ChunkState, TransferState
from tams.multipath_scheduler import RouteDescriptor, schedule_download_multipath
from tams.ui_service import TransferService, make_handler


class CountingMockAdapter:
    def __init__(self, blobs: dict[str, bytes]) -> None:
        self._blobs = blobs
        self.download_calls: list[str] = []

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities("mock", True, True, True, True, True, 16 * 1024 * 1024)

    async def upload(self, destination, chunk_id, data, *, filename=None, transfer_id=None):
        raise NotImplementedError

    async def lookup(self, destination, remote_id):
        raise NotImplementedError

    async def list_objects(self, destination, *, limit=100, cursor=None):
        raise NotImplementedError

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        self.download_calls.append(remote_ref.remote_id)
        data = self._blobs[remote_ref.remote_id]
        now = time.time()
        return ProviderResult(
            ProviderOperation.DOWNLOAD,
            DestinationRef("mock", remote_ref.destination_alias),
            True, now, now, 1.0, value=data, bytes_transferred=len(data), status_code=200,
        )

    async def delete(self, remote_ref):
        raise NotImplementedError


class TestPhase25RetrievalRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_resume_skips_valid_chunk_and_refetches_corrupt_chunk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src.bin"
            cdir = base / "chunks"
            dldir = base / "dl"
            dldir.mkdir()
            mf_path = base / "manifest.json"
            out = base / "restored.bin"
            payload = bytes((i * 17) % 256 for i in range(6000))
            src.write_bytes(payload)

            mf = split_file_streaming(src, cdir, mf_path, 2000)  # 3 chunks
            blobs: dict[str, bytes] = {}
            for rec in mf.chunks:
                raw = (cdir / chunk_filename(rec.chunk_id)).read_bytes()
                rid = f"r-{rec.chunk_id}"
                blobs[rid] = raw
                rec.remote_refs.append(RemoteObjectRef("mock", "tams-mock-1", rid, size_bytes=len(raw), checksum_sha256=rec.sha256))

            # Chunk 0: already downloaded and VALID (must be reused, NOT re-fetched!)
            (dldir / chunk_filename(0)).write_bytes(blobs["r-0"])
            mf.chunks[0].state = ChunkState.DOWNLOADED

            # Chunk 1: already downloaded but CORRUPTED (must be re-fetched!)
            corrupt = bytearray(blobs["r-1"])
            corrupt[5] ^= 0xFF
            (dldir / chunk_filename(1)).write_bytes(bytes(corrupt))
            mf.chunks[1].state = ChunkState.DOWNLOADED

            # Chunk 2: missing (must be fetched!)
            mf.chunks[2].state = ChunkState.UPLOADED
            save_manifest_atomic(mf, mf_path)

            adapter = CountingMockAdapter(blobs)
            routes = [RouteDescriptor(DestinationRef("mock", "tams-mock-1"), adapter)]
            await schedule_download_multipath(routes, mf_path, dldir, num_workers=2)

            self.assertEqual(sorted(adapter.download_calls), ["r-1", "r-2"])
            done = reassemble_file_streaming(mf_path, dldir, out)
            self.assertEqual(done.state, TransferState.VERIFIED)
            self.assertTrue(verify_reassembled_file(done, out))

    def test_overwrite_confirmation_traversal_and_missing_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "item.bin"
            payload = b"P" * 131_072
            src.write_bytes(payload)
            save_dir = base / "custom_out"
            save_dir.mkdir()
            existing = save_dir / "item.bin"
            existing.write_bytes(b"OLD")

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            started = service.start_transfer(
                source_path=str(src),
                destinations=["mock:tams-mock-1"],
                chunk_size_bytes=131_072,
            )
            tid = started["transfer_id"]
            for _ in range(50):
                if service.get_status().get("state") == "uploaded":
                    break
                time.sleep(0.05)

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"
                # 1. Existing file blocks without overwrite=true (HTTP 409)
                req_409 = urllib.request.Request(
                    f"{url}/api/retrieve",
                    data=json.dumps({"transfer_id": tid, "output_dir": str(save_dir), "overwrite": False}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_409)
                self.assertEqual(ctx.exception.code, 409)
                self.assertEqual(existing.read_bytes(), b"OLD")

                # 2. Traversal rejected (HTTP 400)
                req_trav = urllib.request.Request(
                    f"{url}/api/retrieve",
                    data=json.dumps({"transfer_id": tid, "output_dir": "../escape"}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(req_trav)
                self.assertEqual(ctx2.exception.code, 400)

                # 3. Explicit overwrite=true succeeds and verifies SHA-256
                req_ok = urllib.request.Request(
                    f"{url}/api/retrieve",
                    data=json.dumps({"transfer_id": tid, "output_dir": str(save_dir), "overwrite": True}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ok = json.loads(urllib.request.urlopen(req_ok).read().decode())
                self.assertTrue(ok["ok"])
                self.assertEqual(existing.read_bytes(), payload)

                # 4. Missing remote refs reported cleanly without deleting catalog entry
                mf_p = Path(service.history.get_by_id(tid)["manifest_path"])
                mf = load_manifest(mf_p)
                mf.chunks[0].remote_refs.clear()
                save_manifest_atomic(mf, mf_p)
                miss = service.retrieve_transfer(tid, output_dir=str(save_dir), overwrite=True)
                self.assertFalse(miss["ok"])
                self.assertEqual(miss["missing_chunks"], [0])
                self.assertIsNotNone(service.history.get_by_id(tid))
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
