"""Phase 50 tests: searchable transfer history, outcome/date filters, redaction, UI wiring."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.activity import ActivityStore, _activity_date_bounds
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url) as resp:
        return json.loads(resp.read().decode("utf-8"))


class TestPhase50TransferHistory(unittest.TestCase):
    def test_date_bounds_helper(self) -> None:
        now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(_activity_date_bounds("today", now=now), ("2026-12-25T00:00:00", None, False))
        self.assertEqual(_activity_date_bounds("7d", now=now), ("2026-12-18T12:00:00", None, False))
        self.assertEqual(_activity_date_bounds("30d", now=now), ("2026-11-25T12:00:00", None, False))
        self.assertEqual(_activity_date_bounds("90d", now=now), ("2026-09-26T12:00:00", None, False))
        self.assertEqual(_activity_date_bounds("older", now=now), (None, "2026-09-26T12:00:00", True))
        self.assertEqual(_activity_date_bounds("unknown", now=now), (None, None, False))

    def test_activity_search_outcome_date_filters_and_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            now = datetime.now(timezone.utc)

            def insert_with_age(
                tid: str, fname: str, et: str, msg: str, days_ago: int, verified: bool = False
            ) -> None:
                ev = service.activity.emit(
                    transfer_id=tid,
                    filename=fname,
                    event_type=et,
                    message=msg,
                    verified=verified,
                )
                assert ev is not None
                ts = (now - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
                with contextlib.closing(sqlite3.connect(service.activity.db_path)) as conn:
                    conn.execute(
                        "UPDATE activity_events SET created_at = ? WHERE event_id = ?",
                        (ts, ev["event_id"]),
                    )
                    conn.commit()

            insert_with_age("tx-1", "report.pdf", "started", "Started report.pdf", 0)
            insert_with_age("tx-1", "report.pdf", "completed", "Verified report.pdf", 0, verified=True)
            fake_hook = "https://discord.com/api/" + "webhooks/111/" + "mysecretvalue"
            insert_with_age(
                "tx-2",
                "backup.zip",
                "failed",
                f"Upload failed: {fake_hook} timeout",
                5,
            )
            insert_with_age("tx-3", "song.wav", "paused", "Paused song.wav", 40)
            insert_with_age("tx-4", "archive.tar", "failed", "Checksum mismatch on chunk 2", 120)

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"

                full = _get_json(f"{url}/api/activity")
                self.assertEqual(full["total_matching"], 5)
                self.assertEqual(full["counts"]["total"], 5)
                self.assertEqual(full["counts"]["completed"], 1)
                self.assertEqual(full["counts"]["failed"], 2)
                self.assertEqual(full["counts"]["paused"], 1)
                self.assertEqual(full["counts"]["started"], 1)

                # Search across filename, message, and transfer_id
                by_file = _get_json(f"{url}/api/activity?search=REPORT")
                self.assertEqual(by_file["total_matching"], 2)
                by_err = _get_json(f"{url}/api/activity?search=checksum")
                self.assertEqual([e["transfer_id"] for e in by_err["events"]], ["tx-4"])
                by_tid = _get_json(f"{url}/api/activity?search=tx-3")
                self.assertEqual([e["transfer_id"] for e in by_tid["events"]], ["tx-3"])

                # Secret redacted in returned error message
                self.assertNotIn("mysecretvalue", json.dumps(full))

                # Outcome filters (single, alias 'errors', 'outcomes')
                only_err = _get_json(f"{url}/api/activity?event_type=errors")
                self.assertEqual(sorted(e["transfer_id"] for e in only_err["events"]), ["tx-2", "tx-4"])
                only_out = _get_json(f"{url}/api/activity?event_type=outcomes")
                self.assertEqual(only_out["total_matching"], 3)
                only_ok = _get_json(f"{url}/api/activity?event_type=completed")
                self.assertEqual([e["transfer_id"] for e in only_ok["events"]], ["tx-1"])

                # Date range + combined filters
                today = _get_json(f"{url}/api/activity?date_range=today")
                self.assertEqual(today["total_matching"], 2)
                week_fail = _get_json(f"{url}/api/activity?date_range=7d&event_type=failed")
                self.assertEqual([e["transfer_id"] for e in week_fail["events"]], ["tx-2"])
                older = _get_json(f"{url}/api/activity?date_range=older")
                self.assertEqual([e["transfer_id"] for e in older["events"]], ["tx-4"])

                # Invalid limit degrades safely
                inv = _get_json(f"{url}/api/activity?limit=abc")
                self.assertEqual(inv["total_matching"], 5)
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_history_wiring_xss_safety_and_no_secrets(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        self.assertEqual(redact_secrets(html), html)
        self.assertEqual(redact_secrets(css), css)

        for token in (
            'id="actKpiTotal"',
            'id="actKpiCompleted"',
            'id="actKpiFailed"',
            'id="actKpiPaused"',
            'id="actSearch"',
            'id="actOutcome"',
            'id="actDateRange"',
            'id="actFilterTid"',
            'id="btnClearActFilters"',
            'id="actResultNote"',
            "function debouncedLoadActivity()",
            "function clearActivityFilters()",
            "function openActivityInLibrary(",
            "formatActionableError(ev.message",
            "const safeMsg = _escHtml(ev.message",
        ):
            self.assertIn(token, html, msg=f"missing {token}")

        self.assertIn(".act-filter-bar", css)
        self.assertIn(".act-error-box", css)


if __name__ == "__main__":
    unittest.main()
