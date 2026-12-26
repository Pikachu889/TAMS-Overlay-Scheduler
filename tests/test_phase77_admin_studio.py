"""Phase 77 tests: Admin Studio views, anonymous aggregate activity summary, export isolation, and expiry."""

from __future__ import annotations

import json
import os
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
sys.path.insert(0, str(ROOT / "src"))

from tams.admin_auth import (
    ENV_ADMIN_PASSWORD_HASH,
    ENV_ADMIN_USERNAME,
    ENV_GEOIP_LOOKUP,
    ENV_RESOLVE_LOOPBACK_IP,
    ENV_TRUST_PROXY_HEADERS,
    AdminAuthManager,
)
from tams.security import redact_secrets
from tams.ui_service import PROTECTED_ADMIN_GET_PATHS, TransferService, make_handler
from tests._admin_test_helper import (
    TEST_ADMIN_HASH,
    TEST_ADMIN_PASS,
    TEST_ADMIN_USER,
    admin_get,
    configured_admin_env,
    login_admin_cookie,
)


def _get_status(url: str, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        try:
            return err.code, err.read()
        finally:
            err.close()


class TestPhase77AdminStudio(unittest.TestCase):
    def test_anonymous_activity_summary_export_isolation_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            now = [1000.0]
            service.admin_auth = AdminAuthManager(clock=lambda: now[0])

            # Seed one real transfer whose filename & transfer_id must NOT appear in activity_summary
            secret_name = "confidential_invoice_77.pdf"
            src = base / secret_name
            src.write_bytes(b"Z" * 16_384)
            res = service.start_transfer(
                source_path=str(src),
                destinations=["mock:tams-mock-1"],
                chunk_size_bytes=8192,
            )
            tid = res["transfer_id"]
            for _ in range(80):
                row = service.history.get_by_id(tid)
                if row is not None and row.get("state") == "uploaded":
                    break
                time.sleep(0.03)

            # Seed one identifiable guest record that must NEVER appear in activity_summary or any export
            service.guest_activity.record_visit(
                ip="198.51.100.77",
                device_name="Linux · Firefox",
                location="Testville, RegionX, Neverland",
            )

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"
                self.assertIn("/api/admin/activity_summary", PROTECTED_ADMIN_GET_PATHS)

                env = {
                    ENV_ADMIN_USERNAME: TEST_ADMIN_USER,
                    ENV_ADMIN_PASSWORD_HASH: TEST_ADMIN_HASH,
                    ENV_TRUST_PROXY_HEADERS: "0",
                    ENV_GEOIP_LOOKUP: "0",
                    ENV_RESOLVE_LOOPBACK_IP: "0",
                }
                with patch.dict(os.environ, env, clear=False):
                    # 1. Unauthenticated -> 401
                    code_unauth, _ = _get_status(f"{url}/api/admin/activity_summary")
                    self.assertEqual(code_unauth, 401)

                    # 2. Authenticate and fetch anonymous aggregate activity summary
                    cookie = login_admin_cookie(url)
                    raw_sum = admin_get(f"{url}/api/admin/activity_summary", cookie).decode("utf-8")
                    self.assertEqual(redact_secrets(raw_sum), raw_sum)
                    summary = json.loads(raw_sum)
                    self.assertTrue(summary["ok"])
                    self.assertTrue(summary["anonymous_aggregate"])
                    self.assertGreaterEqual(summary["activity_counts"]["total"], 1)
                    self.assertEqual(summary["transfer_outcomes"]["uploaded"], 1)
                    self.assertEqual(summary["bytes_summary"]["uploaded"], 16_384)
                    self.assertGreaterEqual(len(summary["daily_buckets"]), 1)

                    # Strict privacy check: ZERO filenames, transfer IDs, or guest identifiers
                    for forbidden in (
                        secret_name,
                        tid,
                        "198.51.100.77",
                        "Linux · Firefox",
                        "Testville",
                        "RegionX",
                        "Neverland",
                    ):
                        self.assertNotIn(forbidden, raw_sum)

                    # 3. Export isolation: zero guest records in diagnostics, dashboard exports, or demo report
                    for path in (
                        "/api/diagnostics?format=json",
                        "/api/diagnostics?format=txt",
                        "/api/dashboard/export?format=json",
                        "/api/dashboard/export?format=csv",
                        "/api/demo/report",
                    ):
                        hdrs = {"Cookie": cookie} if path.startswith(("/api/dashboard", "/api/demo")) else None
                        ecode, ebody = _get_status(f"{url}{path}", headers=hdrs)
                        self.assertEqual(ecode, 200, f"Expected 200 for {path}")
                        etxt = ebody.decode("utf-8")
                        for forbidden in ("198.51.100.77", "Testville", "RegionX", "Neverland"):
                            self.assertNotIn(forbidden, etxt, f"Guest data leaked into {path}")

                    # 4. Separate restricted guest endpoint still returns the restricted record to Admin
                    raw_guest = admin_get(f"{url}/api/admin/guest_activity", cookie).decode("utf-8")
                    self.assertIn("198.51.100.77", raw_guest)
                    self.assertIn("Not anonymous", raw_guest)

                    # 5. Session expiry blocks protected routes while guest workspace remains open
                    now[0] += 8 * 60 * 60 + 5
                    for p in ("/api/admin/activity_summary", "/api/admin/summary", "/api/admin/guest_activity"):
                        exp_code, _ = _get_status(f"{url}{p}", headers={"Cookie": cookie})
                        self.assertEqual(exp_code, 401, f"Expected 401 after expiry on {p}")

                    for guest_p in ("/", "/api/library", "/api/activity", "/api/transfers/queue"):
                        g_code, _ = _get_status(f"{url}{guest_p}")
                        self.assertEqual(g_code, 200, f"Expected guest route {guest_p} to remain open")
            finally:
                server.shutdown()
                server.server_close()

    def test_admin_studio_views_and_secret_hygiene(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        js = (ROOT / "src" / "tams" / "ui_shared.js").read_text(encoding="utf-8")

        for blob in (html, css, js):
            self.assertEqual(redact_secrets(blob), blob)
        self_txt = Path(__file__).read_text(encoding="utf-8")
        self.assertEqual(redact_secrets(self_txt), self_txt)

        # All 9 dedicated Admin Studio destinations
        for view in ("overview", "providers", "visualizer", "scheduler", "experiments", "availability", "diagnostics", "activity", "reports"):
            self.assertIn(f'id="admin-tab-{view}"', html, f"Missing tab for {view}")
            self.assertIn(f'id="adminView{view[0].upper() + view[1:]}"', html, f"Missing panel for {view}")

        # Separate Anonymous Aggregate vs Restricted Identifiable Guest cards
        for marker in (
            'id="wsAdmin" hidden data-design="adaptive"',
            'id="adminActivitySummaryCard"',
            "Anonymous Aggregate",
            'id="adminActivityBucketTable"',
            'id="adminGuestActivityCard"',
            "Restricted · Identifiable · Not Anonymous",
            'id="adminDiagnosticsCard"',
            'id="adminDiagPreviewBox"',
            "function _clearProtectedAdminUi()",
            "function _handleAdminUnauthorized(",
            "async function _adminFetch(",
            "async function loadAdminActivitySummary()",
            "/api/admin/activity_summary",
        ):
            self.assertIn(marker, html, f"Missing HTML marker: {marker}")

        for css_marker in (".admin-scope-pill", ".admin-restricted-card"):
            self.assertIn(css_marker, css, f"Missing CSS marker: {css_marker}")

        for icon in ("visualizer", "scheduler", "availability", "diagnostics"):
            self.assertIn(f"{icon}:", js, f"Missing icon: {icon}")


if __name__ == "__main__":
    unittest.main()
