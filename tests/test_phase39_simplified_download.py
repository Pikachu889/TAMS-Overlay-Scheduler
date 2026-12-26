"""Phase 39 tests: unified one-click Download, local reuse, corrupt refetch, overwrite, and duplicate guard."""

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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


def _post_json(url: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestPhase39SimplifiedDownload(unittest.TestCase):
    def test_single_action_download_reuse_corruption_overwrite_and_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "vacation_photo.bin"
            payload = bytes((i * 31) % 256 for i in range(196_608))
            src.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()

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

                # 1. Upload stops at 'uploaded' with 0 downloads
                code, started = _post_json(
                    f"{url}/api/start",
                    {
                        "source_path": str(src),
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                        "policy": "tams",
                        "chunk_size_bytes": 65_536,
                    },
                )
                self.assertEqual(code, 200)
                tid = started["transfer_id"]
                for _ in range(80):
                    st = json.loads(urllib.request.urlopen(f"{url}/api/status").read().decode("utf-8"))
                    if st.get("state") in ("uploaded", "verified", "failed"):
                        break
                    time.sleep(0.05)
                self.assertEqual(st["state"], "uploaded")
                self.assertEqual(st["bytes_downloaded"], 0)

                # 2. First single-action Download retrieves, verifies, returns download_url
                code1, dl1 = _post_json(f"{url}/api/library/download", {"transfer_id": tid})
                self.assertEqual(code1, 200)
                self.assertTrue(dl1["ok"])
                self.assertTrue(dl1["verified"])
                self.assertFalse(dl1["reused_local"])
                self.assertFalse(dl1["saved_to_custom_dir"])
                self.assertEqual(dl1["filename"], "vacation_photo.bin")
                self.assertEqual(dl1["bytes_verified"], len(payload))
                self.assertGreater(dl1["bytes_downloaded"], 0)

                # Browser download URL preserves original filename & exact bytes
                with urllib.request.urlopen(f"{url}{dl1['download_url']}") as resp:
                    self.assertIn("vacation_photo.bin", resp.headers.get("Content-Disposition", ""))
                    got_bytes = resp.read()
                self.assertEqual(hashlib.sha256(got_bytes).hexdigest(), expected_sha)

                # 3. Second Download reuses valid local verified copy (0 remote bytes fetched)
                code2, dl2 = _post_json(f"{url}/api/library/download", {"transfer_id": tid})
                self.assertEqual(code2, 200)
                self.assertTrue(dl2["reused_local"])
                self.assertEqual(dl2["bytes_downloaded"], 0)
                self.assertEqual(dl2["bytes_verified"], len(payload))

                # 4. Corrupt local copy -> rejected and re-retrieved cleanly
                local_out = Path(dl2["output_path"])
                local_out.write_bytes(b"CORRUPT" * 100)
                code3, dl3 = _post_json(f"{url}/api/library/download", {"transfer_id": tid})
                self.assertEqual(code3, 200)
                self.assertTrue(dl3["verified"])
                self.assertFalse(dl3["reused_local"])
                self.assertEqual(hashlib.sha256(Path(dl3["output_path"]).read_bytes()).hexdigest(), expected_sha)

                # 5. Custom folder save + overwrite confirmation protection
                custom_dir = base / "my_downloads"
                custom_dir.mkdir()
                existing_file = custom_dir / "vacation_photo.bin"
                existing_file.write_bytes(b"keep-me-safe")

                code_ov, ov = _post_json(
                    f"{url}/api/library/download",
                    {"transfer_id": tid, "output_dir": str(custom_dir), "overwrite": False},
                )
                self.assertEqual(code_ov, 409)
                self.assertTrue(ov["needs_overwrite"])
                self.assertEqual(existing_file.read_bytes(), b"keep-me-safe")

                validate_copy = service._is_valid_verified_copy
                with mock.patch.object(
                    service, "_is_valid_verified_copy",
                    side_effect=lambda record, path: not path.name.startswith(".copy_") and validate_copy(record, path),
                ):
                    code_invalid, invalid = _post_json(
                        f"{url}/api/library/download",
                        {"transfer_id": tid, "output_dir": str(custom_dir), "overwrite": True},
                    )
                self.assertEqual(code_invalid, 500)
                self.assertFalse(invalid["ok"])
                self.assertEqual(existing_file.read_bytes(), b"keep-me-safe")
                self.assertFalse(list(custom_dir.glob(".copy_*")))

                code_ok, saved = _post_json(
                    f"{url}/api/library/download",
                    {"transfer_id": tid, "output_dir": str(custom_dir), "overwrite": True},
                )
                self.assertEqual(code_ok, 200)
                self.assertTrue(saved["saved_to_custom_dir"])
                self.assertTrue(saved["reused_local"])
                self.assertEqual(Path(saved["output_path"]), existing_file)
                self.assertEqual(hashlib.sha256(existing_file.read_bytes()).hexdigest(), expected_sha)

                # 6. Duplicate in-flight guard blocks concurrent download
                service._in_flight_retrievals.add(tid)
                try:
                    code_dup, dup = _post_json(f"{url}/api/library/download", {"transfer_id": tid})
                    self.assertEqual(code_dup, 409)
                    self.assertTrue(dup["in_progress"])
                finally:
                    service._in_flight_retrievals.discard(tid)

                # 7. UI markup check: single primary Download button, no separate Retrieve button in row
                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                self.assertEqual(redact_secrets(html), html)
                lib_slice = html[html.index("async function loadLibrary(") : html.index("async function revealItem(")]
                self.assertIn("downloadItem(", lib_slice)
                self.assertNotIn(">Retrieve</button>", lib_slice)
                self.assertIn("Save to folder…", html)
                self.assertIn("Reveal in Explorer", html)
            finally:
                server.shutdown()
                server.server_close()

    def test_missing_remote_chunks_never_mark_verified_and_preserve_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            src = base / "lost.bin"
            src.write_bytes(b"X" * 65_536)
            tid = service.start_transfer(
                source_path=str(src),
                destinations=["mock:tams-mock-1"],
                chunk_size_bytes=65_536,
            )["transfer_id"]
            for _ in range(50):
                if service.get_status().get("state") == "uploaded":
                    break
                time.sleep(0.05)

            mf_path = Path(service.history.get_by_id(tid)["manifest_path"])
            mf_before = mf_path.read_bytes()
            # Wipe mock blobs to simulate missing remote object
            service._shared_mock_adapter._blobs.clear()

            res = service.download_transfer(tid)
            self.assertFalse(res["ok"])
            self.assertEqual(res["state"], "failed")
            self.assertIn("Chunk 0", res["error"])
            self.assertIn("mock:tams-mock-1", res["error"])
            self.assertIn("missing_object", res["error"])
            self.assertEqual(service.history.get_by_id(tid)["state"], "failed")
            self.assertTrue(mf_path.is_file())
            self.assertEqual(mf_path.read_bytes()[:20], mf_before[:20])


if __name__ == "__main__":
    unittest.main()
