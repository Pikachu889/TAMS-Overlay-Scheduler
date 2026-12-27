"""Desktop launcher entry point for TAMS Desktop (source & frozen ``TAMS.exe``).

Lifecycle guarantees:
  - Keeps settings, SQLite catalog, manifests, chunks, mock blobs, logs, and
    downloads under the user data directory (default ``%LOCALAPPDATA%\\TAMS``;
    override with ``--data-dir`` or ``TAMS_DATA_DIR``), never inside the exe.
  - Verifies data-directory writability before binding (exit code ``3``).
  - Enforces verified single-instance coordination via ``instance.json`` +
    matching ``instance_id`` on ``/api/version`` (never terminates unverified
    PIDs and never opens an unrelated service occupying the port).
  - Defaults to loopback (``127.0.0.1``); opens a dedicated Edge WebView2
    window on Windows when available, falling back cleanly offline to the
    default browser when WebView2 is absent (or when ``--browser`` is passed).
  - Routes normal window close / Ctrl+C / SIGTERM through
    ``TransferService.prepare_shutdown()`` and removes ownership markers.

Exit codes:
  0  Normal shutdown, ``--version``, ``--setup-admin``, or existing instance reused
  2  Port occupied or socket bind failure
  3  Data directory is not writable
  4  Unexpected startup error
"""

from __future__ import annotations

import argparse
import ctypes
import getpass
import json
import os
import secrets
import signal
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
import webbrowser
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from tams import APP_NAME, __version__
from tams.admin_auth import (
    ENV_ADMIN_PASSWORD,
    ENV_ADMIN_PASSWORD_HASH,
    ENV_ADMIN_USERNAME,
    ENV_HOST,
    hash_admin_password,
    load_admin_env_file,
)
from tams.desktop import default_user_downloads_dir, start_windows_tray_helper
from tams.desktop_window import detect_webview2_runtime, launch_desktop_window
from tams.runtime_paths import asset_path, bundle_root, is_frozen
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler

DEFAULT_PORT = 8765
LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB rotating cap


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _display_host(bind_host: str) -> str:
    return "127.0.0.1" if bind_host in ("0.0.0.0", "::", "") else bind_host


def default_data_dir() -> Path:
    env_dir = os.environ.get("TAMS_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if os.name == "nt" and local_app:
        return Path(local_app) / "TAMS"
    return Path.home() / ".tams"


class _SafeLogger:
    """Secret-redacted logger writing to stdout (when attached) and ``logs/tams.log``."""

    def __init__(self, log_path: Path | None = None) -> None:
        self.log_path = log_path
        self._lock = threading.Lock()
        if self.log_path is not None:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                self.log_path = None

    def _write(self, level: str, message: str, *, stderr: bool = False) -> None:
        safe = redact_secrets(str(message or "")).replace("\r", " ").replace("\n", " ")
        line = f"[{_utc_now_iso()}] [{level}] {safe}"
        stream = sys.stderr if stderr else sys.stdout
        if stream is not None:
            try:
                print(line, file=stream, flush=True)
            except Exception:
                pass
        if self.log_path is None:
            return
        with self._lock:
            try:
                if self.log_path.is_file() and self.log_path.stat().st_size > LOG_MAX_BYTES:
                    backup = self.log_path.with_suffix(".log.1")
                    os.replace(self.log_path, backup)
                with self.log_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass

    def info(self, msg: str) -> None:
        self._write("INFO", msg)

    def warn(self, msg: str) -> None:
        self._write("WARN", msg)

    def error(self, msg: str) -> None:
        self._write("ERROR", msg, stderr=True)


def _check_data_dir_writable(data_dir: Path) -> tuple[bool, str]:
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tams_probe_", dir=str(data_dir))
        os.close(fd)
        os.unlink(tmp_name)
        return True, ""
    except OSError as exc:
        return False, f"Data directory is not writable ({data_dir}): {exc}"


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                code = ctypes.c_ulong(0)
                ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                return bool(ok and code.value == STILL_ACTIVE)
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def _probe_instance_version(url: str, timeout_s: float = 0.6) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(f"{url}/api/version", timeout=timeout_s) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict):
                    return data
    except Exception:
        return None
    return None


def _check_existing_instance(data_dir: Path, logger: _SafeLogger) -> dict[str, Any] | None:
    """Return verified live instance metadata or remove stale markers."""
    inst_path = data_dir / "instance.json"
    pid_path = data_dir / "tams.pid"
    if not inst_path.is_file():
        if pid_path.is_file():
            try:
                raw_pid = pid_path.read_text(encoding="utf-8").strip()
                if not raw_pid.isdigit() or not _pid_is_alive(int(raw_pid)):
                    pid_path.unlink(missing_ok=True)
            except OSError:
                pass
        return None

    try:
        meta = json.loads(inst_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        inst_path.unlink(missing_ok=True)
        pid_path.unlink(missing_ok=True)
        return None

    if not isinstance(meta, dict):
        inst_path.unlink(missing_ok=True)
        return None

    pid = int(meta.get("pid") or 0)
    port = int(meta.get("port") or 0)
    host = _display_host(str(meta.get("host") or "127.0.0.1"))
    expected_id = str(meta.get("instance_id") or "")
    if pid <= 0 or port <= 0 or not expected_id or not _pid_is_alive(pid):
        logger.info("Removed stale instance marker (previous process no longer running).")
        inst_path.unlink(missing_ok=True)
        pid_path.unlink(missing_ok=True)
        return None

    url = f"http://{host}:{port}"
    probe = _probe_instance_version(url, timeout_s=0.8)
    if probe is not None and str(probe.get("instance_id") or "") == expected_id:
        return {"url": url, "pid": pid, "port": port, "instance_id": expected_id}

    logger.info("Removed stale instance marker (endpoint did not match recorded instance_id).")
    inst_path.unlink(missing_ok=True)
    pid_path.unlink(missing_ok=True)
    return None


def _write_instance_markers(data_dir: Path, *, port: int, bind_host: str, instance_id: str) -> None:
    inst_path = data_dir / "instance.json"
    pid_path = data_dir / "tams.pid"
    payload = {
        "app": APP_NAME,
        "version": __version__,
        "pid": os.getpid(),
        "host": _display_host(bind_host),
        "port": int(port),
        "instance_id": instance_id,
        "started_at": _utc_now_iso(),
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".tams_inst_", dir=str(data_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, inst_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")


def _remove_instance_markers(data_dir: Path, instance_id: str) -> None:
    """Remove markers only when they still belong to ``instance_id``."""
    inst_path = data_dir / "instance.json"
    pid_path = data_dir / "tams.pid"
    owned = True
    if inst_path.is_file():
        try:
            meta = json.loads(inst_path.read_text(encoding="utf-8"))
            if isinstance(meta, dict) and meta.get("instance_id") not in (None, "", instance_id):
                owned = False
        except (OSError, json.JSONDecodeError):
            owned = True
    if owned:
        inst_path.unlink(missing_ok=True)
        pid_path.unlink(missing_ok=True)


def _hide_console_if_gui_exe() -> None:
    """Hide the console window only when a frozen Windows exe opens a GUI window."""
    if os.name != "nt" or not is_frozen():
        return
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:
        pass


def _run_setup_admin(data_dir: Path, args: argparse.Namespace) -> int:
    ok, err = _check_data_dir_writable(data_dir)
    if not ok:
        print(f"[TAMS] ERROR: {err}", file=sys.stderr)
        return 3
    env_path = data_dir / ".env"
    existing = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    if not args.force and existing and f"{ENV_ADMIN_USERNAME}=" in existing:
        print(
            f"[TAMS] {env_path} already contains {ENV_ADMIN_USERNAME}. Pass --force to overwrite.",
            file=sys.stderr,
        )
        return 1
    username = str(args.admin_username or "admin").strip()
    if not username:
        print("[TAMS] Admin username cannot be empty.", file=sys.stderr)
        return 1
    generated: str | None = None
    if args.admin_generate:
        password = secrets.token_urlsafe(18)
        generated = password
    elif args.admin_password is not None:
        password = args.admin_password
    else:
        password = getpass.getpass("Admin password: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("[TAMS] Passwords do not match.", file=sys.stderr)
            return 1
    if not password:
        print("[TAMS] Password cannot be empty.", file=sys.stderr)
        return 1

    pw_hash = hash_admin_password(password, iterations=200_000)
    updates = {ENV_ADMIN_USERNAME: username, ENV_ADMIN_PASSWORD_HASH: pw_hash}
    lines = existing.splitlines()
    out: list[str] = []
    written: set[str] = set()
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith("#") or "=" not in s:
            out.append(raw)
            continue
        k = s.split("=", 1)[0].strip()
        if k == ENV_ADMIN_PASSWORD:
            continue
        if k in updates:
            out.append(f"{k}={updates[k]}")
            written.add(k)
        else:
            out.append(raw)
    if out and out[-1].strip():
        out.append("")
    for k, v in updates.items():
        if k not in written:
            out.append(f"{k}={v}")

    fd, tmp_name = tempfile.mkstemp(prefix=".tams_env_", dir=str(env_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(out) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, env_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    print(f"[TAMS] Saved local Admin credentials (PBKDF2-SHA256 hash) to: {env_path}")
    print(f"[TAMS] Username: {username}")
    if generated is not None:
        print(f"[TAMS] Generated password (save now; not stored in plaintext): {generated}")
    return 0


def _wait_for_own_server(url: str, expected_id: str, timeout_s: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        probe = _probe_instance_version(url, timeout_s=0.5)
        if probe is not None and str(probe.get("instance_id") or "") == expected_id:
            return True
        time.sleep(0.1)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=f"{APP_NAME} local launcher")
    parser.add_argument("--host", default=None, help="Bind host (defaults to TAMS_HOST or 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Bind port (default: {DEFAULT_PORT})")
    parser.add_argument("--data-dir", default=None, help="User data folder (overrides TAMS_DATA_DIR)")
    parser.add_argument("--no-browser", action="store_true", help="Headless mode: do not open a window or browser")
    parser.add_argument("--browser", action="store_true", help="Open in the default web browser instead of WebView2 window")
    parser.add_argument("--no-splash", action="store_true", help="Skip the startup animation overlay")
    parser.add_argument(
        "--tray",
        action="store_true",
        help="Show optional Windows system tray helper icon (best-effort; ignored on other OSes)",
    )
    parser.add_argument(
        "--ephemeral-mock",
        action="store_true",
        help="Keep mock-provider blobs in memory only instead of persisting across restarts",
    )
    parser.add_argument("--version", action="store_true", help="Print version information and exit")
    parser.add_argument("--setup-admin", action="store_true", help="Configure local Admin credentials in <data-dir>/.env")
    parser.add_argument("--admin-username", default="admin", help="Username for --setup-admin (default: admin)")
    parser.add_argument("--admin-password", default=None, help="Password for --setup-admin (hashed before saving)")
    parser.add_argument("--admin-generate", action="store_true", help="Generate a random password for --setup-admin")
    parser.add_argument("--force", action="store_true", help="Overwrite existing Admin entry with --setup-admin")
    args = parser.parse_args(argv)

    if args.version:
        print(f"{APP_NAME} {__version__}")
        return 0

    data_dir = Path(args.data_dir).expanduser() if args.data_dir else default_data_dir()
    if args.setup_admin:
        return _run_setup_admin(data_dir, args)

    ok, err = _check_data_dir_writable(data_dir)
    if not ok:
        print(f"[TAMS] ERROR: {err}", file=sys.stderr)
        return 3

    logger = _SafeLogger(data_dir / "logs" / "tams.log")
    env_candidates = [data_dir / ".env"]
    if not is_frozen():
        env_candidates.append(bundle_root() / ".env")
    load_admin_env_file(env_candidates)

    existing = _check_existing_instance(data_dir, logger)
    if existing is not None:
        logger.info(f"TAMS is already running (PID {existing['pid']}) at {existing['url']}.")
        if not args.no_browser:
            webbrowser.open(f"{existing['url']}{'/?no_splash=1' if args.no_splash else '/'}")
        return 0

    bind_host = args.host if args.host else (os.environ.get(ENV_HOST, "").strip() or "127.0.0.1")
    browser_host = _display_host(bind_host)
    instance_id = uuid.uuid4().hex
    wv2_info = detect_webview2_runtime() if (not args.no_browser and not args.browser) else None
    prefer_desktop_window = bool(not args.no_browser and not args.browser and wv2_info and wv2_info["available"])
    window_mode = "desktop_window" if prefer_desktop_window else "browser"

    try:
        service = TransferService(
            config_path=data_dir / "config.json",
            db_path=data_dir / "tams_ui_history.db",
            work_dir=data_dir / "tams_ui_runs",
            settings_path=data_dir / "tams_settings.json",
            persist_mock=not args.ephemeral_mock,
            enable_native_notifications=True,
            instance_id=instance_id,
            window_mode=window_mode,
            webview2_info=wv2_info,
            default_downloads_dir=default_user_downloads_dir(),
        )
    except Exception as exc:
        logger.error(f"Failed to initialize transfer service: {type(exc).__name__}: {exc}")
        return 4

    try:
        server = ThreadingHTTPServer((bind_host, args.port), make_handler(service))
    except OSError as exc:
        logger.error(
            f"Could not bind to http://{bind_host}:{args.port} ({exc}). "
            "Another process may already be using this port — try --port <other> or stop the other app."
        )
        return 2

    actual_port = int(server.server_address[1])
    base_url = f"http://{browser_host}:{actual_port}"
    open_url = f"{base_url}/?no_splash=1" if args.no_splash else f"{base_url}/"
    tray_proc = None
    markers_written = False

    def _handle_sigterm(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt()

    try:
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except (AttributeError, ValueError):
        pass

    try:
        service.start_availability_monitor()
        _write_instance_markers(data_dir, port=actual_port, bind_host=bind_host, instance_id=instance_id)
        markers_written = True
        print(
            f"[TAMS] Ready at {base_url} (data: {data_dir.name})",
            flush=True,
        )
        logger.info(f"Started {APP_NAME} v{__version__} at {base_url} (mode={window_mode}, frozen={is_frozen()}).")

        if args.tray:
            cfg = service.settings_store.load()
            dl_dir = Path(cfg["output_dir"]) if cfg.get("output_dir") else (service.default_downloads_dir or service.work_dir)
            tray_proc = start_windows_tray_helper(
                base_url,
                downloads_dir=dl_dir,
                server_pid=os.getpid(),
            )

        if args.no_browser:
            server.serve_forever()
        else:
            srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
            srv_thread.start()
            if not _wait_for_own_server(base_url, instance_id):
                logger.error("Local server failed its readiness ownership probe.")
                server.shutdown()
                return 4

            if prefer_desktop_window:
                _hide_console_if_gui_exe()
                icon_file = asset_path("assets/tams.ico")
                launched, reason = launch_desktop_window(
                    open_url,
                    title=f"{APP_NAME} v{__version__}",
                    icon_path=icon_file if icon_file.is_file() else None,
                    bounds_path=data_dir / "window_state.json",
                    on_closing=lambda: service.prepare_shutdown(),
                )
                if launched:
                    server.shutdown()
                    srv_thread.join(timeout=3.0)
                    return 0
                logger.warn(f"Desktop window unavailable ({reason}); falling back to default browser.")
            elif not args.browser and wv2_info and not wv2_info["available"]:
                logger.warn(f"Desktop window unavailable ({wv2_info['reason']}); opening default browser.")

            webbrowser.open(open_url)
            try:
                while srv_thread.is_alive():
                    srv_thread.join(timeout=0.5)
            except KeyboardInterrupt:
                server.shutdown()
                srv_thread.join(timeout=3.0)
    except KeyboardInterrupt:
        logger.info("Shutdown requested.")
        try:
            server.shutdown()
        except Exception:
            pass
    except Exception as exc:
        logger.error(f"Unexpected runtime error: {type(exc).__name__}: {exc}")
        return 4
    finally:
        try:
            summary = service.prepare_shutdown()
            if summary.get("paused_active") or summary.get("paused_batch_jobs"):
                logger.info(
                    f"Paused active transfer(s) for recovery "
                    f"(single={int(summary['paused_active'])}, batch={summary['paused_batch_jobs']})."
                )
        except Exception:
            pass
        if tray_proc is not None and tray_proc.poll() is None:
            try:
                tray_proc.terminate()
            except OSError:
                pass
        try:
            server.server_close()
        except Exception:
            pass
        if markers_written:
            _remove_instance_markers(data_dir, instance_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
