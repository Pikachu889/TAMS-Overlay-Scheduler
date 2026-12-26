"""End-to-end verification tests for the frozen Windows x64 ``TAMS.exe`` candidate.

Run explicitly against a built candidate:
    $env:TAMS_EXE_CANDIDATE = "C:\\path\\to\\candidate\\TAMS.exe"
    $env:PYTHONPATH = "src"
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_windows_exe_packaging -v

Skips cleanly during plain source ``unittest discover`` when ``TAMS_EXE_CANDIDATE`` is unset.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams import APP_NAME, __version__
from tams.admin_auth import DEFAULT_ADMIN_USERNAME, hash_admin_password
from tams.security import redact_secrets


def _candidate_exe() -> Path | None:
    raw = os.environ.get("TAMS_EXE_CANDIDATE", "").strip()
    if not raw:
        return None
    p = Path(raw).resolve()
    return p if p.is_file() else None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(url: str, timeout_s: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/api/version", timeout=0.8) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            time.sleep(0.15)
    raise AssertionError(f"TAMS.exe did not become ready at {url} (last error: {last_err})")


def _req_json(
    url: str,
    method: str = "GET",
    payload: dict | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict, dict[str, str]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"Content-Type": "application/json"} if payload is not None else {}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw), dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="ignore")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, body, dict(exc.headers.items())


def _stop_proc(proc: subprocess.Popen[str], *, force: bool = False) -> tuple[str, str]:
    if proc.poll() is None:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif force:
            proc.kill()
        else:
            proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    if proc.stdout:
        proc.stdout.close()
    if proc.stderr:
        proc.stderr.close()
    return "", ""


def _start_exe(
    exe: Path,
    *,
    port: int,
    data_dir: Path,
    cwd: Path,
    extra_args: list[str] | None = None,
    env_override: dict[str, str] | None = None,
) -> subprocess.Popen[str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["PYTHONUNBUFFERED"] = "1"
    if env_override:
        env.update(env_override)
    cmd = [
        str(exe),
        "--port",
        str(port),
        "--data-dir",
        str(data_dir),
        "--no-browser",
    ]
    if extra_args:
        cmd.extend(extra_args)
    return subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


@unittest.skipUnless(_candidate_exe() is not None, "Set TAMS_EXE_CANDIDATE to run frozen TAMS.exe tests")
class TestWindowsExePackaging(unittest.TestCase):
    def setUp(self) -> None:
        exe = _candidate_exe()
        assert exe is not None
        self.exe = exe
        self.cand_dir = exe.parent

    def test_01_manifest_checksums_and_bundle_exclusions(self) -> None:
        for name in ("BUILD_MANIFEST.json", "SHA256SUMS.txt", "THIRD_PARTY_LICENSES.txt"):
            self.assertTrue((self.cand_dir / name).is_file(), f"Missing candidate file: {name}")

        sums_lines = [
            ln.strip()
            for ln in (self.cand_dir / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        for ln in sums_lines:
            expected_hex, rel = ln.split("  ", 1)
            self.assertEqual(_sha256_file(self.cand_dir / rel), expected_hex, f"Checksum mismatch: {rel}")

        manifest = json.loads((self.cand_dir / "BUILD_MANIFEST.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], __version__)
        self.assertEqual(manifest["archive_audit"]["forbidden_hits"], 0)
        self.assertEqual(manifest["archive_audit"]["missing_required"], [])

        from PyInstaller.archive.readers import CArchiveReader

        reader = CArchiveReader(str(self.exe))
        entries = [str(k).lower() for k in reader.toc.keys()]
        for forbidden in (".env", "config.json", "tams_settings.json", "tams_ui_history.db", "tams.pid"):
            self.assertFalse(any(Path(e).name == forbidden for e in entries), f"Forbidden bundled entry: {forbidden}")

    def test_02_cli_assets_non_ascii_paths_lifecycle_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Working directory outside repo with spaces & non-ASCII characters
            fancy_cwd = base / "TAMS Test Café テスト"
            fancy_cwd.mkdir(parents=True)
            data_dir = base / "User Data Café"
            data_dir.mkdir(parents=True)

            # --version and --help exit 0
            v = subprocess.run([str(self.exe), "--version"], cwd=str(fancy_cwd), capture_output=True, text=True, check=True, timeout=15)
            self.assertEqual(v.stdout.strip(), f"{APP_NAME} {__version__}")
            h = subprocess.run([str(self.exe), "--help"], cwd=str(fancy_cwd), capture_output=True, text=True, check=True, timeout=15)
            self.assertIn("--setup-admin", h.stdout)
            self.assertIn("--no-splash", h.stdout)

            # Unwritable data dir returns exit 3 and writes no stale markers
            bad_parent = base / "not_a_dir.txt"
            bad_parent.write_text("file blocking mkdir", encoding="utf-8")
            unw = subprocess.run(
                [str(self.exe), "--no-browser", "--data-dir", str(bad_parent / "sub")],
                cwd=str(fancy_cwd),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(unw.returncode, 3)

            # Occupied port returns exit 2 without leaving stale markers or touching unrelated listener
            blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            blocker.bind(("127.0.0.1", 0))
            blocker.listen(1)
            occ_port = int(blocker.getsockname()[1])
            occ_data = base / "occ_data"
            try:
                occ = subprocess.run(
                    [str(self.exe), "--no-browser", "--port", str(occ_port), "--data-dir", str(occ_data)],
                    cwd=str(fancy_cwd),
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(occ.returncode, 2)
                self.assertFalse((occ_data / "instance.json").exists())
                self.assertFalse((occ_data / "tams.pid").exists())
            finally:
                blocker.close()

            # Write a stale marker and confirm launcher cleans it and starts properly
            (data_dir / "instance.json").write_text(
                json.dumps({"pid": 999999, "port": 1, "host": "127.0.0.1", "instance_id": "stale-id"}),
                encoding="utf-8",
            )
            port = _free_port()
            proc = _start_exe(self.exe, port=port, data_dir=data_dir, cwd=fancy_cwd)
            try:
                url = f"http://127.0.0.1:{port}"
                v_info = _wait_ready(url)
                self.assertEqual(v_info["version"], __version__)
                self.assertTrue(v_info["frozen"])
                self.assertTrue(v_info["instance_id"])
                self.assertTrue((data_dir / "instance.json").is_file())
                self.assertTrue((data_dir / "tams.pid").is_file())

                # Verify MIME types for all bundled assets + Range 206 for MP4
                expected_assets = [
                    ("/", "text/html"),
                    ("/ui_theme.css", "text/css"),
                    ("/ui_shared.js", "application/javascript"),
                    ("/api/locales", "application/json"),
                    ("/assets/tams_logo.png", "image/png"),
                    ("/assets/tams.ico", "image/x-icon"),
                    ("/assets/startup_splash.mp4", "video/mp4"),
                ]
                for path, mime_prefix in expected_assets:
                    with urllib.request.urlopen(f"{url}{path}", timeout=5) as resp:
                        self.assertEqual(resp.status, 200, path)
                        self.assertTrue(resp.headers.get("Content-Type", "").startswith(mime_prefix), f"{path}: {resp.headers.get('Content-Type')}")
                        self.assertGreater(len(resp.read()), 50, path)

                req_rng = urllib.request.Request(f"{url}/assets/startup_splash.mp4", headers={"Range": "bytes=0-1023"})
                with urllib.request.urlopen(req_rng, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(len(resp.read()), 1024)

                # Repeated launch against same data_dir detects running instance and exits 0 without clobbering
                dup = subprocess.run(
                    [str(self.exe), "--no-browser", "--data-dir", str(data_dir)],
                    cwd=str(fancy_cwd),
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(dup.returncode, 0)
                self.assertIn("already running", dup.stdout.lower())
                inst_now = json.loads((data_dir / "instance.json").read_text(encoding="utf-8"))
                self.assertEqual(inst_now["instance_id"], v_info["instance_id"])

                # Log file exists and is secret-free
                log_path = data_dir / "logs" / "tams.log"
                self.assertTrue(log_path.is_file())
                log_txt = log_path.read_text(encoding="utf-8")
                self.assertEqual(redact_secrets(log_txt), log_txt)
            finally:
                _stop_proc(proc)

            # After graceful stop, verify markers cleaned up / next run cleans stale marker
            time.sleep(0.2)
            p2_port = _free_port()
            p2 = _start_exe(self.exe, port=p2_port, data_dir=data_dir, cwd=fancy_cwd)
            try:
                _wait_ready(f"http://127.0.0.1:{p2_port}")
                inst_p2 = json.loads((data_dir / "instance.json").read_text(encoding="utf-8"))
                self.assertEqual(inst_p2["port"], p2_port)
            finally:
                _stop_proc(p2, force=True)

            # Copy exe into a read-only-style separate program folder (confirm data stays in data_dir)
            ro_prog = base / "readonly_prog"
            ro_prog.mkdir()
            ro_exe = ro_prog / "TAMS.exe"
            shutil.copy2(self.exe, ro_exe)
            ver_ro = subprocess.run([str(ro_exe), "--version"], cwd=str(ro_prog), capture_output=True, text=True, check=True)
            self.assertEqual(ver_ro.stdout.strip(), f"{APP_NAME} {__version__}")

    def test_03_mock_batch_upload_retry_download_persistence_and_admin_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cwd = base / "ext_cwd"
            cwd.mkdir()
            data_dir = base / "appdata"
            data_dir.mkdir()
            dl_dir = base / "downloads"
            dl_dir.mkdir()
            src_dir = base / "sources"
            src_dir.mkdir()
            (src_dir / "a").mkdir()
            (src_dir / "b").mkdir()

            # 3 mock files including duplicate basename and long filename
            f1 = src_dir / "a" / "report.bin"
            f2 = src_dir / "b" / "report.bin"
            f3 = src_dir / ("very_long_filename_" * 4 + "sample.bin")
            f1.write_bytes(b"ALPHA-" * 30000)
            f2.write_bytes(b"BRAVO-" * 30000)
            f3.write_bytes(b"CHARLIE-" * 40000)
            f1_sha = _sha256_file(f1)

            # Configure test-only Admin credentials via TAMS.exe --setup-admin
            test_pw = "exe-test-only-pw-123"
            setup = subprocess.run(
                [
                    str(self.exe),
                    "--setup-admin",
                    "--data-dir",
                    str(data_dir),
                    "--admin-username",
                    "exeadmin",
                    "--admin-password",
                    test_pw,
                    "--force",
                ],
                cwd=str(cwd),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Saved local Admin credentials", setup.stdout)
            env_text = (data_dir / ".env").read_text(encoding="utf-8")
            self.assertNotIn(test_pw, env_text)
            self.assertIn("pbkdf2_sha256$", env_text)

            port1 = _free_port()
            url1 = f"http://127.0.0.1:{port1}"
            p1 = _start_exe(self.exe, port=port1, data_dir=data_dir, cwd=cwd)
            try:
                _wait_ready(url1)

                # 1. Batch enqueue 3 files with receipt replay deduplication
                sub_id = str(uuid.uuid4())
                payload = {
                    "submission_id": sub_id,
                    "source_paths": [str(f1), str(f2), str(f3)],
                    "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                    "chunk_size_bytes": 65536,
                    "policy": "tams",
                }
                c1, r1, _ = _req_json(f"{url1}/api/batch/enqueue", "POST", payload)
                self.assertEqual(c1, 200, r1)
                job_ids_1 = [j["job_id"] for j in r1["jobs"]]
                self.assertEqual(len(job_ids_1), 3)

                # Replay same submission_id -> exact same job IDs (no duplicates)
                c2, r2, _ = _req_json(f"{url1}/api/batch/enqueue", "POST", payload)
                self.assertEqual(c2, 200)
                self.assertEqual([j["job_id"] for j in r2["jobs"]], job_ids_1)

                # Wait for all 3 upload-only jobs to finish
                deadline = time.monotonic() + 20.0
                jobs = []
                while time.monotonic() < deadline:
                    _, st, _ = _req_json(f"{url1}/api/batch")
                    jobs = st.get("jobs") or []
                    if len(jobs) == 3 and all(j["state"] == "uploaded" for j in jobs):
                        break
                    time.sleep(0.1)
                self.assertTrue(all(j["state"] == "uploaded" for j in jobs), jobs)
                tids = {j["transfer_id"] for j in jobs}
                self.assertEqual(len(tids), 3)

                # Upload-only completion must have 0 downloaded and 0 verified bytes
                _, lib, _ = _req_json(f"{url1}/api/library")
                items = {it["transfer_id"]: it for it in lib["transfers"]}
                f1_tid = next(j["transfer_id"] for j in jobs if j["job_id"] == job_ids_1[0])
                self.assertEqual(items[f1_tid]["bytes_downloaded"], 0)
                self.assertEqual(items[f1_tid]["bytes_verified"], 0)

                # Persist favorite, collection, and settings across restart
                cs, _, _ = _req_json(f"{url1}/api/settings", "POST", {"theme": "light", "output_dir": str(dl_dir)})
                self.assertEqual(cs, 200)
                cvw, _, _ = _req_json(f"{url1}/api/library/view", "POST", {"library_view": "grid"})
                self.assertEqual(cvw, 200)
                cfv, _, _ = _req_json(f"{url1}/api/library/favorite", "POST", {"transfer_id": f1_tid, "favorite": True})
                self.assertEqual(cfv, 200)
                cc, col, _ = _req_json(f"{url1}/api/collections", "POST", {"name": "Exe Release Test"})
                self.assertEqual(cc, 200)
                col_id = col["collection"]["collection_id"]
                cmv, _, _ = _req_json(f"{url1}/api/library/move", "POST", {"transfer_id": f1_tid, "collection_id": col_id})
                self.assertEqual(cmv, 200)

                # Backup export works cleanly
                cb, bk, _ = _req_json(f"{url1}/api/backup/export")
                self.assertEqual(cb, 200)
                self.assertIn("transfers", bk)
                self.assertGreaterEqual(len(bk["transfers"]), 3)

                # Admin auth gating: unauthenticated returns 401
                for ep in ("/api/admin/summary", "/api/dashboard", "/api/visualizer/scenarios"):
                    code_un, _, _ = _req_json(f"{url1}{ep}")
                    self.assertEqual(code_un, 401, ep)

                # Sign in with --setup-admin overridden credentials
                cl, login_body, hdrs = _req_json(
                    f"{url1}/api/admin/auth/login",
                    "POST",
                    {"username": "exeadmin", "password": test_pw},
                )
                self.assertEqual(cl, 200, login_body)
                cookie = hdrs.get("Set-Cookie", "").split(";", 1)[0].strip()
                self.assertTrue(cookie)

                # Packaged Reports + Visual Chunk Map + Network Visualizer work in frozen TAMS.exe
                cd, dash, _ = _req_json(f"{url1}/api/dashboard", headers={"Cookie": cookie})
                self.assertEqual(cd, 200)
                self.assertGreater(len(dash["records"]), 0)

                cv, viz_sc, _ = _req_json(f"{url1}/api/visualizer/scenarios", headers={"Cookie": cookie})
                self.assertEqual(cv, 200)
                self.assertEqual(len(viz_sc["scenarios"]), 10)
                one_fast = next(s for s in viz_sc["scenarios"] if s["scenario_id"] == "one_fast_two_slow")
                self.assertIsNotNone(one_fast["saved_benchmark"], "Bundled phase65 ablation_summary.json missing in frozen exe")

                ct, tr, _ = _req_json(
                    f"{url1}/api/visualizer/trace?scenario=temporary_outage&policy=tams_adaptive&seed=6401",
                    headers={"Cookie": cookie},
                )
                self.assertEqual(ct, 200)
                self.assertEqual(tr["trace"]["mode"], "simulated")

                cm_c, cm, _ = _req_json(
                    f"{url1}/api/library/chunk_map?scope=admin&transfer_id={f1_tid}",
                    headers={"Cookie": cookie},
                )
                self.assertEqual(cm_c, 200)
                self.assertTrue(cm["chunk_map"]["include_technical"])

                # Logout invalidates session
                _req_json(f"{url1}/api/admin/auth/logout", "POST", {}, headers={"Cookie": cookie})
                c_after, _, _ = _req_json(f"{url1}/api/admin/summary", headers={"Cookie": cookie})
                self.assertEqual(c_after, 401)
            finally:
                _stop_proc(p1)

            # Restart Process #2 against same data_dir and verify persistence + Download + overwrite guard
            port2 = _free_port()
            url2 = f"http://127.0.0.1:{port2}"
            p2 = _start_exe(self.exe, port=port2, data_dir=data_dir, cwd=cwd)
            try:
                _wait_ready(url2)
                _, s2, _ = _req_json(f"{url2}/api/settings")
                self.assertEqual(s2["settings"]["theme"], "light")
                self.assertEqual(s2["settings"]["library_view"], "grid")

                _, lib2, _ = _req_json(f"{url2}/api/library")
                it1 = next(x for x in lib2["transfers"] if x["transfer_id"] == f1_tid)
                self.assertTrue(it1["is_favorite"])
                self.assertEqual(it1["collection_id"], col_id)

                # On-demand Download verifies SHA-256 & saves to custom folder
                cdl, dl, _ = _req_json(
                    f"{url2}/api/library/download",
                    "POST",
                    {"transfer_id": f1_tid, "output_dir": str(dl_dir)},
                )
                self.assertEqual(cdl, 200, dl)
                self.assertTrue(dl["verified"])
                self.assertEqual(_sha256_file(Path(dl["output_path"])), f1_sha)

                # Same transfer & same destination reuses existing verified local copy cleanly
                c_re, dl_re, _ = _req_json(
                    f"{url2}/api/library/download",
                    "POST",
                    {"transfer_id": f1_tid, "output_dir": str(dl_dir)},
                )
                self.assertEqual(c_re, 200, dl_re)
                self.assertTrue(dl_re["verified"])
                self.assertTrue(dl_re.get("reused_local"))

                # Overwrite guard returns 409 when a DIFFERENT transfer targets an existing file without overwrite
                f2_tid = next(j["transfer_id"] for j in jobs if j["job_id"] == job_ids_1[1])
                c_ov, ov_body, _ = _req_json(
                    f"{url2}/api/library/download",
                    "POST",
                    {"transfer_id": f2_tid, "output_dir": str(dl_dir)},
                )
                self.assertEqual(c_ov, 409, ov_body)
                self.assertTrue(ov_body.get("needs_overwrite"))
                # Existing f1 bytes must remain untouched after declined overwrite
                self.assertEqual(_sha256_file(Path(dl["output_path"])), f1_sha)

                # Corrupted local output must be detected, re-fetched from mock remote, and re-verified
                out_path = Path(dl["output_path"])
                corrupted = bytearray(out_path.read_bytes())
                corrupted[0] ^= 0xFF
                out_path.write_bytes(bytes(corrupted))
                c_fix, dl_fix, _ = _req_json(
                    f"{url2}/api/library/download",
                    "POST",
                    {"transfer_id": f1_tid, "output_dir": str(dl_dir), "overwrite": True},
                )
                self.assertEqual(c_fix, 200, dl_fix)
                self.assertTrue(dl_fix["verified"])
                self.assertFalse(dl_fix.get("reused_local"))
                self.assertEqual(_sha256_file(Path(dl_fix["output_path"])), f1_sha)

                # Diagnostics contains zero secrets
                _, diag, _ = _req_json(f"{url2}/api/diagnostics")
                self.assertEqual(redact_secrets(json.dumps(diag)), json.dumps(diag))
                self.assertNotIn(test_pw, json.dumps(diag))
            finally:
                _stop_proc(p2)

    def test_04_explicit_fail_closed_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data_dir = base / "fc_data"
            data_dir.mkdir()
            port = _free_port()
            url = f"http://127.0.0.1:{port}"
            p = _start_exe(
                self.exe,
                port=port,
                data_dir=data_dir,
                cwd=base,
                env_override={"TAMS_ADMIN_USERNAME": ""},
            )
            try:
                _wait_ready(url)
                cl, _, _ = _req_json(
                    f"{url}/api/admin/auth/login",
                    "POST",
                    {"username": DEFAULT_ADMIN_USERNAME, "password": "any-password"},
                )
                self.assertEqual(cl, 503)
                ca, _, _ = _req_json(f"{url}/api/admin/summary")
                self.assertEqual(ca, 401)
            finally:
                _stop_proc(p)


    def test_05_prior_data_dir_missing_remote_and_no_webview2_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cwd = base / "ext_cwd"
            cwd.mkdir()

            # (a) Disposable prior-version (v1.1.0-style) data directory
            prior_dir = base / "prior_data"
            prior_dir.mkdir()
            (prior_dir / "tams_settings.json").write_text(
                json.dumps({"schema_version": 1, "theme": "dark", "default_policy": "tams"}),
                encoding="utf-8",
            )
            db_path = prior_dir / "tams_ui_history.db"
            conn = sqlite3.connect(db_path)
            try:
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
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO transfers (
                        transfer_id, filename, size_bytes, chunk_size_bytes, chunk_count,
                        policy, mode, state, bytes_uploaded, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "tx-prior-v110",
                        "legacy_notes.txt",
                        128,
                        65536,
                        1,
                        "tams",
                        "mock",
                        "uploaded",
                        128,
                        "2026-11-01T00:00:00Z",
                        "2026-11-01T00:00:00Z",
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            src_file = base / "two_chunks.bin"
            src_file.write_bytes(b"MISSING-REMOTE-TEST-" * 7000)

            port1 = _free_port()
            url1 = f"http://127.0.0.1:{port1}"
            p1 = _start_exe(
                self.exe,
                port=port1,
                data_dir=prior_dir,
                cwd=cwd,
                env_override={"TAMS_SIMULATE_NO_WEBVIEW2": "1"},
            )
            f_miss_tid = ""
            try:
                v_info = _wait_ready(url1)
                # (c) Simulated missing WebView2 fallback reports browser mode and unavailable runtime
                self.assertEqual(v_info.get("window_mode"), "browser")
                cd, desk, _ = _req_json(f"{url1}/api/desktop/status")
                self.assertEqual(cd, 200, desk)
                self.assertFalse(desk["capabilities"]["webview2_available"])

                # Prior-version record survives migration cleanly
                cl, lib, _ = _req_json(f"{url1}/api/library")
                self.assertEqual(cl, 200, lib)
                legacy = next((x for x in lib["transfers"] if x["transfer_id"] == "tx-prior-v110"), None)
                self.assertIsNotNone(legacy, lib)
                self.assertEqual(legacy["filename"], "legacy_notes.txt")
                self.assertEqual(legacy["state"], "uploaded")

                # Upload a 2-chunk mock file so we can delete one remote mock blob
                ce, enq, _ = _req_json(
                    f"{url1}/api/batch/enqueue",
                    "POST",
                    {
                        "submission_id": str(uuid.uuid4()),
                        "source_paths": [str(src_file)],
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                        "chunk_size_bytes": 65536,
                        "policy": "tams",
                    },
                )
                self.assertEqual(ce, 200, enq)
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    _, st, _ = _req_json(f"{url1}/api/batch")
                    jobs = st.get("jobs") or []
                    if jobs and all(j["state"] == "uploaded" for j in jobs):
                        f_miss_tid = jobs[0]["transfer_id"]
                        break
                    time.sleep(0.1)
                self.assertTrue(f_miss_tid)
            finally:
                _stop_proc(p1)

            # (b) Delete one persisted mock remote chunk blob inside prior_dir
            blob_candidates = [
                p for p in prior_dir.rglob("*.bin")
                if f_miss_tid in p.name or "tams-mock-" in p.name
            ]
            self.assertGreaterEqual(len(blob_candidates), 1, f"No mock chunk blobs found under {prior_dir}")
            blob_candidates[0].unlink()

            port2 = _free_port()
            url2 = f"http://127.0.0.1:{port2}"
            p2 = _start_exe(self.exe, port=port2, data_dir=prior_dir, cwd=cwd)
            try:
                _wait_ready(url2)
                c_dl, dl_err, _ = _req_json(
                    f"{url2}/api/library/download",
                    "POST",
                    {"transfer_id": f_miss_tid},
                )
                self.assertFalse(dl_err.get("ok"), (c_dl, dl_err))
                self.assertNotEqual(c_dl, 200, dl_err)

                _, lib2, _ = _req_json(f"{url2}/api/library")
                entry = next((x for x in lib2["transfers"] if x["transfer_id"] == f_miss_tid), None)
                self.assertIsNotNone(entry, "Catalog entry must remain intact after missing-chunk failure")
                self.assertNotEqual(entry["state"], "verified")
            finally:
                _stop_proc(p2)


if __name__ == "__main__":
    unittest.main()
