"""Tests for Admin Workspace authentication and minimal guest activity logging."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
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

from tams.admin_auth import (
    DEFAULT_ADMIN_PASSWORD_HASH,
    DEFAULT_ADMIN_USERNAME,
    ENV_ADMIN_PASSWORD,
    ENV_ADMIN_PASSWORD_HASH,
    ENV_ADMIN_USERNAME,
    ENV_GEOIP_LOOKUP,
    ENV_RESOLVE_LOOPBACK_IP,
    ENV_TRUST_PROXY_HEADERS,
    GUEST_RECORD_KEYS,
    AdminAuthManager,
    GeoIPLookupCache,
    GuestActivityStore,
    derive_coarse_location,
    extract_client_ip,
    extract_session_cookie,
    geoip_lookup_enabled,
    hash_admin_password,
    load_admin_env_file,
    parse_device_name,
    resolve_guest_ip_and_location,
    resolve_loopback_ip_enabled,
    trust_proxy_headers_enabled,
    verify_password_hash,
)
from tams.security import redact_secrets
from tams.ui_service import (
    PROTECTED_ADMIN_GET_PATHS,
    PROTECTED_ADMIN_POST_PATHS,
    TransferService,
    make_handler,
)

UI_HTML = ROOT / "src" / "tams" / "ui_static.html"

SAMPLE_USER = "admin-test-user"
SAMPLE_PASS = "s3cure-admin-test-value"
SAMPLE_HASH = hash_admin_password(SAMPLE_PASS, iterations=10_000)


def _http_req(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    hdrs = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        try:
            return err.code, dict(err.headers.items()), err.read()
        finally:
            err.close()


def _unconfigured_env() -> dict[str, str]:
    return {
        ENV_ADMIN_USERNAME: "",
        ENV_ADMIN_PASSWORD_HASH: "",
        ENV_ADMIN_PASSWORD: "",
        ENV_TRUST_PROXY_HEADERS: "0",
        ENV_GEOIP_LOOKUP: "0",
        ENV_RESOLVE_LOOPBACK_IP: "0",
    }


class TestAdminAuthPrimitives(unittest.TestCase):
    def test_password_hash_roundtrip_and_rejection(self) -> None:
        encoded = hash_admin_password("example-pass-123", iterations=10_000)
        self.assertTrue(encoded.startswith("pbkdf2_sha256$10000$"))
        self.assertTrue(verify_password_hash("example-pass-123", encoded))
        self.assertFalse(verify_password_hash("wrong-pass", encoded))
        self.assertFalse(verify_password_hash("example-pass-123", "bad-format"))
        self.assertFalse(verify_password_hash("example-pass-123", "pbkdf2_sha256$100$aa$bb"))

    def test_auth_manager_fail_closed_when_unconfigured(self) -> None:
        mgr = AdminAuthManager(env={}, allow_builtin_default=False)
        self.assertFalse(mgr.is_configured())
        ok, tok, code, _ = mgr.authenticate("admin", "anything")
        self.assertFalse(ok)
        self.assertIsNone(tok)
        self.assertEqual(code, 503)
        self.assertIsNone(mgr.verify_session("forged"))

        disabled_mgr = AdminAuthManager(env={ENV_ADMIN_USERNAME: ""})
        self.assertFalse(disabled_mgr.is_configured())
        ok2, tok2, code2, _ = disabled_mgr.authenticate("admin", "anything")
        self.assertFalse(ok2)
        self.assertIsNone(tok2)
        self.assertEqual(code2, 503)
        self.assertIsNone(disabled_mgr.verify_session("forged"))

    def test_auth_manager_builtin_packaged_default_and_override(self) -> None:
        mgr = AdminAuthManager(env={})
        self.assertTrue(mgr.is_configured())
        self.assertEqual(DEFAULT_ADMIN_USERNAME, "admin")
        self.assertTrue(DEFAULT_ADMIN_PASSWORD_HASH.startswith("pbkdf2_sha256$200000$"))
        ok, tok, code, _ = mgr.authenticate("admin", "wrong-password")
        self.assertFalse(ok)
        self.assertIsNone(tok)
        self.assertEqual(code, 401)
        self.assertIsNone(mgr.verify_session("forged-token"))

        override_mgr = AdminAuthManager(
            env={
                ENV_ADMIN_USERNAME: SAMPLE_USER,
                ENV_ADMIN_PASSWORD_HASH: SAMPLE_HASH,
            }
        )
        ok2, tok2, code2, _ = override_mgr.authenticate(SAMPLE_USER, SAMPLE_PASS)
        self.assertTrue(ok2)
        self.assertEqual(code2, 200)
        self.assertIsNotNone(override_mgr.verify_session(tok2))

    def test_auth_manager_hash_mode_ttl_and_logout(self) -> None:
        now = [100.0]
        env = {
            ENV_ADMIN_USERNAME: SAMPLE_USER,
            ENV_ADMIN_PASSWORD_HASH: SAMPLE_HASH,
            "TAMS_ADMIN_SESSION_TTL_SECONDS": "120",
        }
        mgr = AdminAuthManager(env=env, clock=lambda: now[0])
        self.assertTrue(mgr.is_configured())
        ok, _, code, _ = mgr.authenticate(SAMPLE_USER, "wrong")
        self.assertFalse(ok)
        self.assertEqual(code, 401)

        ok, tok, code, _ = mgr.authenticate(SAMPLE_USER, SAMPLE_PASS)
        self.assertTrue(ok)
        self.assertEqual(code, 200)
        assert tok is not None
        meta = mgr.verify_session(tok)
        self.assertIsNotNone(meta)
        assert meta is not None
        self.assertEqual(meta["username"], SAMPLE_USER)

        now[0] += 121.0
        self.assertIsNone(mgr.verify_session(tok))

        ok2, tok2, _, _ = mgr.authenticate(SAMPLE_USER, SAMPLE_PASS)
        self.assertTrue(ok2)
        self.assertTrue(mgr.logout(tok2))
        self.assertIsNone(mgr.verify_session(tok2))

    def test_auth_manager_plaintext_env_mode(self) -> None:
        env = {
            ENV_ADMIN_USERNAME: SAMPLE_USER,
            ENV_ADMIN_PASSWORD: SAMPLE_PASS,
        }
        mgr = AdminAuthManager(env=env)
        ok, tok, code, _ = mgr.authenticate(SAMPLE_USER, SAMPLE_PASS)
        self.assertTrue(ok)
        self.assertEqual(code, 200)
        self.assertIsNotNone(mgr.verify_session(tok))

    def test_cookie_ip_device_and_coarse_location_parsing(self) -> None:
        self.assertEqual(
            extract_session_cookie("other=1; tams_admin_session=abc_123; tracking=nope"),
            "abc_123",
        )
        self.assertIsNone(extract_session_cookie("other=1"))

        # Proxy headers ignored unless explicitly trusted
        hdrs = {"X-Forwarded-For": "93.184.216.34", "X-TAMS-Coarse-Location": "Test City"}
        self.assertEqual(extract_client_ip("127.0.0.1", hdrs, trust_proxy=False), "127.0.0.1")
        self.assertEqual(extract_client_ip("127.0.0.1", hdrs, trust_proxy=True), "93.184.216.34")

        self.assertEqual(
            parse_device_name("Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36"),
            "Windows · Chrome",
        )
        self.assertEqual(
            parse_device_name("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) Safari/605.1.15"),
            "macOS · Safari",
        )
        self.assertEqual(parse_device_name("curl/8.0.1"), "CLI Client")
        self.assertEqual(parse_device_name(""), "Unknown Device")

        self.assertEqual(derive_coarse_location("127.0.0.1"), "Local")
        self.assertEqual(derive_coarse_location("::1"), "Local")
        self.assertEqual(derive_coarse_location("192.168.1.5"), "Local Network")
        self.assertEqual(derive_coarse_location("93.184.216.34", hdrs, trust_proxy=False), "Unknown")
        self.assertEqual(derive_coarse_location("93.184.216.34", hdrs, trust_proxy=True), "Test City")

    def test_proxy_headers_ipv4_mapped_and_geo_headers(self) -> None:
        self.assertEqual(extract_client_ip("::ffff:93.184.216.34"), "93.184.216.34")
        self.assertEqual(
            extract_client_ip("127.0.0.1", {"CF-Connecting-IP": "1.1.1.1"}, trust_proxy=True),
            "1.1.1.1",
        )
        self.assertEqual(
            extract_client_ip("127.0.0.1", {"True-Client-IP": "8.8.4.4"}, trust_proxy=True),
            "8.8.4.4",
        )
        self.assertEqual(
            extract_client_ip("127.0.0.1", {"X-Real-IP": "8.8.8.8"}, trust_proxy=True),
            "8.8.8.8",
        )
        self.assertEqual(
            extract_client_ip(
                "127.0.0.1",
                {"X-Forwarded-For": "10.0.0.2, 93.184.216.34, 1.1.1.1"},
                trust_proxy=True,
            ),
            "93.184.216.34",
        )

        cf_hdrs = {"CF-IPCity": "Lahore", "CF-Region": "Punjab", "CF-IPCountry": "PK"}
        self.assertEqual(
            derive_coarse_location("93.184.216.34", cf_hdrs, trust_proxy=True),
            "Lahore, Punjab, PK",
        )
        self.assertEqual(
            derive_coarse_location("93.184.216.34", {"CF-IPCountry": "XX"}, trust_proxy=True),
            "Unknown",
        )
        vercel_hdrs = {
            "X-Vercel-IP-City": "Karachi",
            "X-Vercel-IP-Country-Region": "Sindh",
            "X-Vercel-IP-Country": "PK",
        }
        self.assertEqual(
            derive_coarse_location("93.184.216.34", vercel_hdrs, trust_proxy=True),
            "Karachi, Sindh, PK",
        )

    def test_geoip_cache_loopback_resolution_and_offline_fallback(self) -> None:
        calls: list[str | None] = []

        def fake_lookup(ip: str | None) -> tuple[str | None, str] | None:
            calls.append(ip)
            if ip is None:
                return ("93.184.216.34", "Lahore, Punjab, Pakistan")
            if ip == "1.1.1.1":
                return ("1.1.1.1", "Sydney, New South Wales, Australia")
            return None

        cache = GeoIPLookupCache(lookup_fn=fake_lookup)
        ip, loc = resolve_guest_ip_and_location(
            "127.0.0.1",
            trust_proxy=False,
            allow_geoip_lookup=True,
            resolve_loopback=True,
            geoip_cache=cache,
        )
        self.assertEqual(ip, "93.184.216.34")
        self.assertEqual(loc, "Lahore, Punjab, Pakistan")

        # Cached repeat does not re-query lookup_fn
        ip2, loc2 = resolve_guest_ip_and_location(
            "127.0.0.1",
            trust_proxy=False,
            allow_geoip_lookup=True,
            resolve_loopback=True,
            geoip_cache=cache,
        )
        self.assertEqual((ip2, loc2), (ip, loc))
        self.assertEqual(calls.count(None), 1)

        # LAN visit reuses cached self coarse location
        lan_loc = derive_coarse_location(
            "192.168.1.25",
            allow_geoip_lookup=True,
            geoip_cache=cache,
        )
        self.assertEqual(lan_loc, "Lahore, Punjab, Pakistan (LAN)")

        # Public IP resolves and caches
        pub_loc = derive_coarse_location("1.1.1.1", allow_geoip_lookup=True, geoip_cache=cache)
        self.assertEqual(pub_loc, "Sydney, New South Wales, Australia")
        self.assertEqual(calls.count("1.1.1.1"), 1)

        # Offline failure falls back cleanly
        offline_cache = GeoIPLookupCache(lookup_fn=lambda _ip: None)
        self.assertEqual(
            resolve_guest_ip_and_location(
                "127.0.0.1",
                allow_geoip_lookup=True,
                resolve_loopback=True,
                geoip_cache=offline_cache,
            ),
            ("127.0.0.1", "Local"),
        )
        self.assertEqual(
            derive_coarse_location("8.8.8.8", allow_geoip_lookup=True, geoip_cache=offline_cache),
            "Unknown",
        )

    def test_load_env_file_and_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "# comment\n"
                "TAMS_TEST_A='from_file'\n"
                'TAMS_TEST_B="kept_or_loaded"\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"TAMS_TEST_B": "from_env"}, clear=False):
                os.environ.pop("TAMS_TEST_A", None)
                loaded = load_admin_env_file([env_file])
                self.assertEqual(len(loaded), 1)
                self.assertEqual(os.environ.get("TAMS_TEST_A"), "from_file")
                self.assertEqual(os.environ.get("TAMS_TEST_B"), "from_env")
                os.environ.pop("TAMS_TEST_A", None)

    def test_replace_session_ip_location_removes_placeholder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = GuestActivityStore(Path(tmp) / "g.db")
            store.record_visit(ip="127.0.0.1", device_name="Windows · Chrome", location="Local")
            store.replace_session_ip_location(
                old_ip="127.0.0.1",
                new_ip="93.184.216.34",
                device_name="Windows · Chrome",
                new_location="Lahore, Punjab, Pakistan",
            )
            rows = store.list_sessions()
            self.assertEqual(len(rows), 1)
            self.assertEqual(set(rows[0].keys()), GUEST_RECORD_KEYS)
            self.assertEqual(rows[0]["ip"], "93.184.216.34")
            self.assertEqual(rows[0]["location"], "Lahore, Punjab, Pakistan")

    def test_runtime_geoip_and_proxy_flags_default_enabled_without_env(self) -> None:
        self.assertTrue(trust_proxy_headers_enabled({}))
        self.assertTrue(geoip_lookup_enabled({}))
        self.assertTrue(resolve_loopback_ip_enabled({}))

        disabled = {
            ENV_TRUST_PROXY_HEADERS: "0",
            ENV_GEOIP_LOOKUP: "0",
            ENV_RESOLVE_LOOPBACK_IP: "0",
        }
        self.assertFalse(trust_proxy_headers_enabled(disabled))
        self.assertFalse(geoip_lookup_enabled(disabled))
        self.assertFalse(resolve_loopback_ip_enabled(disabled))

    def test_setup_admin_script_writes_hashed_env_without_plaintext(self) -> None:
        scripts_dir = str(ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import setup_admin

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text("KEEP_ME=hello\nTAMS_ADMIN_PASSWORD=old_plain\n", encoding="utf-8")
            rc = setup_admin.main(
                [
                    "--username",
                    "localadmin",
                    "--password",
                    "MyTestSetupValue9!",
                    "--env-file",
                    str(env_file),
                    "--force",
                ]
            )
            self.assertEqual(rc, 0)
            txt = env_file.read_text(encoding="utf-8")
            self.assertIn("KEEP_ME=hello", txt)
            self.assertNotIn("TAMS_ADMIN_PASSWORD=", txt)
            self.assertNotIn("MyTestSetupValue9!", txt)
            self.assertIn("TAMS_ADMIN_USERNAME=localadmin", txt)
            self.assertIn("TAMS_ADMIN_PASSWORD_HASH=pbkdf2_sha256$", txt)
            self.assertIn("TAMS_TRUST_PROXY_HEADERS=1", txt)
            self.assertIn("TAMS_GEOIP_LOOKUP=1", txt)
            self.assertIn("TAMS_RESOLVE_LOOPBACK_IP=1", txt)
            self.assertIn("TAMS_HOST=0.0.0.0", txt)

            # Confirm generated hash authenticates cleanly via AdminAuthManager
            kv = dict(
                ln.split("=", 1)
                for ln in txt.splitlines()
                if ln.strip() and not ln.startswith("#") and "=" in ln
            )
            mgr = AdminAuthManager(env=kv)
            ok, tok, code, _ = mgr.authenticate("localadmin", "MyTestSetupValue9!")
            self.assertTrue(ok)
            self.assertEqual(code, 200)
            self.assertIsNotNone(mgr.verify_session(tok))


class TestAdminAuthHttpAndPrivacy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.db_path = root / "history.db"
        self.service = TransferService(
            db_path=self.db_path,
            work_dir=root / "runs",
            settings_path=root / "settings.json",
            config_path=root / "missing_config.json",
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.service))
        port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)
        self._tmp.cleanup()

    def test_user_workspace_remains_open_without_login(self) -> None:
        with patch.dict(os.environ, _unconfigured_env(), clear=False):
            for path in (
                "/",
                "/api/library",
                "/api/destinations",
                "/api/storage/overview",
                "/api/activity",
                "/api/status",
            ):
                code, _, _ = _http_req(f"{self.base_url}{path}")
                self.assertEqual(code, 200, f"Expected 200 for open User route {path}")

            plan_code, _, _ = _http_req(
                f"{self.base_url}/api/plan",
                method="POST",
                payload={"files": [{"name": "demo.txt", "size_bytes": 128}]},
            )
            self.assertEqual(plan_code, 200)

            start_code, _, _ = _http_req(
                f"{self.base_url}/api/start",
                method="POST",
                payload={},
            )
            self.assertNotIn(start_code, (401, 403))

    def test_fail_closed_blocks_all_admin_routes_when_unconfigured(self) -> None:
        with patch.dict(os.environ, _unconfigured_env(), clear=False):
            code, _, body = _http_req(f"{self.base_url}/api/admin/auth/status")
            self.assertEqual(code, 200)
            data = json.loads(body.decode("utf-8"))
            self.assertFalse(data["configured"])
            self.assertFalse(data["authenticated"])

            lcode, _, _ = _http_req(
                f"{self.base_url}/api/admin/auth/login",
                method="POST",
                payload={"username": SAMPLE_USER, "password": SAMPLE_PASS},
            )
            self.assertEqual(lcode, 503)

            for path in sorted(PROTECTED_ADMIN_GET_PATHS):
                gcode, _, _ = _http_req(f"{self.base_url}{path}")
                self.assertEqual(gcode, 401, f"Expected 401 for unconfigured GET {path}")

            for path in sorted(PROTECTED_ADMIN_POST_PATHS):
                pcode, _, _ = _http_req(f"{self.base_url}{path}", method="POST", payload={})
                self.assertEqual(pcode, 401, f"Expected 401 for unconfigured POST {path}")

    def test_login_cookie_flags_protected_access_and_logout(self) -> None:
        env = {
            ENV_ADMIN_USERNAME: SAMPLE_USER,
            ENV_ADMIN_PASSWORD_HASH: SAMPLE_HASH,
            ENV_ADMIN_PASSWORD: "",
            ENV_TRUST_PROXY_HEADERS: "0",
            ENV_GEOIP_LOOKUP: "0",
            ENV_RESOLVE_LOOPBACK_IP: "0",
        }
        with patch.dict(os.environ, env, clear=False):
            # Wrong password -> 401
            bad_code, _, _ = _http_req(
                f"{self.base_url}/api/admin/auth/login",
                method="POST",
                payload={"username": SAMPLE_USER, "password": "incorrect-password"},
            )
            self.assertEqual(bad_code, 401)

            # Forged cookie -> 401
            forge_code, _, _ = _http_req(
                f"{self.base_url}/api/admin/summary",
                headers={"Cookie": "tams_admin_session=forged-token-value"},
            )
            self.assertEqual(forge_code, 401)

            # Valid login -> 200 with HttpOnly; SameSite=Strict cookie
            code, hdrs, body = _http_req(
                f"{self.base_url}/api/admin/auth/login",
                method="POST",
                payload={"username": SAMPLE_USER, "password": SAMPLE_PASS},
            )
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(body.decode("utf-8"))["authenticated"])
            set_cookie = hdrs.get("Set-Cookie", "")
            self.assertIn("tams_admin_session=", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Strict", set_cookie)
            cookie_hdr = set_cookie.split(";", 1)[0].strip()

            # Protected endpoints now allow access
            for path in (
                "/api/admin/summary",
                "/api/admin/guest_activity",
                "/api/dashboard",
                "/api/storage",
                "/api/availability/status",
                "/api/visualizer/scenarios",
            ):
                acode, _, _ = _http_req(f"{self.base_url}{path}", headers={"Cookie": cookie_hdr})
                self.assertEqual(acode, 200, f"Expected 200 for authenticated GET {path}")

            # Logout invalidates cookie server-side
            out_code, out_hdrs, _ = _http_req(
                f"{self.base_url}/api/admin/auth/logout",
                method="POST",
                payload={},
                headers={"Cookie": cookie_hdr},
            )
            self.assertEqual(out_code, 200)
            self.assertIn("Max-Age=0", out_hdrs.get("Set-Cookie", ""))

            replay_code, _, _ = _http_req(
                f"{self.base_url}/api/admin/summary",
                headers={"Cookie": cookie_hdr},
            )
            self.assertEqual(replay_code, 401)

    def test_guest_activity_records_strictly_minimal_fields(self) -> None:
        env = {
            ENV_ADMIN_USERNAME: SAMPLE_USER,
            ENV_ADMIN_PASSWORD_HASH: SAMPLE_HASH,
            ENV_ADMIN_PASSWORD: "",
            ENV_TRUST_PROXY_HEADERS: "0",
            ENV_GEOIP_LOOKUP: "0",
            ENV_RESOLVE_LOOPBACK_IP: "0",
        }
        with patch.dict(os.environ, env, clear=False):
            # Guest request containing sensitive-looking headers/query/cookies
            code, _, _ = _http_req(
                f"{self.base_url}/?filename=secret_doc.pdf",
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0",
                    "Cookie": "tracking=secret123",
                    "Referer": "https://private.example/path",
                },
            )
            self.assertEqual(code, 200)

            # Log in as admin to inspect /api/admin/guest_activity
            _, lhdrs, _ = _http_req(
                f"{self.base_url}/api/admin/auth/login",
                method="POST",
                payload={"username": SAMPLE_USER, "password": SAMPLE_PASS},
            )
            cookie_hdr = lhdrs["Set-Cookie"].split(";", 1)[0].strip()

            gcode, _, gbody = _http_req(
                f"{self.base_url}/api/admin/guest_activity",
                headers={"Cookie": cookie_hdr},
            )
            self.assertEqual(gcode, 200)
            raw_text = gbody.decode("utf-8")
            payload = json.loads(raw_text)
            sessions = payload["sessions"]
            self.assertEqual(len(sessions), 1)
            row = sessions[0]
            self.assertEqual(set(row.keys()), GUEST_RECORD_KEYS)
            self.assertEqual(row["ip"], "127.0.0.1")
            self.assertEqual(row["device_name"], "Windows · Chrome")
            self.assertEqual(row["location"], "Local")

            # Verify no raw UA, cookie, referer, or query filename leaked to API or SQLite
            for forbidden in ("secret123", "private.example", "secret_doc.pdf", "Mozilla/5.0"):
                self.assertNotIn(forbidden, raw_text)

            with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
                cols = [r[1] for r in conn.execute("PRAGMA table_info(guest_sessions)").fetchall()]
                self.assertEqual(set(cols), {"session_key", "ip", "device_name", "location", "last_seen_at"})
                dump = "\n".join(str(r) for r in conn.execute("SELECT * FROM guest_sessions").fetchall())
                for forbidden in ("secret123", "private.example", "secret_doc.pdf", "Mozilla/5.0"):
                    self.assertNotIn(forbidden, dump)

    def test_ui_markers_and_secret_hygiene(self) -> None:
        html = UI_HTML.read_text(encoding="utf-8")
        for marker in (
            'id="adminLoginGate"',
            'id="adminGuestTable"',
            'id="btnAdminLogout"',
            'id="adminProtectedContent"',
            "/api/admin/auth/login",
            "/api/admin/auth/logout",
            "/api/admin/guest_activity",
        ):
            self.assertIn(marker, html, f"Missing UI marker {marker}")

        for rel in (
            Path("src/tams/admin_auth.py"),
            Path("tests/_admin_test_helper.py"),
            Path("tests/test_admin_auth_guest_activity.py"),
        ):
            content = (ROOT / rel).read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(content), content, f"Secret pattern detected in {rel}")


if __name__ == "__main__":
    unittest.main()
