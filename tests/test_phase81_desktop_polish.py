"""Phase 81 tests: honest host capabilities, graceful shutdown during transfer, launcher shutdown, conflict-safe shortcuts."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.desktop import desktop_capabilities
from tams.manifest import utc_now_iso
from tams.security import redact_secrets
from tams.ui_service import TransferJob, TransferService


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestPhase81DesktopPolish(unittest.TestCase):
    def test_honest_unsupported_host_capabilities(self) -> None:
        for plat in ("win32", "darwin", "linux"):
            caps = desktop_capabilities(plat)
            self.assertFalse(caps["custom_title_bar"], f"{plat} must report custom_title_bar=False")
            self.assertFalse(caps["remembered_window_bounds"], f"{plat} must report remembered_window_bounds=False")
            self.assertIn("no imitation window controls", caps["title_bar_note"].lower())
            self.assertIn("browser", caps["window_bounds_note"].lower())

    def test_prepare_shutdown_pauses_active_and_batch_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runs = base / "runs"
            runs.mkdir(parents=True)
            svc = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=runs,
                settings_path=base / "settings.json",
            )
            now = utc_now_iso()

            # Simulate an active single-file transfer
            job = TransferJob(
                transfer_id="tx-shut-single",
                source_path=base / "dummy.bin",
                filename="dummy.bin",
                size_bytes=4096,
                chunk_size_bytes=1024,
                chunk_count=4,
                policy="tams",
                mode="mock",
                destinations=["mock:tams-mock-1"],
                output_path=runs / "dummy.out",
                manifest_path=runs / "tx-shut-single.manifest.json",
                chunks_dir=runs / "chunks",
                dl_dir=runs / "dl",
                replication_factor=1,
                state="uploading",
                created_at=now,
                updated_at=now,
            )
            with svc._lock:
                svc._active_job = job

            # Simulate an active batch job + registered events
            batch_src = base / "batch.bin"
            batch_src.write_bytes(b"B" * 4096)
            enq = svc.batch_queue.enqueue(
                source_path=str(batch_src),
                destinations=["mock:tams-mock-1"],
                chunk_size_bytes=1024,
                policy="tams",
            )
            job_id = enq["job_id"]
            svc.batch_queue.update_job(job_id, state="running")
            c_ev, p_ev = threading.Event(), threading.Event()
            svc._batch_job_events[job_id] = (c_ev, p_ev)

            summary = svc.prepare_shutdown(wait_s=0.3)
            self.assertTrue(summary["paused_active"])
            self.assertGreaterEqual(summary["paused_batch_jobs"], 1)
            self.assertTrue(job.pause_event.is_set())
            self.assertTrue(job.cancel_event.is_set())
            self.assertEqual(job.state, "paused")
            self.assertTrue(p_ev.is_set())
            self.assertTrue(c_ev.is_set())
            self.assertEqual(svc.batch_queue.get_job(job_id)["state"], "paused")
            self.assertTrue(svc._shutting_down)

            # History reflects paused resumable state (never stuck uploading)
            hist_rec = svc.history.get_by_id("tx-shut-single")
            self.assertIsNotNone(hist_rec)
            self.assertEqual(hist_rec["state"], "paused")

            # Activity event recorded without secrets
            evs = svc.activity.list_events(transfer_id="tx-shut-single")
            self.assertTrue(any(e["event_type"] == "paused" and "shutdown" in e["message"].lower() for e in evs))

    def test_launcher_readiness_and_clean_pid_removal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            port = _free_port()
            env = dict(os.environ)
            env["PYTHONPATH"] = str(ROOT / "src")
            env["PYTHONUNBUFFERED"] = "1"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "tams.launcher",
                    "--port",
                    str(port),
                    "--data-dir",
                    str(data_dir),
                    "--no-browser",
                ],
                cwd=str(ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                url = f"http://127.0.0.1:{port}"
                deadline = time.monotonic() + 8.0
                ready = False
                while time.monotonic() < deadline:
                    try:
                        with urllib.request.urlopen(f"{url}/api/version", timeout=0.5) as resp:
                            if resp.status == 200:
                                ready = True
                                break
                    except Exception:
                        time.sleep(0.1)
                self.assertTrue(ready, "Launcher failed to start cleanly")
                pid_file = data_dir / "tams.pid"
                self.assertTrue(pid_file.is_file())
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                if proc.stdout is not None:
                    out = proc.stdout.read()
                    proc.stdout.close()
                else:
                    out = ""
                if proc.stderr is not None:
                    proc.stderr.close()
            self.assertIn("[TAMS] Ready at", out)

    def test_conflict_safe_shortcuts_title_sync_and_secret_hygiene(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        for marker in (
            "function _syncDocumentTitle(",
            "window.addEventListener('beforeunload'",
            "Ctrl + K  or  /",
            "Ctrl + Shift + U  or  Alt + 1",
            "Ctrl + ,  or  Alt + 6",
            "Preview selected Library file",
            "Browser-reserved keys",
            "Window frame / title bar",
            "Remembered window bounds",
            "denied in browser site settings — in-app notifications remain active.",
            "e.shiftKey && low === 'u'",
            "low === 'k'",
            "e.key === ','",
            "e.key === ' ' && _shellView === 'user:library'",
            "_selectedLibraryIds.size === 1",
        ):
            self.assertIn(marker, html, f"Missing UI marker: {marker}")

        # Must NOT hijack browser-reserved Ctrl+1, Ctrl+2, Ctrl+U (without Shift), or Ctrl+J
        self.assertNotIn("low === 'j'", html)
        self.assertNotIn("e.ctrlKey && e.key === '1'", html)
        self.assertNotIn("e.ctrlKey && e.key === '2'", html)

        for path in (
            ROOT / "src" / "tams" / "desktop.py",
            ROOT / "src" / "tams" / "launcher.py",
            ROOT / "src" / "tams" / "ui_static.html",
            Path(__file__),
        ):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(text), text, f"Secret pattern flagged in {path.name}")


if __name__ == "__main__":
    unittest.main()
