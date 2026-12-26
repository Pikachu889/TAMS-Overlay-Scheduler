"""Phase 31 tests: SSE latency (<250ms), idle termination, adaptive fallback, indeterminate bar."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.ui_service import TransferService, make_handler


class TestPhase31LiveProgress(unittest.TestCase):
    def test_sse_stream_latency_and_adaptive_ui_markup(self) -> None:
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
                # Measure SSE first-event latency when idle (must be well below 250ms and auto-close cleanly)
                t0 = time.perf_counter()
                with urllib.request.urlopen(f"{url}/api/progress/stream", timeout=5) as resp:
                    self.assertEqual(resp.headers.get("Content-Type"), "text/event-stream; charset=utf-8")
                    first_line = resp.readline().decode("utf-8").strip()
                    first_latency_ms = (time.perf_counter() - t0) * 1000.0
                    rest = resp.read().decode("utf-8")
                self.assertTrue(first_line.startswith("data: "))
                payload = json.loads(first_line[6:])
                self.assertFalse(payload["active"])
                self.assertLess(first_latency_ms, 250.0)
                print(f"[PHASE31] SSE first-event latency={first_latency_ms:.1f}ms (target <250ms), idle stream closed cleanly")

                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                for marker in (
                    'id="progBar"',
                    'role="progressbar"',
                    "indeterminate",
                    "EventSource('/api/progress/stream')",
                    "requestAnimationFrame",
                    "_pollInFlight",
                    "isActive ? 250 : 2500",
                    "visibilitychange",
                ):
                    self.assertIn(marker, html)
                self.assertNotIn("setInterval(refresh, 1000)", html)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
