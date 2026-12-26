"""Phase 10 UI upgrade tests: staging, traversal rejection, ETA=None, a11y/themes."""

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

from tams.ui_service import TransferJob, TransferService, make_handler


class TestPhase10UI(unittest.TestCase):
    def test_eta_is_none_when_insufficient_data(self) -> None:
        job = TransferJob(
            transfer_id="tx-eta",
            filename="a.bin",
            source_path=Path("a.bin"),
            output_path=Path("out.bin"),
            manifest_path=Path("m.json"),
            chunks_dir=Path("c"),
            dl_dir=Path("d"),
            chunk_size_bytes=1024,
            destinations=["mock:tams-mock-1"],
            policy="tams",
            replication_factor=1,
            state="uploading",
            size_bytes=10240,
            bytes_uploaded=0,
            elapsed_seconds=0.1,
        )
        self.assertIsNone(job.compute_eta_seconds())
        self.assertIsNone(job.to_status()["eta_seconds"])

        # Once active with sufficient measured data, ETA is positive float
        job.bytes_uploaded = 5120
        job.elapsed_seconds = 2.0
        self.assertEqual(job.compute_eta_seconds(), 2.0)

    def test_stage_file_and_html_features(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "history.db",
                work_dir=base / "runs",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base_url = f"http://127.0.0.1:{port}"
                html = urllib.request.urlopen(f"{base_url}/").read().decode("utf-8")
                for marker in (
                    'id="dropzone"',
                    'id="filePicker"',
                    'id="themeToggle"',
                    'data-theme="light"',
                    'aria-live="polite"',
                    'aria-live="assertive"',
                    'id="throughputSvg"',
                    "Unavailable",
                    "@media (max-width: 900px)",
                    'id="outputBox"',
                ):
                    self.assertIn(marker, html)

                # Valid raw binary staging
                payload = b"phase10-drag-drop-bytes" * 10
                req = urllib.request.Request(
                    f"{base_url}/api/stage_file?filename=notes.txt",
                    data=payload,
                    headers={"Content-Type": "application/octet-stream"},
                    method="POST",
                )
                resp = json.loads(urllib.request.urlopen(req).read().decode("utf-8"))
                self.assertTrue(resp["ok"])
                self.assertEqual(resp["size_bytes"], len(payload))
                self.assertEqual(Path(resp["source_path"]).read_bytes(), payload)

                # Traversal attempt rejected with HTTP 400
                bad_req = urllib.request.Request(
                    f"{base_url}/api/stage_file?filename=..%2F..%2Fevil.txt",
                    data=b"bad",
                    headers={"Content-Type": "application/octet-stream"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req)
                self.assertEqual(ctx.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
