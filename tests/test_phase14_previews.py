"""Phase 14 tests: safe local previews, read-only archive inspection, fallback."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.previews import classify_file, inspect_archive_metadata, is_safe_preview_path
from tams.ui_service import TransferService, make_handler


class TestPhase14Previews(unittest.TestCase):
    def test_classification_allowlist_and_fallback(self) -> None:
        self.assertEqual(classify_file("photo.PNG")["preview_kind"], "image")
        self.assertEqual(classify_file("doc.pdf")["preview_kind"], "pdf")
        self.assertEqual(classify_file("song.wav")["preview_kind"], "audio")
        self.assertEqual(classify_file("clip.mp4")["preview_kind"], "video")
        self.assertEqual(classify_file("bundle.zip")["preview_kind"], "archive")
        self.assertEqual(classify_file("backup.tar.gz")["preview_kind"], "archive")
        self.assertEqual(classify_file("unknown.xyz")["preview_kind"], "none")

    def test_archive_inspection_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            zpath = base / "sample.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("hello.txt", "hello world")
                zf.writestr("dir/nested.bin", b"\x00" * 32)

            meta = inspect_archive_metadata(zpath)
            self.assertEqual(meta["format"], "zip")
            self.assertEqual(meta["total_entries"], 2)
            self.assertFalse(meta["truncated"])
            # Confirm no files were extracted alongside the archive
            self.assertEqual(sorted(p.name for p in base.iterdir()), ["sample.zip"])

    def test_preview_endpoints_and_path_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_dir = base / "runs"
            work_dir.mkdir()
            outside = base / "outside.png"
            outside.write_bytes(b"\x89PNG\r\n\x1a\n")

            inside_dir = work_dir / "tx-img"
            inside_dir.mkdir()
            img_path = inside_dir / "verified_pic.png"
            img_bytes = b"\x89PNG\r\n\x1a\nTEST"
            img_path.write_bytes(img_bytes)

            zip_path = inside_dir / "verified_pack.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("a.txt", "abc")

            bin_path = inside_dir / "verified_raw.bin"
            bin_path.write_bytes(b"raw")

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=work_dir,
            )

            for tid, fname, p in (
                ("tx-img", "pic.png", img_path),
                ("tx-zip", "pack.zip", zip_path),
                ("tx-bin", "raw.bin", bin_path),
                ("tx-esc", "escape.png", outside),
            ):
                service.history.upsert({
                    "transfer_id": tid,
                    "filename": fname,
                    "size_bytes": p.stat().st_size,
                    "chunk_size_bytes": 1024,
                    "chunk_count": 1,
                    "policy": "tams",
                    "mode": "mock",
                    "state": "verified",
                    "bytes_uploaded": p.stat().st_size,
                    "bytes_downloaded": p.stat().st_size,
                    "bytes_verified": p.stat().st_size,
                    "whole_file_sha256": "a" * 64,
                    "output_path": str(p),
                    "manifest_path": None,
                    "error": None,
                    "category": "",
                    "created_at": "2026-12-24T00:00:00Z",
                    "updated_at": "2026-12-24T00:00:00Z",
                })

            self.assertIsNone(is_safe_preview_path(outside, work_dir))
            self.assertEqual(is_safe_preview_path(img_path, work_dir), img_path.resolve())

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"

                # 1. Valid image preview with nosniff
                with urllib.request.urlopen(f"{url}/api/library/preview?transfer_id=tx-img") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(resp.headers.get("Content-Type"), "image/png")
                    self.assertEqual(resp.read(), img_bytes)

                # 2. Archive metadata endpoint returns entries without extracting
                arch = json.loads(urllib.request.urlopen(f"{url}/api/library/archive?transfer_id=tx-zip").read().decode())
                self.assertTrue(arch["ok"])
                self.assertEqual(arch["archive"]["total_entries"], 1)

                # 3. Unsupported format returns 415
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{url}/api/library/preview?transfer_id=tx-bin")
                self.assertEqual(ctx.exception.code, 415)

                # 4. Path outside work_dir rejected (404)
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(f"{url}/api/library/preview?transfer_id=tx-esc")
                self.assertEqual(ctx2.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
