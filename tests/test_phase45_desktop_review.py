"""Phase 45 end-to-end desktop experience walkthrough (all 11 journeys + partial-save fix)."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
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


def _stage_bytes(base_url: str, filename: str, payload: bytes) -> dict:
    q = urllib.parse.urlencode({"filename": filename})
    req = urllib.request.Request(
        f"{base_url}/api/stage_file?{q}",
        data=payload,
        headers={"Content-Type": "application/octet-stream"},
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _start_server(service: TransferService) -> tuple[ThreadingHTTPServer, threading.Thread, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}"


class TestPhase45DesktopReview(unittest.TestCase):
    def test_full_11_step_desktop_experience_walkthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db_path = base / "catalog.db"
            work_dir = base / "runs"
            settings_path = base / "settings.json"
            cfg_path = base / "missing.json"
            pref_dir = base / "saved_downloads"

            svc1 = TransferService(
                config_path=cfg_path,
                db_path=db_path,
                work_dir=work_dir,
                settings_path=settings_path,
                persist_mock=True,
            )
            srv1, _, url1 = _start_server(svc1)
            try:
                # 1. First launch: onboarding incomplete, 3 ready offline simulators
                init_set = json.loads(urllib.request.urlopen(f"{url1}/api/settings").read().decode())
                self.assertFalse(init_set["settings"]["onboarding_completed"])
                dests = json.loads(urllib.request.urlopen(f"{url1}/api/destinations").read().decode())["destinations"]
                mock_dests = [d for d in dests if d["provider"] == "mock" and d["configured"]]
                self.assertEqual(len(mock_dests), 3)
                self.assertIn("Offline local simulator", mock_dests[0]["summary"])

                # 2. Select multiple files (3 distinct files incl. 110+ char filename)
                long_name = ("final_review_long_document_name_" * 4) + "notes.txt"
                self.assertGreaterEqual(len(long_name), 110)
                b1 = b"1" * 98_304   # 2 chunks @ 64 KiB
                b2 = b"2" * 65_536   # 1 chunk
                b3 = b"3" * 131_072  # 2 chunks

                st1 = _stage_bytes(url1, "alpha_report.bin", b1)
                st2 = _stage_bytes(url1, "lost_backup.bin", b2)
                st3 = _stage_bytes(url1, long_name, b3)
                self.assertTrue(st1["ok"] and st2["ok"] and st3["ok"])

                # 3. Upload batch of 3 files -> stops at 'uploaded' with 0 downloaded bytes
                code_enq, enq = _post_json(
                    f"{url1}/api/batch/enqueue",
                    {
                        "source_paths": [st1["source_path"], st2["source_path"], st3["source_path"]],
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                        "chunk_size_bytes": 65_536,
                        "policy": "tams",
                    },
                )
                self.assertEqual(code_enq, 200)
                self.assertEqual(enq["enqueued"], 3)

                batch: dict = {}
                for _ in range(120):
                    batch = json.loads(urllib.request.urlopen(f"{url1}/api/batch").read().decode())
                    jobs = batch["jobs"]
                    s = batch["summary"]
                    self.assertEqual(s["completed_chunks"], sum(int(j["completed_chunks"]) for j in jobs))
                    self.assertEqual(s["bytes_uploaded"], sum(int(j["bytes_uploaded"]) for j in jobs))
                    if all(j["state"] == "uploaded" for j in jobs):
                        break
                    time.sleep(0.03)
                self.assertTrue(all(j["state"] == "uploaded" for j in batch["jobs"]))
                self.assertEqual(batch["summary"]["bytes_uploaded"], len(b1) + len(b2) + len(b3))
                self.assertEqual(batch["summary"]["bytes_verified"], 0)

                # 4. Navigation / scaling / status indicators present and secret-free
                html = urllib.request.urlopen(f"{url1}/").read().decode("utf-8")
                css = urllib.request.urlopen(f"{url1}/ui_theme.css").read().decode("utf-8")
                self.assertEqual(redact_secrets(html), html)
                self.assertEqual(redact_secrets(css), css)
                for marker in ('id="sidebarLiveStatus"', 'id="appBreadcrumb"', 'id="toastStack"', 'id="welcomeCard"'):
                    self.assertIn(marker, html)
                self.assertIn("font-size: 100%;", css)

                # 5. Search library, favorite 1 file, switch to Grid view
                q_search = urllib.parse.urlencode({"search": "alpha_report"})
                lib_hit = json.loads(urllib.request.urlopen(f"{url1}/api/library?{q_search}").read().decode())
                self.assertEqual(len(lib_hit["transfers"]), 1)
                tid1 = lib_hit["transfers"][0]["transfer_id"]

                all_lib = json.loads(urllib.request.urlopen(f"{url1}/api/library").read().decode())["transfers"]
                tid2 = next(x["transfer_id"] for x in all_lib if "lost_backup.bin" in x["filename"])
                tid3 = next(x["transfer_id"] for x in all_lib if long_name in x["filename"])

                self.assertEqual(_post_json(f"{url1}/api/library/favorite", {"transfer_id": tid1, "favorite": True})[0], 200)
                self.assertEqual(_post_json(f"{url1}/api/library/view", {"library_view": "grid"})[0], 200)
                favs = json.loads(urllib.request.urlopen(f"{url1}/api/library?favorites=1").read().decode())["transfers"]
                self.assertEqual([x["transfer_id"] for x in favs], [tid1])

                # 6. Download with ONE action + verify local copy reuse on 2nd click
                code_dl1, dl1 = _post_json(f"{url1}/api/library/download", {"transfer_id": tid1})
                self.assertEqual(code_dl1, 200)
                self.assertTrue(dl1["verified"])
                self.assertFalse(dl1["reused_local"])
                self.assertEqual(
                    hashlib.sha256(Path(dl1["output_path"]).read_bytes()).hexdigest(),
                    hashlib.sha256(b1).hexdigest(),
                )
                code_dl1b, dl1b = _post_json(f"{url1}/api/library/download", {"transfer_id": tid1})
                self.assertEqual(code_dl1b, 200)
                self.assertTrue(dl1b["reused_local"])
                self.assertEqual(dl1b["bytes_downloaded"], 0)

                # 7. Handle a failed retrieval (missing remote blob) without corrupting manifest
                mf2_path = Path(svc1.history.get_by_id(tid2)["manifest_path"])
                mf2_data = json.loads(mf2_path.read_text(encoding="utf-8"))
                ref2 = mf2_data["chunks"][0]["remote_refs"][0]
                remote_id = ref2["remote_id"]
                svc1._shared_mock_adapter._blobs.pop(remote_id, None)
                mock_store = work_dir / "_mock_remote"
                for p in mock_store.glob("*.bin"):
                    if remote_id in p.name or p.stem in remote_id:
                        p.unlink(missing_ok=True)
                # Ensure no copy remains under the exact remote_id key for tid2
                svc1._shared_mock_adapter._blobs.pop(remote_id, None)
                blob_file = svc1._shared_mock_adapter._blob_path(remote_id)
                if blob_file is not None:
                    blob_file.unlink(missing_ok=True)

                code_fail, fail_res = _post_json(f"{url1}/api/library/download", {"transfer_id": tid2})
                self.assertEqual(code_fail, 400)
                self.assertFalse(fail_res["ok"])
                self.assertEqual(fail_res["state"], "failed")
                self.assertIn("Chunk 0", fail_res["error"])
                self.assertIn("missing_object", fail_res["error"])
                self.assertEqual(svc1.history.get_by_id(tid2)["state"], "failed")
                self.assertTrue(mf2_path.is_file())

                # 8. Reveal saved file (managed path, shell=False)
                with mock.patch("tams.ui_service.subprocess.Popen") as popen_mock:
                    code_rev, rev = _post_json(f"{url1}/api/library/reveal", {"transfer_id": tid1})
                    self.assertEqual(code_rev, 200)
                    self.assertTrue(rev["ok"])
                    popen_mock.assert_called_once()
                    self.assertFalse(popen_mock.call_args.kwargs.get("shell", False))

                # 9. Change theme & locale without clobbering output_dir / library_view / onboarding
                self.assertEqual(
                    _post_json(
                        f"{url1}/api/settings",
                        {
                            "output_dir": str(pref_dir),
                            "library_view": "grid",
                            "onboarding_completed": True,
                        },
                    )[0],
                    200,
                )
                code_th, th_res = _post_json(f"{url1}/api/settings/theme", {"theme": "light"})
                self.assertEqual(code_th, 200)
                self.assertEqual(th_res["settings"]["theme"], "light")
                self.assertEqual(th_res["settings"]["library_view"], "grid")
                self.assertTrue(th_res["settings"]["onboarding_completed"])
                self.assertEqual(th_res["settings"]["output_dir"], str(pref_dir))

                code_loc, loc_res = _post_json(f"{url1}/api/settings/locale", {"locale": "ur-Latn"})
                self.assertEqual(code_loc, 200)
                self.assertEqual(loc_res["settings"]["locale"], "ur-Latn")
                self.assertEqual(loc_res["settings"]["theme"], "light")
                self.assertEqual(loc_res["settings"]["library_view"], "grid")

                # 10. View Admin summary & reports (separate bytes, live vs simulated/mock)
                from tests._admin_test_helper import admin_get, configured_admin_env, login_admin_cookie

                with configured_admin_env():
                    cookie = login_admin_cookie(url1)
                    raw_admin = admin_get(f"{url1}/api/admin/summary", cookie).decode()
                    raw_dash = admin_get(f"{url1}/api/dashboard", cookie).decode()
                    raw_csv = admin_get(f"{url1}/api/dashboard/export?format=csv", cookie).decode()
                    raw_md = admin_get(f"{url1}/api/demo/report", cookie).decode()
                for txt in (raw_admin, raw_dash, raw_csv, raw_md):
                    self.assertEqual(redact_secrets(txt), txt)
                adm = json.loads(raw_admin)
                self.assertEqual(adm["local_bytes_uploaded"], len(b1) + len(b2) + len(b3))
                self.assertEqual(adm["local_bytes_downloaded"], len(b1))
                self.assertEqual(adm["local_bytes_verified"], len(b1))
                self.assertGreater(adm["evaluation_counts"]["live"], 0)
                self.assertGreater(adm["evaluation_counts"]["simulated"] + adm["evaluation_counts"]["mock"], 0)
            finally:
                srv1.shutdown()
                srv1.server_close()

            # 11. Restart application cleanly on same persistent db/settings/work_dir
            svc2 = TransferService(
                config_path=cfg_path,
                db_path=db_path,
                work_dir=work_dir,
                settings_path=settings_path,
                persist_mock=True,
            )
            srv2, _, url2 = _start_server(svc2)
            try:
                reloaded_set = json.loads(urllib.request.urlopen(f"{url2}/api/settings").read().decode())["settings"]
                self.assertEqual(reloaded_set["theme"], "light")
                self.assertEqual(reloaded_set["locale"], "ur-Latn")
                self.assertEqual(reloaded_set["library_view"], "grid")
                self.assertTrue(reloaded_set["onboarding_completed"])
                self.assertEqual(reloaded_set["output_dir"], str(pref_dir))

                lib2 = json.loads(urllib.request.urlopen(f"{url2}/api/library").read().decode())["transfers"]
                self.assertEqual(len(lib2), 3)
                by_id = {x["transfer_id"]: x for x in lib2}
                self.assertTrue(by_id[tid1]["is_favorite"])
                self.assertEqual(by_id[tid1]["state"], "verified")
                self.assertEqual(by_id[tid2]["state"], "failed")
                self.assertEqual(by_id[tid3]["state"], "uploaded")

                # Retrieve the 3rd (long-filename) file AFTER restart into remembered preferred folder
                code_dl3, dl3 = _post_json(f"{url2}/api/library/download", {"transfer_id": tid3})
                self.assertEqual(code_dl3, 200)
                self.assertTrue(dl3["verified"])
                self.assertTrue(dl3["saved_to_custom_dir"])
                out3 = Path(dl3["output_path"])
                self.assertEqual(out3.parent.resolve(), pref_dir.resolve())
                self.assertEqual(hashlib.sha256(out3.read_bytes()).hexdigest(), hashlib.sha256(b3).hexdigest())
            finally:
                srv2.shutdown()
                srv2.server_close()


if __name__ == "__main__":
    unittest.main()
