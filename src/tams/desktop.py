"""Stdlib-only desktop integration helpers for TAMS (Phase 52).

Provides:
  - Honest OS capability detection (background transfers, folder shortcuts,
    native notifications, optional Windows system tray helper).
  - Safe managed folder resolution and opening (rejects traversal/unmanaged paths).
  - Non-blocking, secret-redacted native OS notifications passing text via env vars.
  - Optional Windows PowerShell NotifyIcon tray helper (launched only with ``--tray``).

Zero external dependencies and zero secrets stored or logged.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from tams.security import redact_secrets

_WIN_NOTIF_SCRIPT = r"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$n = New-Object System.Windows.Forms.NotifyIcon
$n.Icon = [System.Drawing.SystemIcons]::Information
$n.BalloonTipTitle = [string]$env:TAMS_NOTIF_TITLE
$n.BalloonTipText = [string]$env:TAMS_NOTIF_BODY
$n.Visible = $true
$n.ShowBalloonTip(5000)
Start-Sleep -Seconds 6
$n.Dispose()
"""

_WIN_TRAY_SCRIPT = r"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$url = [string]$env:TAMS_TRAY_URL
$dlDir = [string]$env:TAMS_TRAY_DOWNLOADS
$serverPid = 0
[int]::TryParse([string]$env:TAMS_TRAY_PID, [ref]$serverPid) | Out-Null

$icon = New-Object System.Windows.Forms.NotifyIcon
$icon.Icon = [System.Drawing.SystemIcons]::Application
$icon.Text = "TAMS Desktop"
$menu = New-Object System.Windows.Forms.ContextMenuStrip

$openItem = $menu.Items.Add("Open TAMS")
$openItem.add_Click({ if ($url) { Start-Process $url } })

$dlItem = $menu.Items.Add("Open Downloads Folder")
$dlItem.add_Click({ if ($dlDir -and (Test-Path $dlDir)) { Start-Process explorer.exe $dlDir } })

$menu.Items.Add("-") | Out-Null
$exitItem = $menu.Items.Add("Exit Tray")
$exitItem.add_Click({
    $icon.Visible = $false
    $icon.Dispose()
    [System.Windows.Forms.Application]::Exit()
})

$icon.ContextMenuStrip = $menu
$icon.Visible = $true
$icon.add_DoubleClick({ if ($url) { Start-Process $url } })

if ($serverPid -gt 0) {
    $timer = New-Object System.Windows.Forms.Timer
    $timer.Interval = 2000
    $timer.add_Tick({
        if (-not (Get-Process -Id $serverPid -ErrorAction SilentlyContinue)) {
            $timer.Stop()
            $icon.Visible = $false
            $icon.Dispose()
            [System.Windows.Forms.Application]::Exit()
        }
    })
    $timer.Start()
}

[System.Windows.Forms.Application]::Run()
"""


def _sanitize_text(raw: str, max_len: int = 200) -> str:
    clean = redact_secrets(str(raw or ""))
    clean = "".join(ch if ch >= " " or ch == "\t" else " " for ch in clean).strip()
    return clean[:max_len]


def _powershell_exe() -> str | None:
    return shutil.which("powershell") or shutil.which("powershell.exe")


def is_running_elevated() -> bool:
    """Return True if the current Windows process is running elevated (Run as Administrator)."""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def desktop_capabilities(
    platform_name: str | None = None,
    *,
    window_mode: str = "browser",
    webview2_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Report honest desktop integration capabilities for the current OS and window host."""
    plat = (platform_name or sys.platform).lower()
    is_native_win = str(window_mode or "browser").lower() == "desktop_window"
    wv = dict(webview2_info) if isinstance(webview2_info, dict) else None
    wv_avail = bool(wv.get("available")) if wv is not None else False
    wv_ver = wv.get("version") if wv is not None else None
    host_ui_notes = {
        "window_host": "webview2" if is_native_win else "browser",
        "webview2_available": wv_avail,
        "webview2_version": wv_ver,
        "running_elevated": is_running_elevated(),
        "custom_title_bar": False,
        "remembered_window_bounds": is_native_win,
        "title_bar_note": (
            "Uses native Windows window chrome (no imitation window controls); "
            "title bar reflects active view and transfer progress."
            if is_native_win
            else (
                "Uses the host browser's native window chrome (no imitation window controls); "
                "tab title reflects active view and transfer progress."
            )
        ),
        "window_bounds_note": (
            "Window size and position are remembered in your user data directory (window_state.json)."
            if is_native_win
            else (
                "Browser tabs cannot override OS/browser window geometry; "
                "window size and position are managed by your browser."
            )
        ),
    }
    if plat == "win32":
        has_ps = bool(_powershell_exe())
        return {
            "platform": plat,
            "background_transfers": True,
            "folder_shortcuts": True,
            "native_notifications": has_ps,
            "system_tray": has_ps,
            "background_note": "Active uploads and queued jobs continue running inside the local TAMS service even if you close the browser tab.",
            "tray_note": (
                "Optional Windows system tray icon is available when launched with --tray."
                if has_ps
                else "PowerShell not found; tray icon and native Windows toast alerts are unavailable."
            ),
            **host_ui_notes,
        }
    if plat == "darwin":
        has_osa = bool(shutil.which("osascript"))
        return {
            "platform": plat,
            "background_transfers": True,
            "folder_shortcuts": True,
            "native_notifications": has_osa,
            "system_tray": False,
            "background_note": "Active uploads and queued jobs continue running inside the local TAMS service even if you close the browser tab.",
            "tray_note": "System tray helper is currently Windows-only; browser notifications and Finder shortcuts are supported.",
            **host_ui_notes,
        }
    has_xdg = bool(shutil.which("xdg-open"))
    has_ns = bool(shutil.which("notify-send"))
    return {
        "platform": plat,
        "background_transfers": True,
        "folder_shortcuts": has_xdg,
        "native_notifications": has_ns,
        "system_tray": False,
        "background_note": "Active uploads and queued jobs continue running inside the local TAMS service even if you close the browser tab.",
        "tray_note": "System tray helper is currently Windows-only; use browser notifications and folder shortcuts where supported.",
        **host_ui_notes,
    }


def default_user_downloads_dir() -> Path:
    """Return the user's Downloads folder (honoring TAMS_DEFAULT_DOWNLOADS_DIR for tests)."""
    override = os.environ.get("TAMS_DEFAULT_DOWNLOADS_DIR", "").strip()
    if override:
        return Path(override).expanduser()

    if sys.platform == "win32":
        try:
            class _GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", ctypes.c_uint32),
                    ("Data2", ctypes.c_uint16),
                    ("Data3", ctypes.c_uint16),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            folder_id = _GUID(
                0x374DE290,
                0x123F,
                0x4565,
                (ctypes.c_ubyte * 8)(0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B),
            )
            path_ptr = ctypes.c_wchar_p()
            shell32 = ctypes.windll.shell32
            ole32 = ctypes.windll.ole32
            hr = shell32.SHGetKnownFolderPath(ctypes.byref(folder_id), 0, None, ctypes.byref(path_ptr))
            try:
                if hr == 0 and path_ptr.value:
                    return Path(path_ptr.value)
            finally:
                if path_ptr:
                    ole32.CoTaskMemFree(path_ptr)
        except Exception:
            pass

    return Path.home() / "Downloads"


def list_folder_shortcuts(
    *,
    work_dir: Path,
    data_dir: Path,
    settings: dict[str, Any],
    default_downloads_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Return secret-free managed folder shortcut metadata."""
    out_raw = str(settings.get("output_dir") or "").strip()
    downloads_path = Path(out_raw) if out_raw else (default_downloads_dir or work_dir)
    shortcuts: list[dict[str, Any]] = [
        {
            "id": "downloads",
            "label": "Downloads Folder",
            "path": str(downloads_path),
            "exists": downloads_path.is_dir(),
        },
        {
            "id": "workspace",
            "label": "Transfers Workspace",
            "path": str(work_dir),
            "exists": work_dir.is_dir(),
        },
        {
            "id": "data",
            "label": "App Data Folder",
            "path": str(data_dir),
            "exists": data_dir.is_dir(),
        },
    ]
    for raw_recent in settings.get("recent_output_dirs", []):
        cleaned = str(raw_recent or "").strip()
        if not cleaned or cleaned == str(downloads_path):
            continue
        rp = Path(cleaned)
        shortcuts.append(
            {
                "id": "recent",
                "label": f"Recent: {rp.name or cleaned}",
                "path": cleaned,
                "exists": rp.is_dir(),
            }
        )
    return shortcuts


def resolve_managed_folder(
    target: str,
    *,
    work_dir: Path,
    data_dir: Path,
    settings: dict[str, Any],
    recent_path: str = "",
    default_downloads_dir: Path | None = None,
) -> Path:
    """Resolve and strictly validate a managed folder shortcut target."""
    key = str(target or "").strip().lower()
    if key == "downloads":
        out_raw = str(settings.get("output_dir") or "").strip()
        if out_raw:
            if "\x00" in out_raw or ".." in Path(out_raw).parts:
                raise ValueError("Invalid configured output_dir.")
            p = Path(out_raw).resolve()
            if not p.is_dir():
                raise FileNotFoundError("Configured downloads folder does not exist on disk.")
            return p
        fallback_dl = default_downloads_dir or work_dir
        fallback_dl.mkdir(parents=True, exist_ok=True)
        return fallback_dl.resolve()
    if key == "workspace":
        work_dir.mkdir(parents=True, exist_ok=True)
        return work_dir.resolve()
    if key == "data":
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir.resolve()
    if key == "recent":
        raw = str(recent_path or "").strip()
        if not raw or "\x00" in raw or ".." in Path(raw).parts:
            raise ValueError("Invalid recent folder path.")
        allowed = {
            str(Path(str(x).strip()).resolve())
            for x in settings.get("recent_output_dirs", [])
            if str(x).strip()
        }
        resolved = Path(raw).resolve()
        if str(resolved) not in allowed:
            raise PermissionError("Folder is not in managed recent output directories.")
        if not resolved.is_dir():
            raise FileNotFoundError("Recent folder no longer exists on disk.")
        return resolved
    raise ValueError(f"Unsupported folder shortcut target: {target!r}")


def open_folder_in_file_manager(
    folder: Path,
    *,
    platform_name: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Open a validated local folder in the OS file manager (no shell=True)."""
    plat = (platform_name or sys.platform).lower()
    resolved = folder.resolve()
    if plat == "win32":
        cmd = ["explorer", str(resolved)]
    elif plat == "darwin":
        cmd = ["open", str(resolved)]
    elif shutil.which("xdg-open"):
        cmd = ["xdg-open", str(resolved)]
    else:
        return {
            "ok": False,
            "status_code": 501,
            "error": "Opening folders in a file manager is unsupported on this platform.",
        }

    if dry_run:
        return {"ok": True, "opened": str(resolved), "dry_run": True, "command": cmd}
    try:
        subprocess.Popen(cmd, shell=False)
        return {"ok": True, "opened": str(resolved)}
    except OSError as exc:
        return {
            "ok": False,
            "status_code": 500,
            "error": redact_secrets(f"{type(exc).__name__}: {exc}"),
        }


def send_native_notification(
    title: str,
    message: str,
    *,
    enabled: bool = True,
    platform_name: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Emit a secret-redacted native OS notification when enabled and supported."""
    if not enabled:
        return {"ok": True, "sent": False, "reason": "disabled"}

    safe_title = _sanitize_text(title, 80) or "TAMS"
    safe_msg = _sanitize_text(message, 240)
    plat = (platform_name or sys.platform).lower()

    if dry_run:
        return {
            "ok": True,
            "sent": True,
            "dry_run": True,
            "platform": plat,
            "title": safe_title,
            "message": safe_msg,
        }

    try:
        if plat == "win32":
            ps = _powershell_exe()
            if not ps:
                return {"ok": False, "sent": False, "unsupported": True, "status_code": 501, "error": "PowerShell unavailable."}
            env = os.environ.copy()
            env["TAMS_NOTIF_TITLE"] = safe_title
            env["TAMS_NOTIF_BODY"] = safe_msg
            subprocess.Popen(
                [ps, "-NoProfile", "-WindowStyle", "Hidden", "-Command", _WIN_NOTIF_SCRIPT],
                env=env,
                shell=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return {"ok": True, "sent": True, "platform": plat}

        if plat == "darwin" and shutil.which("osascript"):
            script = f'display notification "{safe_msg.replace(chr(34), chr(39))}" with title "{safe_title.replace(chr(34), chr(39))}"'
            subprocess.Popen(["osascript", "-e", script], shell=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "sent": True, "platform": plat}

        if shutil.which("notify-send"):
            subprocess.Popen(["notify-send", safe_title, safe_msg], shell=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "sent": True, "platform": plat}

        return {
            "ok": False,
            "sent": False,
            "unsupported": True,
            "status_code": 501,
            "error": "Native notifications are not supported on this platform; browser notifications remain available.",
        }
    except OSError as exc:
        return {
            "ok": False,
            "sent": False,
            "status_code": 500,
            "error": redact_secrets(f"{type(exc).__name__}: {exc}"),
        }


def start_windows_tray_helper(
    url: str,
    *,
    downloads_dir: Path,
    server_pid: int,
) -> subprocess.Popen[bytes] | None:
    """Start optional Windows system tray helper icon (returns ``None`` if unsupported)."""
    if sys.platform != "win32":
        return None
    ps = _powershell_exe()
    if not ps:
        return None
    env = os.environ.copy()
    env["TAMS_TRAY_URL"] = url
    env["TAMS_TRAY_DOWNLOADS"] = str(downloads_dir)
    env["TAMS_TRAY_PID"] = str(server_pid)
    try:
        return subprocess.Popen(
            [ps, "-NoProfile", "-WindowStyle", "Hidden", "-Command", _WIN_TRAY_SCRIPT],
            env=env,
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
