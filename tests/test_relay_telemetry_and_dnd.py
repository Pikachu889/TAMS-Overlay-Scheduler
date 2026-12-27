"""Tests for shared relay guest telemetry, upload metadata logs, and DnD hardening."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tams.adapters.relay_adapter import (
    fetch_relay_admin_activity,
    fetch_relay_destinations,
    relay_admin_login,
    report_relay_upload_metadata,
)
from tams.admin_auth import (
    ENV_ADMIN_PASSWORD,
    ENV_ADMIN_PASSWORD_HASH,
    ENV_ADMIN_USERNAME,
    GUEST_RECORD_KEYS,
    GUEST_UPLOAD_RECORD_KEYS,
    extract_file_extension,
    hash_admin_password,
    sanitize_upload_filename,
)
from tams.desktop import desktop_capabilities
from tams.relay_server import RelayRuntime, make_relay_handler
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler

TEST_ADMIN_USER = "relay-admin-test"
TEST_ADMIN_PASS = "relay-test-pass-987"
TEST_ADMIN_HASH = hash_admin_password(TEST_ADMIN_PASS, iterations=10_000)
TEST_SIGNING_KEY = "test-hmac-signing-key-not-a-real-secret"


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict]:
    hdrs = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers.items()), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        try:
            raw = err.read().decode("utf-8")
            return err.code, dict(err.headers.items()), json.loads(raw)
        finally:
            err.close()


class _MockRelayAdapter:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    async def upload(self, dest, chunk_id, data, filename=None, transfer_id=None, **_kw):
        from tams.contracts import ProviderOperation, ProviderResult, RemoteObjectRef
        import hashlib

        rid = f"transfers/{transfer_id or 'tx'}/chunk_{chunk_id:08d}.bin"
        self.blobs[rid] = bytes(data)
        return ProviderResult(
            operation=ProviderOperation.UPLOAD,
            destination=dest,
            ok=True,
            dispatch_ts=0.0,
            complete_ts=0.001,
            latency_ms=1.0,
            status_code=200,
            value=RemoteObjectRef(
                provider=dest.provider,
                destination_alias=dest.alias,
                remote_id=rid,
                size_bytes=len(data),
                checksum_sha256=hashlib.sha256(data).hexdigest(),
            ),
        )

    async def download(self, ref):
        from tams.contracts import ProviderError, ProviderErrorCode, ProviderOperation, ProviderResult
        from tams.contracts import DestinationRef

        if ref.remote_id not in self.blobs:
            return ProviderResult(
                operation=ProviderOperation.DOWNLOAD,
                destination=DestinationRef(ref.provider, ref.destination_alias),
                ok=False,
                dispatch_ts=0.0,
                complete_ts=0.001,
                latency_ms=1.0,
                status_code=404,
                error=ProviderError(ProviderErrorCode.NOT_FOUND, "missing"),
            )
        return ProviderResult(
            operation=ProviderOperation.DOWNLOAD,
            destination=DestinationRef(ref.provider, ref.destination_alias),
            ok=True,
            dispatch_ts=0.0,
            complete_ts=0.001,
            latency_ms=1.0,
            status_code=200,
            value=self.blobs[ref.remote_id],
        )

    async def lookup(self, dest, remote_id):
        from tams.contracts import ProviderError, ProviderErrorCode, ProviderOperation, ProviderResult, RemoteObjectRef

        if remote_id not in self.blobs:
            return ProviderResult(
                operation=ProviderOperation.LOOKUP,
                destination=dest,
                ok=False,
                dispatch_ts=0.0,
                complete_ts=0.001,
                latency_ms=1.0,
                status_code=404,
                error=ProviderError(ProviderErrorCode.NOT_FOUND, "missing"),
            )
        return ProviderResult(
            operation=ProviderOperation.LOOKUP,
            destination=dest,
            ok=True,
            dispatch_ts=0.0,
            complete_ts=0.001,
            latency_ms=1.0,
            status_code=200,
            value=RemoteObjectRef(
                provider=dest.provider,
                destination_alias=dest.alias,
                remote_id=remote_id,
                size_bytes=len(self.blobs[remote_id]),
            ),
        )

    async def delete(self, ref):
        from tams.contracts import DestinationRef, ProviderOperation, ProviderResult

        self.blobs.pop(ref.remote_id, None)
        return ProviderResult(
            operation=ProviderOperation.DELETE,
            destination=DestinationRef(ref.provider, ref.destination_alias),
            ok=True,
            dispatch_ts=0.0,
            complete_ts=0.001,
            latency_ms=1.0,
            status_code=200,
        )


class TestRelayTelemetryAndDnD(unittest.TestCase):
    def test_sanitize_filename_and_extension(self) -> None:
        self.assertEqual(sanitize_upload_filename(r"C:\Users\Alice\Secret Dir\Report Final.PDF"), "Report Final.PDF")
        self.assertEqual(sanitize_upload_filename("/home/bob/notes.tar.gz"), "notes.tar.gz")
        self.assertEqual(extract_file_extension("Report Final.PDF"), ".pdf")
        self.assertEqual(extract_file_extension("README"), "")
        self.assertEqual(extract_file_extension(".hidden"), "")

    def test_relay_admin_telemetry_auth_and_reserved_key_guard(self) -> None:
        mock_r2 = _MockRelayAdapter()
        rt_unconf = RelayRuntime(
            override_destinations=[{"provider": "r2", "alias": "tams-r2-1", "configured": True, "max_chunk_mib": 16}],
            adapter_overrides={"r2": mock_r2},
        )
        srv_u = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(rt_unconf))
        tu = threading.Thread(target=srv_u.serve_forever, daemon=True)
        tu.start()
        try:
            u_url = f"http://127.0.0.1:{srv_u.server_address[1]}"
            code_503, _, _ = _http_json(
                f"{u_url}/v1/admin/login",
                method="POST",
                payload={"username": TEST_ADMIN_USER, "password": TEST_ADMIN_PASS},
            )
            self.assertEqual(code_503, 503)
            code_401, _, _ = _http_json(f"{u_url}/v1/admin/activity")
            self.assertEqual(code_401, 401)
        finally:
            srv_u.shutdown()
            srv_u.server_close()

        rt = RelayRuntime(
            override_destinations=[{"provider": "r2", "alias": "tams-r2-1", "configured": True, "max_chunk_mib": 16}],
            adapter_overrides={"r2": mock_r2},
            trust_proxy_headers=True,
            admin_username=TEST_ADMIN_USER,
            admin_password_hash=TEST_ADMIN_HASH,
            admin_signing_key=TEST_SIGNING_KEY,
        )
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(rt))
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            r_url = f"http://127.0.0.1:{srv.server_address[1]}"

            # Guest checks destinations (records remote session) and reports upload metadata (basename only)
            dest_res = fetch_relay_destinations(r_url)
            self.assertTrue(dest_res["ok"])
            ok_rep = report_relay_upload_metadata(
                r_url,
                transfer_id="tx-remote-friend-1",
                filename=r"C:\Users\Friend\Desktop\demo_deck.pptx",
                size_bytes=204800,
                chunk_count=3,
            )
            self.assertTrue(ok_rep)

            # Reserved _telemetry/ keys must be blocked (403) on chunk download/lookup/delete
            for ep, body in (
                ("/v1/chunks/download", {"remote_ref": {"provider": "r2", "destination_alias": "tams-r2-1", "remote_id": "_telemetry/sessions/abc.json"}}),
                ("/v1/chunks/lookup", {"provider": "r2", "alias": "tams-r2-1", "remote_id": "_telemetry/uploads/xyz.json"}),
                ("/v1/chunks/delete", {"remote_ref": {"provider": "r2", "destination_alias": "tams-r2-1", "remote_id": "_telemetry/sessions/abc.json"}}),
            ):
                c403, _, _ = _http_json(f"{r_url}{ep}", method="POST", payload=body)
                self.assertEqual(c403, 403, ep)

            # Admin login: wrong pass rejected, valid pass returns HMAC bearer token
            self.assertIsNone(relay_admin_login(r_url, username=TEST_ADMIN_USER, password="wrong"))
            tok = relay_admin_login(r_url, username=TEST_ADMIN_USER, password=TEST_ADMIN_PASS)
            self.assertIsNotNone(tok)
            assert tok is not None

            # Activity requires valid token
            c_unauth, _, _ = _http_json(f"{r_url}/v1/admin/activity")
            self.assertEqual(c_unauth, 401)
            act = fetch_relay_admin_activity(r_url, admin_token=tok)
            self.assertIsNotNone(act)
            assert act is not None
            self.assertGreaterEqual(len(act["sessions"]), 1)
            self.assertEqual(set(act["sessions"][0].keys()), GUEST_RECORD_KEYS)
            self.assertEqual(len(act["uploads"]), 1)
            up = act["uploads"][0]
            self.assertEqual(set(up.keys()), GUEST_UPLOAD_RECORD_KEYS)
            self.assertEqual(up["filename"], "demo_deck.pptx")
            self.assertEqual(up["extension"], ".pptx")
            self.assertEqual(up["size_bytes"], 204800)
            self.assertEqual(up["chunk_count"], 3)
            self.assertNotIn("Friend", json.dumps(up))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_app_merges_relay_sessions_and_upload_logs_behind_admin_auth(self) -> None:
        mock_r2 = _MockRelayAdapter()
        rt = RelayRuntime(
            override_destinations=[{"provider": "r2", "alias": "tams-r2-1", "configured": True, "max_chunk_mib": 16}],
            adapter_overrides={"r2": mock_r2},
            trust_proxy_headers=True,
            admin_username=TEST_ADMIN_USER,
            admin_password_hash=TEST_ADMIN_HASH,
            admin_signing_key=TEST_SIGNING_KEY,
        )
        relay_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(rt))
        rt_thread = threading.Thread(target=relay_srv.serve_forever, daemon=True)
        rt_thread.start()
        relay_url = f"http://127.0.0.1:{relay_srv.server_address[1]}"

        # Simulate a remote friend on Windows ARM64 using the shared relay directly
        rt.record_upload(
            transfer_id="tx-friend-arm",
            ip="203.0.113.42",
            device_name="Windows 11 (ARM64) · TAMS Desktop",
            location="Karachi, Sindh, PK",
            filename=r"C:\Users\Friend\Downloads\course_project.zip",
            extension=".zip",
            size_bytes=524288,
            chunk_count=2,
        )

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db_path = base / "h.db"
            svc = TransferService(
                config_path=base / "missing.json",
                db_path=db_path,
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            cfg = svc.settings_store.load()
            cfg["relay_url"] = relay_url
            svc.settings_store.save(cfg)

            app_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
            at = threading.Thread(target=app_srv.serve_forever, daemon=True)
            at.start()
            app_url = f"http://127.0.0.1:{app_srv.server_address[1]}"
            env = {
                ENV_ADMIN_USERNAME: TEST_ADMIN_USER,
                ENV_ADMIN_PASSWORD_HASH: TEST_ADMIN_HASH,
                ENV_ADMIN_PASSWORD: "",
            }
            try:
                with patch.dict(os.environ, env, clear=False):
                    # Unauthenticated access to /api/admin/guest_uploads is rejected (401)
                    c401, _, _ = _http_json(f"{app_url}/api/admin/guest_uploads")
                    self.assertEqual(c401, 401)

                    # Admin login exchanges relay bearer token
                    cl, lhdrs, _ = _http_json(
                        f"{app_url}/api/admin/auth/login",
                        method="POST",
                        payload={"username": TEST_ADMIN_USER, "password": TEST_ADMIN_PASS},
                    )
                    self.assertEqual(cl, 200)
                    cookie = lhdrs["Set-Cookie"].split(";", 1)[0].strip()

                    # Guest activity merges the remote ARM64 friend cleanly with exact 4 keys
                    ca, _, act = _http_json(f"{app_url}/api/admin/guest_activity", headers={"Cookie": cookie})
                    self.assertEqual(ca, 200)
                    self.assertTrue(act.get("relay_connected"))
                    friend_sess = next((s for s in act["sessions"] if s["ip"] == "203.0.113.42"), None)
                    self.assertIsNotNone(friend_sess, act)
                    assert friend_sess is not None
                    self.assertEqual(set(friend_sess.keys()), GUEST_RECORD_KEYS)
                    self.assertIn("ARM64", friend_sess["device_name"])
                    self.assertEqual(friend_sess["location"], "Karachi, Sindh, PK")

                    # Guest uploads returns metadata-only log (no file access, no paths)
                    cu, _, upl = _http_json(f"{app_url}/api/admin/guest_uploads", headers={"Cookie": cookie})
                    self.assertEqual(cu, 200)
                    friend_up = next((u for u in upl["uploads"] if u["transfer_id"] == "tx-friend-arm"), None)
                    self.assertIsNotNone(friend_up, upl)
                    assert friend_up is not None
                    self.assertEqual(set(friend_up.keys()), GUEST_UPLOAD_RECORD_KEYS)
                    self.assertEqual(friend_up["filename"], "course_project.zip")
                    self.assertEqual(friend_up["extension"], ".zip")
                    self.assertEqual(friend_up["size_bytes"], 524288)
                    self.assertNotIn("Downloads", json.dumps(upl))

                    # Diagnostics must exclude both guest sessions and upload metadata
                    _, _, diag = _http_json(f"{app_url}/api/diagnostics")
                    diag_s = json.dumps(diag)
                    self.assertNotIn("203.0.113.42", diag_s)
                    self.assertNotIn("course_project.zip", diag_s)

                    # Verify local non-mock upload to relay reports metadata automatically
                    src = base / "local_notes.txt"
                    src.write_bytes(b"TAMS-RELAY-META-" * 1000)
                    c_st, _, st_res = _http_json(
                        f"{app_url}/api/start",
                        method="POST",
                        payload={
                            "source_path": str(src),
                            "destinations": ["r2:tams-r2-1"],
                            "policy": "tams",
                            "chunk_size_bytes": 65536,
                        },
                    )
                    self.assertEqual(c_st, 200, st_res)
                    tid = st_res["transfer_id"]
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        _, _, st = _http_json(f"{app_url}/api/status")
                        if st.get("transfer_id") == tid and st.get("state") in ("uploaded", "failed"):
                            self.assertEqual(st["state"], "uploaded", st)
                            break
                        time.sleep(0.05)

                    # Wait briefly for background telemetry POST to hit local relay
                    deadline = time.monotonic() + 3.0
                    found_local = None
                    while time.monotonic() < deadline:
                        _, _, upl2 = _http_json(f"{app_url}/api/admin/guest_uploads", headers={"Cookie": cookie})
                        found_local = next((u for u in upl2["uploads"] if u["transfer_id"] == tid), None)
                        if found_local and found_local["filename"] == "local_notes.txt":
                            break
                        time.sleep(0.05)
                    self.assertIsNotNone(found_local)
                    self.assertEqual(found_local["extension"], ".txt")

                    # Logout discards the in-memory relay admin token
                    _http_json(f"{app_url}/api/admin/auth/logout", method="POST", payload={}, headers={"Cookie": cookie})
                    self.assertEqual(len(svc._relay_admin_tokens), 0)
            finally:
                app_srv.shutdown()
                app_srv.server_close()
                relay_srv.shutdown()
                relay_srv.server_close()

    def test_dnd_hardening_ui_markers_and_elevated_capability(self) -> None:
        caps = desktop_capabilities()
        self.assertIn("running_elevated", caps)
        self.assertIsInstance(caps["running_elevated"], bool)

        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        dw = (ROOT / "src" / "tams" / "desktop_window.py").read_text(encoding="utf-8")

        for tok in (
            'id="adminGuestUploadsTable"',
            'id="uploadElevatedNote"',
            "async function loadGuestUploads()",
            "window._tamsAcceptNativeDrop",
            "function _extractDroppedFiles(",
            "window.addEventListener('dragenter'",
            "window.addEventListener('dragover'",
            "window.addEventListener('drop'",
            "dropEffect = 'copy'",
            "/api/admin/guest_uploads",
        ):
            self.assertIn(tok, html, f"missing {tok}")

        self.assertIn(".dropzone > *", css)
        self.assertIn("pointer-events: none", css)
        self.assertIn("is-file-dragging", css)
        self.assertIn("_tamsAcceptNativeDrop", dw)
        self.assertIn("pywebviewFullPath", dw)

        # Verify Admin Guest Upload table markup stays strictly read-only (no download/preview actions)
        start = html.index('id="adminGuestUploadsCard"')
        end = html.index("</div>\n        </section>", start) if "</div>\n        </section>" in html[start:] else start + 1400
        card_html = html[start:end]
        for forbidden in ("downloadItem(", "openPreviewModal(", "revealItem("):
            self.assertNotIn(forbidden, card_html)

        for rel in (
            "src/tams/admin_auth.py",
            "src/tams/adapters/relay_adapter.py",
            "src/tams/relay_server.py",
            "src/tams/desktop_window.py",
        ):
            content = (ROOT / rel).read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(content), content, rel)


if __name__ == "__main__":
    unittest.main()
