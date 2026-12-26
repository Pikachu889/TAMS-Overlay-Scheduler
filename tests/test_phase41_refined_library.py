"""Phase 41 tests: refined file library (favorites, recents, list/grid view persistence, plain-language UI)."""

from __future__ import annotations

import json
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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.security import redact_secrets
from tams.settings import SettingsStore, default_settings
from tams.ui_service import HistoryStore, TransferService, make_handler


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


class TestPhase41RefinedLibrary(unittest.TestCase):
    def test_nondestructive_favorite_migration_and_upsert_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # Create a pre-Phase-41 transfers table without is_favorite
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE transfers (
                    transfer_id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    chunk_size_bytes INTEGER NOT NULL,
                    chunk_count INTEGER NOT NULL,
                    policy TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    state TEXT NOT NULL,
                    bytes_uploaded INTEGER NOT NULL DEFAULT 0,
                    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
                    bytes_verified INTEGER NOT NULL DEFAULT 0,
                    whole_file_sha256 TEXT,
                    output_path TEXT,
                    manifest_path TEXT,
                    error TEXT,
                    category TEXT NOT NULL DEFAULT '',
                    availability_state TEXT NOT NULL DEFAULT 'unknown',
                    last_retrieved_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                INSERT INTO transfers (
                    transfer_id, filename, size_bytes, chunk_size_bytes, chunk_count,
                    policy, mode, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "tx-legacy1",
                    "old_report.pdf",
                    1024,
                    1024,
                    1,
                    "tams",
                    "mock",
                    "uploaded",
                    "2026-01-01T00:00:00Z",
                    "2026-01-01T00:00:00Z",
                ),
            )
            conn.commit()
            conn.close()

            store = HistoryStore(db_path)
            rec = store.get_by_id("tx-legacy1")
            self.assertIsNotNone(rec)
            self.assertEqual(rec["filename"], "old_report.pdf")
            self.assertEqual(rec["is_favorite"], 0)

            self.assertTrue(store.set_favorite("tx-legacy1", True))
            self.assertEqual(store.get_by_id("tx-legacy1")["is_favorite"], 1)

            # Subsequent upsert (e.g., transfer state update) MUST preserve is_favorite=1
            store.upsert(
                {
                    "transfer_id": "tx-legacy1",
                    "filename": "old_report.pdf",
                    "size_bytes": 1024,
                    "chunk_size_bytes": 1024,
                    "chunk_count": 1,
                    "policy": "tams",
                    "mode": "mock",
                    "state": "verified",
                    "bytes_uploaded": 1024,
                    "bytes_downloaded": 1024,
                    "bytes_verified": 1024,
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-02T00:00:00Z",
                }
            )
            after = store.get_by_id("tx-legacy1")
            self.assertEqual(after["state"], "verified")
            self.assertEqual(after["is_favorite"], 1)

    def test_favorites_recent_sort_view_persistence_and_ui_markup(self) -> None:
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

                # Seed two local mock files and upload both
                p_alpha = base / "alpha_notes.txt"
                p_zeta = base / "zeta_photo.png"
                p_alpha.write_bytes(b"A" * 32_768)
                p_zeta.write_bytes(b"Z" * 65_536)

                _, s1 = _post_json(
                    f"{url}/api/start",
                    {
                        "source_path": str(p_alpha),
                        "destinations": ["mock:tams-mock-1"],
                        "chunk_size_bytes": 65_536,
                    },
                )
                tid1 = s1["transfer_id"]
                for _ in range(50):
                    if service.history.get_by_id(tid1)["state"] == "uploaded":
                        break
                    time.sleep(0.03)

                _, s2 = _post_json(
                    f"{url}/api/start",
                    {
                        "source_path": str(p_zeta),
                        "destinations": ["mock:tams-mock-1"],
                        "chunk_size_bytes": 65_536,
                    },
                )
                tid2 = s2["transfer_id"]
                for _ in range(50):
                    if service.history.get_by_id(tid2)["state"] == "uploaded":
                        break
                    time.sleep(0.03)

                # Download alpha so it has a local copy and newer last_retrieved_at
                code_dl, dl_res = _post_json(f"{url}/api/library/download", {"transfer_id": tid1})
                self.assertEqual(code_dl, 200)
                self.assertTrue(dl_res["verified"])

                # Favorite zeta only
                code_fav, fav_res = _post_json(
                    f"{url}/api/library/favorite",
                    {"transfer_id": tid2, "favorite": True},
                )
                self.assertEqual(code_fav, 200)
                self.assertTrue(fav_res["is_favorite"])

                # Missing transfer returns 404
                code_404, _ = _post_json(
                    f"{url}/api/library/favorite",
                    {"transfer_id": "tx-missing", "favorite": True},
                )
                self.assertEqual(code_404, 404)

                # Favorites filter returns only zeta
                favs = json.loads(urllib.request.urlopen(f"{url}/api/library?favorites=1").read().decode())
                self.assertEqual([x["transfer_id"] for x in favs["transfers"]], [tid2])
                self.assertTrue(favs["transfers"][0]["is_favorite"])
                self.assertEqual(favs["transfers"][0]["availability_label"], "Stored remotely")

                # Recent filter orders alpha (just downloaded) before zeta
                recent = json.loads(urllib.request.urlopen(f"{url}/api/library?recent=1").read().decode())
                self.assertEqual(recent["transfers"][0]["transfer_id"], tid1)
                self.assertEqual(recent["transfers"][0]["availability_label"], "Ready locally")

                # Sort name_desc orders Z -> A
                desc = json.loads(urllib.request.urlopen(f"{url}/api/library?sort=name_desc").read().decode())
                self.assertEqual([x["filename"] for x in desc["transfers"]], ["zeta_photo.png", "alpha_notes.txt"])

                # Preferred Library view persists across restart without clobbering other settings
                _post_json(
                    f"{url}/api/settings",
                    {
                        "default_scheduler": "rr",
                        "preferred_chunk_size_bytes": 1_048_576,
                        "theme": "light",
                        "output_dir": "",
                    },
                )
                code_v, v_res = _post_json(f"{url}/api/library/view", {"library_view": "grid"})
                self.assertEqual(code_v, 200)
                self.assertEqual(v_res["library_view"], "grid")

                reloaded = SettingsStore(base / "settings.json").load()
                self.assertEqual(reloaded["library_view"], "grid")
                self.assertEqual(reloaded["theme"], "light")
                self.assertEqual(reloaded["default_scheduler"], "rr")

                # Invalid view rejected
                code_bad, _ = _post_json(f"{url}/api/library/view", {"library_view": "cards"})
                self.assertEqual(code_bad, 400)

                # Reset restores documented default 'list'
                code_rst, rst = _post_json(f"{url}/api/settings/reset", {})
                self.assertEqual(code_rst, 200)
                self.assertEqual(rst["settings"], default_settings())
                self.assertEqual(rst["settings"]["library_view"], "list")

                # UI markup & secret safety checks
                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                css = urllib.request.urlopen(f"{url}/ui_theme.css").read().decode("utf-8")
                js = urllib.request.urlopen(f"{url}/ui_shared.js").read().decode("utf-8")
                self.assertEqual(redact_secrets(html), html)
                self.assertEqual(redact_secrets(css), css)
                self.assertEqual(redact_secrets(js), js)

                for marker in (
                    "libViewList",
                    "libViewGrid",
                    "libGrid",
                    "ctx-menu",
                    "toggleFavorite",
                    "setLibraryView",
                    "setLibraryQuickFilter",
                    "Technical details",
                    "renderAvailabilityIndicator",
                ):
                    self.assertIn(marker, html)
                self.assertIn("renderAvailabilityIndicator", js)
                self.assertIn(".lib-grid", css)
                self.assertIn(".ctx-popover", css)

                # Default everyday list header must hide technical ID / Refs columns
                thead_slice = html[html.index('<table id="histTable">') : html.index("</table>")]
                self.assertNotIn("<th>ID</th>", thead_slice)
                self.assertNotIn("<th>Refs</th>", thead_slice)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
