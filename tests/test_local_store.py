"""Unit tests for Phase 2 streaming local chunking, integrity, and resume."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.local_store import (
    IntegrityError,
    TransferCancelledError,
    chunk_filename,
    compute_file_sha256,
    load_manifest,
    reassemble_file_streaming,
    save_manifest_atomic,
    split_file_streaming,
    verify_reassembled_file,
)
from tams.manifest import ChunkState, TransferState


class TestLocalStore(unittest.TestCase):
    def _roundtrip(self, payload: bytes, chunk_size: int) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "input.bin"
            chunks_dir = base / "chunks"
            manifest_path = base / "manifest.json"
            out = base / "output.bin"
            src.write_bytes(payload)

            m_split = split_file_streaming(
                src, chunks_dir, manifest_path, chunk_size, buffer_size=64 * 1024
            )
            self.assertEqual(m_split.state, TransferState.UPLOADED)
            self.assertEqual(m_split.size_bytes, len(payload))
            self.assertEqual(m_split.whole_file_sha256, hashlib.sha256(payload).hexdigest())

            m_done = reassemble_file_streaming(
                manifest_path, chunks_dir, out, buffer_size=64 * 1024
            )
            self.assertEqual(m_done.state, TransferState.VERIFIED)
            self.assertTrue(verify_reassembled_file(m_done, out))
            self.assertEqual(out.read_bytes(), payload)
            for rec in m_done.chunks:
                self.assertEqual(rec.state, ChunkState.VERIFIED)

    def test_empty_file(self) -> None:
        self._roundtrip(b"", chunk_size=1024)

    def test_one_byte_file(self) -> None:
        self._roundtrip(b"\x5a", chunk_size=1024)

    def test_exact_boundary(self) -> None:
        self._roundtrip(b"A" * 4096 + b"B" * 4096, chunk_size=4096)

    def test_non_divisible_file(self) -> None:
        data = bytes((i * 37) % 256 for i in range(4096 * 2 + 137))
        self._roundtrip(data, chunk_size=4096)

    def test_out_of_order_manifest_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "ordered.bin"
            chunks_dir = base / "chunks"
            manifest_path = base / "manifest.json"
            out = base / "out.bin"
            payload = bytes((i * 13) % 256 for i in range(10_000))
            src.write_bytes(payload)

            manifest = split_file_streaming(src, chunks_dir, manifest_path, 2048)
            manifest.chunks.reverse()
            save_manifest_atomic(manifest, manifest_path)

            done = reassemble_file_streaming(manifest_path, chunks_dir, out)
            self.assertEqual(done.state, TransferState.VERIFIED)
            self.assertEqual(out.read_bytes(), payload)

    def test_missing_chunk_fails_without_verifying(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src.bin"
            chunks_dir = base / "chunks"
            manifest_path = base / "manifest.json"
            out = base / "out.bin"
            src.write_bytes(b"x" * 5000)

            split_file_streaming(src, chunks_dir, manifest_path, 2048)
            (chunks_dir / chunk_filename(1)).unlink()

            with self.assertRaises(IntegrityError):
                reassemble_file_streaming(manifest_path, chunks_dir, out)
            self.assertFalse(out.exists())
            self.assertNotEqual(load_manifest(manifest_path).state, TransferState.VERIFIED)

    def test_corrupt_chunk_fails_without_verifying(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src.bin"
            chunks_dir = base / "chunks"
            manifest_path = base / "manifest.json"
            out = base / "out.bin"
            src.write_bytes(b"y" * 5000)

            split_file_streaming(src, chunks_dir, manifest_path, 2048)
            bad_chunk = chunks_dir / chunk_filename(0)
            raw = bytearray(bad_chunk.read_bytes())
            raw[10] ^= 0xFF
            bad_chunk.write_bytes(bytes(raw))

            with self.assertRaises(IntegrityError):
                reassemble_file_streaming(manifest_path, chunks_dir, out)
            self.assertFalse(out.exists())
            self.assertEqual(load_manifest(manifest_path).state, TransferState.FAILED)

    def test_whole_file_sha_mismatch_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src.bin"
            chunks_dir = base / "chunks"
            manifest_path = base / "manifest.json"
            out = base / "out.bin"
            src.write_bytes(b"z" * 4096)

            manifest = split_file_streaming(src, chunks_dir, manifest_path, 2048)
            manifest.whole_file_sha256 = "0" * 64
            save_manifest_atomic(manifest, manifest_path)

            with self.assertRaises(IntegrityError):
                reassemble_file_streaming(manifest_path, chunks_dir, out)
            self.assertFalse(out.exists())
            self.assertEqual(load_manifest(manifest_path).state, TransferState.FAILED)

    def test_duplicate_chunk_id_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src.bin"
            chunks_dir = base / "chunks"
            manifest_path = base / "manifest.json"
            src.write_bytes(b"d" * 4096)

            split_file_streaming(src, chunks_dir, manifest_path, 2048)
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            raw["chunks"][1]["chunk_id"] = 0
            manifest_path.write_text(json.dumps(raw), encoding="utf-8")

            with self.assertRaises(ValueError):
                load_manifest(manifest_path)

    def test_overwrite_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src.bin"
            chunks_dir = base / "chunks"
            manifest_path = base / "manifest.json"
            out = base / "existing.bin"
            src.write_bytes(b"new-data")
            out.write_bytes(b"old-data")

            split_file_streaming(src, chunks_dir, manifest_path, 1024)
            with self.assertRaises(FileExistsError):
                reassemble_file_streaming(manifest_path, chunks_dir, out, overwrite=False)
            self.assertEqual(out.read_bytes(), b"old-data")

            done = reassemble_file_streaming(manifest_path, chunks_dir, out, overwrite=True)
            self.assertEqual(done.state, TransferState.VERIFIED)
            self.assertEqual(out.read_bytes(), b"new-data")

    def test_mid_file_resume_skips_completed_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "resume.bin"
            chunks_dir = base / "chunks"
            manifest_path = base / "manifest.json"
            out = base / "out.bin"
            payload = bytes((i * 29) % 256 for i in range(10_000))
            src.write_bytes(payload)

            partial = split_file_streaming(
                src, chunks_dir, manifest_path, 2048, max_chunks=2
            )
            self.assertEqual(partial.state, TransferState.INTERRUPTED)
            self.assertEqual(partial.pending_chunk_ids(), [2, 3, 4])

            reprocessed: list[int] = []
            finished = split_file_streaming(
                src,
                chunks_dir,
                manifest_path,
                2048,
                resume=True,
                on_chunk_done=lambda r: reprocessed.append(r.chunk_id),
            )
            self.assertEqual(reprocessed, [2, 3, 4])
            self.assertEqual(finished.state, TransferState.UPLOADED)
            for rec in finished.chunks:
                self.assertEqual(rec.attempts, 1)

            done = reassemble_file_streaming(manifest_path, chunks_dir, out)
            self.assertEqual(done.state, TransferState.VERIFIED)
            self.assertEqual(out.read_bytes(), payload)

    def test_cancel_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "cancel.bin"
            chunks_dir = base / "chunks"
            manifest_path = base / "manifest.json"
            out = base / "out.bin"
            payload = bytes((i * 19) % 256 for i in range(10_000))
            src.write_bytes(payload)

            cancel = threading.Event()

            def stop_after_two(rec) -> None:
                if rec.chunk_id == 1:
                    cancel.set()

            with self.assertRaises(TransferCancelledError):
                split_file_streaming(
                    src,
                    chunks_dir,
                    manifest_path,
                    2048,
                    cancel_event=cancel,
                    on_chunk_done=stop_after_two,
                )

            paused = load_manifest(manifest_path)
            self.assertEqual(paused.state, TransferState.PAUSED)
            self.assertEqual(paused.pending_chunk_ids(), [2, 3, 4])
            self.assertEqual(list(chunks_dir.glob("*.tmp")), [])

            resumed = split_file_streaming(src, chunks_dir, manifest_path, 2048, resume=True)
            self.assertEqual(resumed.state, TransferState.UPLOADED)
            done = reassemble_file_streaming(manifest_path, chunks_dir, out)
            self.assertEqual(done.state, TransferState.VERIFIED)
            size, sha = compute_file_sha256(out)
            self.assertEqual(size, len(payload))
            self.assertEqual(sha, hashlib.sha256(payload).hexdigest())


if __name__ == "__main__":
    unittest.main()
