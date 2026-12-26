"""Phase 48 tests: Library search and multi-criteria filters (type, date, size, status)."""

from __future__ import annotations

import json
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

from tams.security import redact_secrets
from tams.ui_service import TransferService, _date_range_bounds, make_handler


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url) as resp:
        return json.loads(resp.read().decode("utf-8"))


class TestPhase48SearchFilters(unittest.TestCase):
    def test_date_range_bounds_helper(self) -> None:
        now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(_date_range_bounds("today", now=now), ("2026-12-25T00:00:00", None, False))
        self.assertEqual(_date_range_bounds("7d", now=now), ("2026-12-18T12:00:00", None, False))
        self.assertEqual(_date_range_bounds("30d", now=now), ("2026-11-25T12:00:00", None, False))
        self.assertEqual(_date_range_bounds("90d", now=now), ("2026-09-26T12:00:00", None, False))
        self.assertEqual(_date_range_bounds("older", now=now), (None, "2026-09-26T12:00:00", True))
        self.assertEqual(
            _date_range_bounds("", "2026-11-01", "2026-11-30", now=now),
            ("2026-11-01T00:00:00", "2026-11-30T23:59:59", False),
        )
        # Invalid dates degrade cleanly to None
        self.assertEqual(_date_range_bounds("bogus", "not-a-date", "2026-99-99", now=now), (None, None, False))

    def test_search_and_multi_criteria_filters_via_http(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
            )
            now = datetime.now(timezone.utc)

            def iso(days_ago: int, frac: bool = False) -> str:
                dt = now - timedelta(days=days_ago)
                fmt = "%Y-%m-%dT%H:%M:%S.%fZ" if frac else "%Y-%m-%dT%H:%M:%SZ"
                return dt.strftime(fmt)

            col = service.history.create_collection("Media")

            fixtures = [
                ("tx-img", "vacation_photo.png", 500_000, "verified", 0, col["collection_id"], "trip", False),
                ("tx-pdf", "network_report.pdf", 2_000_000, "uploaded", 3, None, "school", True),
                ("tx-txt", "notes.md", 12_000, "verified", 12, None, "school", False),
                ("tx-aud", "soundtrack.wav", 60_000_000, "verified", 40, col["collection_id"], "music", True),
                ("tx-vid", "lecture_clip.mp4", 600_000_000, "uploaded", 75, None, "school", False),
                ("tx-arc", "backup_2025.zip", 10_000_000, "failed", 120, None, "ops", False),
                ("tx-oth", "raw_dump.xyz", 100, "uploaded", 150, None, "", False),
            ]
            for tid, fname, size, state, days_ago, cid, cat, frac in fixtures:
                ts = iso(days_ago, frac=frac)
                service.history.upsert(
                    {
                        "transfer_id": tid,
                        "filename": fname,
                        "size_bytes": size,
                        "chunk_size_bytes": 1024,
                        "chunk_count": 1,
                        "policy": "tams",
                        "mode": "mock",
                        "state": state,
                        "bytes_uploaded": size,
                        "bytes_downloaded": size if state == "verified" else 0,
                        "bytes_verified": size if state == "verified" else 0,
                        "whole_file_sha256": "a" * 64,
                        "output_path": None,
                        "manifest_path": None,
                        "error": None,
                        "category": cat,
                        "created_at": ts,
                        "updated_at": ts,
                    }
                )
                if cid:
                    service.history.set_collection(tid, cid)

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"

                def ids(query: str = "") -> list[str]:
                    res = _get_json(f"{url}/api/library{query}")
                    self.assertEqual(res["total_matching"], len(res["transfers"]))
                    return sorted(x["transfer_id"] for x in res["transfers"])

                # All records
                self.assertEqual(len(ids()), 7)

                # Filename search
                self.assertEqual(ids("?search=PHOTO"), ["tx-img"])
                self.assertEqual(ids("?search=report"), ["tx-pdf"])

                # File type filters
                self.assertEqual(ids("?file_type=image"), ["tx-img"])
                self.assertEqual(ids("?file_type=pdf"), ["tx-pdf"])
                self.assertEqual(ids("?file_type=text"), ["tx-txt"])
                self.assertEqual(ids("?file_type=audio"), ["tx-aud"])
                self.assertEqual(ids("?file_type=video"), ["tx-vid"])
                self.assertEqual(ids("?file_type=archive"), ["tx-arc"])
                self.assertEqual(ids("?file_type=other"), ["tx-oth"])

                # Size presets + explicit min/max
                self.assertEqual(ids("?size_range=small"), ["tx-img", "tx-oth", "tx-txt"])
                self.assertEqual(ids("?size_range=medium"), ["tx-arc", "tx-pdf"])
                self.assertEqual(ids("?size_range=large"), ["tx-aud"])
                self.assertEqual(ids("?size_range=xlarge"), ["tx-vid"])
                self.assertEqual(ids("?min_size=10000000&max_size=60000000"), ["tx-arc", "tx-aud"])

                # Date presets + explicit date_from/date_to
                self.assertEqual(ids("?date_range=today"), ["tx-img"])
                self.assertEqual(ids("?date_range=7d"), ["tx-img", "tx-pdf"])
                self.assertEqual(ids("?date_range=30d"), ["tx-img", "tx-pdf", "tx-txt"])
                self.assertEqual(ids("?date_range=90d"), ["tx-aud", "tx-img", "tx-pdf", "tx-txt", "tx-vid"])
                self.assertEqual(ids("?date_range=older"), ["tx-arc", "tx-oth"])
                day_40 = (now - timedelta(days=40)).strftime("%Y-%m-%d")
                self.assertEqual(ids(f"?date_from={day_40}&date_to={day_40}"), ["tx-aud"])

                # Status + combined multi-criteria filter + collection
                self.assertEqual(ids("?state=failed"), ["tx-arc"])
                self.assertEqual(
                    ids(f"?file_type=audio&size_range=large&date_range=90d&state=verified&collection_id={col['collection_id']}"),
                    ["tx-aud"],
                )
                self.assertEqual(ids("?file_type=audio&state=uploaded"), [])

                # Invalid query values degrade cleanly with 200 (no 500 crash)
                self.assertEqual(len(ids("?date_from=bad&date_to=bad&min_size=abc&max_size=-5")), 7)
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_search_filter_wiring_and_no_secrets(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        self.assertEqual(redact_secrets(html), html)
        self.assertEqual(redact_secrets(css), css)

        for token in (
            'id="libSearch"',
            'id="libFileType"',
            'id="libState"',
            'id="libDateRange"',
            'id="libSizeRange"',
            'id="libCategory"',
            'id="libSort"',
            'id="btnClearLibFilters"',
            'id="libActiveFilters"',
            "function debouncedLoadLibrary()",
            "function renderActiveFilterChips(",
            "function removeSingleFilter(",
            "file_type=",
            "date_range=",
            "size_range=",
        ):
            self.assertIn(token, html, msg=f"missing {token}")

        self.assertIn(".filter-bar-secondary", css)
        self.assertIn(".active-filters-bar", css)
        self.assertIn(".filter-chip", css)


if __name__ == "__main__":
    unittest.main()
