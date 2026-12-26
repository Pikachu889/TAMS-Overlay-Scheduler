"""Desktop packaging and clean-install E2E verification tests."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from build_windows_package import BUNDLE_NAME, build_windows_package
from tams import APP_NAME, __version__


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(url: str, timeout_s: float = 8.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/api/version", timeout=0.5) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception:
            time.sleep(0.1)
    raise AssertionError(f"Packaged launcher did not become ready at {url}")


def _stop_proc(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    if proc.stderr is not None:
        proc.stderr.close()


class TestDesktopPackaging(unittest.TestCase):
    def test_build_zip_clean_install_restart_and_retrieve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            tmp_dist = base / "dist"
            clean_root = base / "clean"
            clean_data = base / "userdata"
            clean_root.mkdir(parents=True)
            clean_data.mkdir(parents=True)

            bundle_dir, zip_path, count = build_windows_package(out_dir=tmp_dist)
            self.assertTrue(bundle_dir.is_dir())
            self.assertTrue(zip_path.is_file())
            self.assertGreater(count, 10)

            # Extract into a brand-new clean directory
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(clean_root)
            app_dir = clean_root / BUNDLE_NAME

            # 1. Required files present, forbidden files absent
            for rel in (
                "VERSION.txt",
                "Launch-TAMS.bat",
                "Launch-TAMS.ps1",
                "Stop-TAMS.bat",
                "INSTALL.md",
                "RELEASE_NOTES.md",
                "SHA256SUMS.txt",
                "requirements-lock.txt",
                "config.example.json",
                "src/tams/launcher.py",
                "src/tams/ui_service.py",
                "src/tams/ui_static.html",
                "src/tams/ui_theme.css",
                "src/tams/ui_shared.js",
                "src/tams/locales.json",
            ):
                self.assertTrue((app_dir / rel).is_file(), f"Missing packaged file: {rel}")

            for forbidden in ("config.json", ".env", "tams_settings.json", "tams_ui_history.db"):
                self.assertFalse((app_dir / forbidden).exists(), f"Forbidden file leaked: {forbidden}")
            self.assertEqual(list(app_dir.rglob("__pycache__")), [])

            # 2. Verify SHA256SUMS.txt matches every listed file
            sums_lines = [ln.strip() for ln in (app_dir / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertGreaterEqual(len(sums_lines), 10)
            for ln in sums_lines:
                expected_hex, rel_path = ln.split("  ", 1)
                actual_hex = hashlib.sha256((app_dir / rel_path).read_bytes()).hexdigest()
                self.assertEqual(actual_hex, expected_hex, f"Checksum mismatch for {rel_path}")

            env = dict(os.environ)
            env["PYTHONPATH"] = str(app_dir / "src")
            env["PYTHONUNBUFFERED"] = "1"

            # 3. Verify --version flag from extracted bundle
            ver = subprocess.run(
                [sys.executable, "-m", "tams.launcher", "--version"],
                cwd=str(app_dir),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(ver.stdout.strip(), f"{APP_NAME} {__version__}")

            # 4. Launch Process #1: configure settings + upload simulated file
            port1 = _free_port()
            url1 = f"http://127.0.0.1:{port1}"
            p1 = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "tams.launcher",
                    "--port",
                    str(port1),
                    "--data-dir",
                    str(clean_data),
                    "--no-browser",
                ],
                cwd=str(app_dir),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            try:
                v_info = _wait_ready(url1)
                self.assertEqual(v_info["version"], __version__)
                self.assertTrue((clean_data / "tams.pid").is_file())

                # Assets serve cleanly
                html = urllib.request.urlopen(f"{url1}/").read().decode("utf-8")
                self.assertIn("appVersion", html)
                self.assertEqual(urllib.request.urlopen(f"{url1}/ui_theme.css").status, 200)
                self.assertEqual(urllib.request.urlopen(f"{url1}/ui_shared.js").status, 200)

                # Save custom settings
                req_set = urllib.request.Request(
                    f"{url1}/api/settings",
                    data=json.dumps({"theme": "light", "default_scheduler": "rr"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                self.assertTrue(json.loads(urllib.request.urlopen(req_set).read().decode("utf-8"))["ok"])

                # Stage & upload a 256 KiB sample file using mock destinations
                req_stage = urllib.request.Request(
                    f"{url1}/api/upload_file",
                    data=json.dumps({"filename": "clean_install_demo.bin", "size_bytes": 262_144}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                staged = json.loads(urllib.request.urlopen(req_stage).read().decode("utf-8"))
                self.assertTrue(staged["ok"])
                expected_sha = hashlib.sha256(Path(staged["source_path"]).read_bytes()).hexdigest()

                req_start = urllib.request.Request(
                    f"{url1}/api/start",
                    data=json.dumps({
                        "source_path": staged["source_path"],
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                        "policy": "tams",
                        "chunk_size_bytes": 131_072,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                started = json.loads(urllib.request.urlopen(req_start).read().decode("utf-8"))
                self.assertTrue(started["ok"])
                tid = started["transfer_id"]

                status: dict = {}
                for _ in range(80):
                    status = json.loads(urllib.request.urlopen(f"{url1}/api/status").read().decode("utf-8"))
                    if status.get("state") in ("uploaded", "verified", "failed"):
                        break
                    time.sleep(0.05)
                self.assertEqual(status["state"], "uploaded")
                self.assertEqual(status["bytes_downloaded"], 0)
            finally:
                _stop_proc(p1)

            # 5. Restart Process #2 against the SAME clean_data directory
            port2 = _free_port()
            url2 = f"http://127.0.0.1:{port2}"
            p2 = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "tams.launcher",
                    "--port",
                    str(port2),
                    "--data-dir",
                    str(clean_data),
                    "--no-browser",
                ],
                cwd=str(app_dir),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            try:
                _wait_ready(url2)

                # Settings persisted across restart
                s_after = json.loads(urllib.request.urlopen(f"{url2}/api/settings").read().decode("utf-8"))["settings"]
                self.assertEqual(s_after["theme"], "light")
                self.assertEqual(s_after["default_scheduler"], "rr")

                # Catalog entry persisted across restart
                lib = json.loads(urllib.request.urlopen(f"{url2}/api/library").read().decode("utf-8"))["transfers"]
                match = [x for x in lib if x["transfer_id"] == tid]
                self.assertEqual(len(match), 1)
                self.assertEqual(match[0]["state"], "uploaded")

                # On-demand retrieval after restart succeeds with SHA-256 match
                req_ret = urllib.request.Request(
                    f"{url2}/api/retrieve",
                    data=json.dumps({"transfer_id": tid}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                ret = json.loads(urllib.request.urlopen(req_ret).read().decode("utf-8"))
                self.assertTrue(ret["ok"])
                self.assertEqual(ret["state"], "verified")
                self.assertTrue(ret["verified"])
                actual_sha = hashlib.sha256(Path(ret["output_path"]).read_bytes()).hexdigest()
                self.assertEqual(actual_sha, expected_sha)
            finally:
                _stop_proc(p2)


if __name__ == "__main__":
    unittest.main()
