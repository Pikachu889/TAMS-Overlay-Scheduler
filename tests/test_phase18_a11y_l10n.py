"""Phase 18 tests: locale key parity, secret-free resources, and a11y markup."""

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

from tams.security import redact_secrets
from tams.settings import SettingsStore
from tams.ui_service import TransferService, make_handler


class TestPhase18A11yAndL10n(unittest.TestCase):
    def test_locale_key_parity_and_secret_safety(self) -> None:
        loc_path = ROOT / "src" / "tams" / "locales.json"
        raw_text = loc_path.read_text(encoding="utf-8")
        self.assertEqual(redact_secrets(raw_text), raw_text)

        locales = json.loads(raw_text)
        self.assertIn("en", locales)
        self.assertIn("ur-Latn", locales)
        self.assertEqual(set(locales["en"].keys()), set(locales["ur-Latn"].keys()))
        self.assertGreaterEqual(len(locales["en"]), 30)

    def test_locales_endpoint_and_a11y_markup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            store = SettingsStore(base / "settings.json")
            self.assertEqual(store.load()["locale"], "en")
            self.assertEqual(store.save({"locale": "ur-Latn"})["locale"], "ur-Latn")
            with self.assertRaises(ValueError):
                store.save({"locale": "invalid-xx"})

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"
                data = json.loads(urllib.request.urlopen(f"{url}/api/locales").read().decode("utf-8"))
                self.assertEqual(set(data["en"].keys()), set(data["ur-Latn"].keys()))

                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                shared_js = urllib.request.urlopen(f"{url}/ui_shared.js").read().decode("utf-8")
                for marker in (
                    'class="skip-link"',
                    'id="mainContent"',
                    'id="localeSelect"',
                    'data-i18n="heading_setup"',
                    '<script src="/ui_shared.js"></script>',
                    'aria-live="polite"',
                    'aria-live="assertive"',
                    ":focus-visible",
                ):
                    self.assertIn(marker, html)
                self.assertIn("Intl.NumberFormat", shared_js)
                self.assertIn("Intl.DateTimeFormat", shared_js)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
