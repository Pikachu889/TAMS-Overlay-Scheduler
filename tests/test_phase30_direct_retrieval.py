"""Phase 30 tests: direct row retrieval, transfer-ID isolation, and verified handoff."""

from __future__ import annotations

import hashlib
import json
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

from tams.ui_service import TransferService, make_handler


class TestPhase30DirectRetrieval(unittest.TestCase):
    def test_row_retrieval_markup_and_transfer_id_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"
                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                for marker in (
                    "window._rowRetrieveState",
                    "setRowRetrieveState",
                    "const entryId = _escHtml(t.transfer_id)",
                    'data-retrieve-status="${entryId}"',
                    'data-transfer-id="${entryId}"',
                    "Remote copy unavailable",
                    "Save folder (leave blank for default",
                ):
                    self.assertIn(marker, html)

                # Upload 2 distinct files and retrieve only one directly via API
                p1 = base / "alpha.bin"
                p2 = base / "beta.bin"
                b1 = b"A" * 65_536
                b2 = b"B" * 65_536
                p1.write_bytes(b1)
                p2.write_bytes(b2)

                t1 = service.start_transfer(source_path=str(p1), destinations=["mock:tams-mock-1"], chunk_size_bytes=65_536)["transfer_id"]
                for _ in range(50):
                    if service.history.get_by_id(t1)["state"] == "uploaded":
                        break
                    time.sleep(0.05)

                t2 = service.start_transfer(source_path=str(p2), destinations=["mock:tams-mock-1"], chunk_size_bytes=65_536)["transfer_id"]
                for _ in range(50):
                    if service.history.get_by_id(t2)["state"] == "uploaded":
                        break
                    time.sleep(0.05)

                out_dir = base / "picked_dir"
                req = urllib.request.Request(
                    f"{url}/api/retrieve",
                    data=json.dumps({"transfer_id": t1, "output_dir": str(out_dir)}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ret = json.loads(urllib.request.urlopen(req).read().decode())
                self.assertTrue(ret["ok"])
                self.assertEqual(hashlib.sha256(Path(ret["output_path"]).read_bytes()).hexdigest(), hashlib.sha256(b1).hexdigest())

                # Transfer 2 must remain strictly untouched in 'uploaded' state
                self.assertEqual(service.history.get_by_id(t2)["state"], "uploaded")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
