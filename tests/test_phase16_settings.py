"""Phase 16 tests: versioned settings, persistence, validation, provider choices, reset."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.settings import (
    SETTINGS_SCHEMA_VERSION,
    SettingsStore,
    default_settings,
    provider_chunk_choices,
)
from tams.ui_service import TransferService, make_handler


class TestPhase16Settings(unittest.TestCase):
    def test_defaults_persistence_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tams_settings.json"
            store = SettingsStore(path)
            self.assertEqual(store.load(), default_settings())
            self.assertEqual(store.load()["schema_version"], SETTINGS_SCHEMA_VERSION)

            saved = store.save(
                {
                    "default_scheduler": "rr",
                    "preferred_chunk_size_bytes": 1_048_576,
                    "theme": "light",
                    "output_dir": "C:\\Users\\demo\\TAMS-Out",
                }
            )
            self.assertEqual(saved["default_scheduler"], "rr")

            # Simulate restart by instantiating a fresh store on the same file
            reloaded = SettingsStore(path).load()
            self.assertEqual(reloaded, saved)

            # Reset restores documented defaults
            reset_vals = store.reset()
            self.assertEqual(reset_vals, default_settings())
            self.assertEqual(SettingsStore(path).load(), default_settings())

    def test_invalid_values_rejected_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tams_settings.json"
            store = SettingsStore(path)
            valid = store.save(
                {
                    "default_scheduler": "tams",
                    "preferred_chunk_size_bytes": 4_194_304,
                    "theme": "dark",
                    "output_dir": "",
                }
            )

            for bad in (
                {"default_scheduler": "random"},
                {"theme": "neon"},
                {"preferred_chunk_size_bytes": 0},
                {"preferred_chunk_size_bytes": 9_000_000},  # exceeds Discord 8 MiB
                {"output_dir": "../escape"},
                {"bot_token": "should-never-be-saved"},
            ):
                with self.assertRaises(ValueError):
                    store.save(bad, destinations=["discord:tams-test-1"])

            # Previously saved valid state must remain intact
            self.assertEqual(store.load(), valid)

    def test_provider_aware_choices(self) -> None:
        discord_only = provider_chunk_choices(["discord:tams-test-1"])
        self.assertEqual(discord_only["max_chunk_bytes"], 8 * 1024 * 1024)
        self.assertTrue(all(c["bytes"] <= 8 * 1024 * 1024 for c in discord_only["chunk_sizes"]))

        r2_only = provider_chunk_choices(["r2:tams-r2-1"])
        self.assertEqual(r2_only["max_chunk_bytes"], 16 * 1024 * 1024)

    def test_settings_http_endpoints(self) -> None:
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
                cur = json.loads(urllib.request.urlopen(f"{url}/api/settings?destinations=discord:tams-test-1").read().decode())
                self.assertEqual(cur["choices"]["max_chunk_bytes"], 8 * 1024 * 1024)

                req_save = urllib.request.Request(
                    f"{url}/api/settings",
                    data=json.dumps({
                        "default_scheduler": "rr",
                        "preferred_chunk_size_bytes": 1_048_576,
                        "theme": "light",
                        "output_dir": "",
                        "destinations": ["discord:tams-test-1"],
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                saved = json.loads(urllib.request.urlopen(req_save).read().decode())
                self.assertTrue(saved["ok"])
                self.assertEqual(saved["settings"]["theme"], "light")

                req_bad = urllib.request.Request(
                    f"{url}/api/settings",
                    data=json.dumps({"output_dir": "../../etc"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req_bad)
                self.assertEqual(ctx.exception.code, 400)

                req_reset = urllib.request.Request(
                    f"{url}/api/settings/reset",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                rst = json.loads(urllib.request.urlopen(req_reset).read().decode())
                self.assertTrue(rst["ok"])
                self.assertEqual(rst["settings"], default_settings())
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
