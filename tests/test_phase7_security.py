"""Phase 7 robustness and security regression tests."""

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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.local_store import (
    IntegrityError,
    TransferCancelledError,
    load_manifest,
    reassemble_file_streaming,
    split_file_streaming,
    verify_reassembled_file,
)
from tams.manifest import TransferState
from tams.security import (
    MAX_GLOBAL_WORKERS,
    clamp_workers,
    redact_secrets,
    resolve_safe_child,
    sanitize_filename,
)
from tams.ui_service import TransferService, make_handler


class TestPhase7Security(unittest.TestCase):
    def test_path_traversal_and_bad_filenames_rejected(self) -> None:
        bad_names = [
            "../secret.txt",
            "..\\secret.txt",
            "sub/file.bin",
            "sub\\file.bin",
            "file\x00name.bin",
            "CON",
            "nul.txt",
            "   ...   ",
            "",
        ]
        for bad in bad_names:
            with self.subTest(name=bad):
                with self.assertRaises(ValueError):
                    sanitize_filename(bad)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "stage"
            base.mkdir()
            safe = resolve_safe_child(base, "photo (1).jpg")
            self.assertEqual(safe.parent, base.resolve())
            with self.assertRaises(ValueError):
                resolve_safe_child(base, "../escape.bin")

    def test_redact_secrets_strips_all_patterns(self) -> None:
        sample = (
            "wh=https://discord.com/api/webhooks/123456789/abc_DEF-123 "
            "tg=https://api.telegram.org/bot12345678:AABBCCDDEEFFGGHHIIJJKKLL "
            "hdr=Bearer supersecretbearervalue "
            "bot=Bot mydiscordbottokenvalue "
            "s3=Credential=AKIAIOSFODNN7EXAMPLE/20261223/auto/s3/aws4_request, "
            "Signature=abcdef0123456789 "
            "custom=MY_TOP_SECRET_1234"
        )
        cleaned = redact_secrets(sample, extra_secrets=["MY_TOP_SECRET_1234"])
        for leaked in (
            "abc_DEF-123",
            "AABBCCDDEEFFGGHHIIJJKKLL",
            "supersecretbearervalue",
            "mydiscordbottokenvalue",
            "AKIAIOSFODNN7EXAMPLE",
            "abcdef0123456789",
            "MY_TOP_SECRET_1234",
        ):
            self.assertNotIn(leaked, cleaned)

    def test_clamp_workers_enforces_hard_cap(self) -> None:
        self.assertEqual(clamp_workers(4), 4)
        self.assertEqual(clamp_workers(999), MAX_GLOBAL_WORKERS)
        with self.assertRaises(ValueError):
            clamp_workers(0)

    def test_malformed_manifest_fails_loudly_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mf = Path(tmp) / "manifest.json"
            corrupt_content = '{"schema_version": "1.0", "transfer_id": "broken'
            mf.write_text(corrupt_content, encoding="utf-8")

            with self.assertRaises(IntegrityError):
                load_manifest(mf)

            # Must remain untouched on disk
            self.assertEqual(mf.read_text(encoding="utf-8"), corrupt_content)

    def test_cancel_reassembly_leaves_no_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "src.bin"
            cdir = base / "chunks"
            mf = base / "manifest.json"
            out = base / "out.bin"
            src.write_bytes(b"X" * 20_000)

            split_file_streaming(src, cdir, mf, 4096)
            cancel = threading.Event()
            cancel.set()

            with self.assertRaises(TransferCancelledError):
                reassemble_file_streaming(mf, cdir, out, cancel_event=cancel)

            self.assertFalse(out.exists())
            self.assertEqual(list(base.glob("*.assembling")), [])
            self.assertEqual(load_manifest(mf).state, TransferState.PAUSED)

    def test_ui_upload_file_rejects_traversal_and_non_regression_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "no_config.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/upload_file",
                    data=json.dumps({"filename": "../../evil.bin", "size_bytes": 1024}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req)
                self.assertEqual(ctx.exception.code, 400)

                # Non-regression local round-trip check
                src = base / "ok.bin"
                cdir = base / "c"
                mf = base / "m.json"
                out = base / "restored.bin"
                payload = bytes((i * 13) % 256 for i in range(16_384))
                src.write_bytes(payload)
                split_file_streaming(src, cdir, mf, 4096)
                done = reassemble_file_streaming(mf, cdir, out)
                self.assertEqual(done.state, TransferState.VERIFIED)
                self.assertTrue(verify_reassembled_file(done, out))
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
