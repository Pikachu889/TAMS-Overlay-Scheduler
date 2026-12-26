"""Phase 17 tests: event schema, deduplication, verification gating, settings toggle."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.activity import ACTIVITY_SCHEMA_VERSION, ActivityStore
from tams.settings import SettingsStore
from tams.ui_service import TransferService, make_handler


class TestPhase17Activity(unittest.TestCase):
    def test_emit_dedup_completion_gating_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ActivityStore(Path(tmp) / "act.db")

            ev1 = store.emit(
                transfer_id="tx-1",
                filename="doc.pdf",
                event_type="started",
                message="Started doc.pdf",
            )
            self.assertIsNotNone(ev1)
            assert ev1 is not None
            self.assertEqual(ev1["schema_version"], ACTIVITY_SCHEMA_VERSION)

            # Duplicate event with same dedup_key is ignored
            dup = store.emit(
                transfer_id="tx-1",
                filename="doc.pdf",
                event_type="started",
                message="Started again",
            )
            self.assertIsNone(dup)

            # Completion without verified=True is strictly rejected
            with self.assertRaises(ValueError):
                store.emit(
                    transfer_id="tx-1",
                    filename="doc.pdf",
                    event_type="completed",
                    message="Premature completion",
                    verified=False,
                )

            # Verified completion succeeds
            done = store.emit(
                transfer_id="tx-1",
                filename="doc.pdf",
                event_type="completed",
                message="Verified doc.pdf",
                verified=True,
            )
            self.assertIsNotNone(done)
            assert done is not None
            self.assertTrue(done["verified"])

            # Secret redaction in failure message
            fail = store.emit(
                transfer_id="tx-2",
                filename="x.bin",
                event_type="failed",
                message="Webhook https://discord.com/api/webhooks/123456/supersecret failed",
            )
            self.assertIsNotNone(fail)
            assert fail is not None
            self.assertNotIn("supersecret", fail["message"])

            self.assertEqual(len(store.list_events(transfer_id="tx-1")), 2)
            self.assertEqual(len(store.list_events()), 3)

    def test_activity_endpoint_and_desktop_notification_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            service.activity.emit(
                transfer_id="tx-a",
                filename="song.wav",
                event_type="started",
                message="Started song.wav",
            )
            service.activity.emit(
                transfer_id="tx-b",
                filename="pic.png",
                event_type="paused",
                message="Paused pic.png",
            )

            # Default desktop_notifications is False; can toggle cleanly
            s_store = SettingsStore(base / "settings.json")
            self.assertFalse(s_store.load()["desktop_notifications"])
            s_store.save({"desktop_notifications": True})
            self.assertTrue(SettingsStore(base / "settings.json").load()["desktop_notifications"])

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"
                all_ev = json.loads(urllib.request.urlopen(f"{url}/api/activity").read().decode())
                self.assertEqual(len(all_ev["events"]), 2)

                only_a = json.loads(urllib.request.urlopen(f"{url}/api/activity?transfer_id=tx-a").read().decode())
                self.assertEqual(len(only_a["events"]), 1)
                self.assertEqual(only_a["events"][0]["transfer_id"], "tx-a")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
