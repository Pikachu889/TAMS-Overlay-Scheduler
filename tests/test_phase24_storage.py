"""Phase 24 tests: storage accounting, preview accuracy, active/manifest protection."""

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

from tams.storage_manager import execute_cleanup, preview_cleanup, scan_storage
from tams.ui_service import TransferService, make_handler


class TestPhase24Storage(unittest.TestCase):
    def _seed_workspace(self, work_dir: Path) -> None:
        # Completed transfer
        tx_done = work_dir / "tx-done"
        (tx_done / "chunks").mkdir(parents=True)
        (tx_done / "downloaded").mkdir(parents=True)
        (tx_done / "manifest.json").write_text('{"schema_version":"1.0"}', encoding="utf-8")
        (tx_done / "chunks" / "chunk_00000000.bin").write_bytes(b"A" * 1000)
        (tx_done / "downloaded" / "chunk_00000000.bin").write_bytes(b"A" * 1000)
        (tx_done / "verified_song.wav").write_bytes(b"W" * 500)

        # Active transfer (must be protected!)
        tx_act = work_dir / "tx-active"
        (tx_act / "chunks").mkdir(parents=True)
        (tx_act / "manifest.json").write_text('{"schema_version":"1.0"}', encoding="utf-8")
        (tx_act / "chunks" / "chunk_00000000.bin").write_bytes(b"B" * 800)

        # Staged browser file
        staged = work_dir / "staged"
        staged.mkdir(parents=True)
        (staged / "abc_drop.bin").write_bytes(b"S" * 300)

    def test_accounting_preview_active_and_manifest_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp) / "runs"
            self._seed_workspace(work_dir)

            summary = scan_storage(work_dir, active_transfer_ids={"tx-active"})
            self.assertEqual(summary["total_bytes"], 3600)
            self.assertEqual(summary["reclaimable_bytes"], 2800)

            prev = preview_cleanup(
                work_dir,
                categories=["chunks", "downloaded", "staged"],
                active_transfer_ids={"tx-active"},
            )
            self.assertEqual(prev["file_count"], 3)
            self.assertEqual(prev["bytes_to_free"], 2300)

            # Without explicit confirmation, raises ValueError
            with self.assertRaises(ValueError):
                execute_cleanup(work_dir, categories=["chunks"], confirmed=False)

            res = execute_cleanup(
                work_dir,
                categories=["chunks", "downloaded", "staged"],
                active_transfer_ids={"tx-active"},
                confirmed=True,
            )
            self.assertEqual(res["deleted_count"], prev["file_count"])
            self.assertEqual(res["bytes_freed"], prev["bytes_to_free"])

            # Manifests and active transfer chunks MUST survive!
            self.assertTrue((work_dir / "tx-done" / "manifest.json").is_file())
            self.assertTrue((work_dir / "tx-active" / "manifest.json").is_file())
            self.assertTrue((work_dir / "tx-active" / "chunks" / "chunk_00000000.bin").is_file())
            # Reconstructed file was not selected so it survives
            self.assertTrue((work_dir / "tx-done" / "verified_song.wav").is_file())

    def test_storage_http_endpoints_require_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_dir = base / "runs"
            self._seed_workspace(work_dir)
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
                from tests._admin_test_helper import admin_get, configured_admin_env, login_admin_cookie

                url = f"http://127.0.0.1:{port}"
                with configured_admin_env():
                    cookie = login_admin_cookie(url)
                    st = json.loads(admin_get(f"{url}/api/storage", cookie).decode())
                    self.assertEqual(st["total_bytes"], 3600)

                    req_no = urllib.request.Request(
                        f"{url}/api/storage/cleanup",
                        data=json.dumps({"categories": ["chunks"], "confirm": False}).encode(),
                        headers={"Content-Type": "application/json", "Cookie": cookie},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req_no)
                    self.assertEqual(ctx.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
