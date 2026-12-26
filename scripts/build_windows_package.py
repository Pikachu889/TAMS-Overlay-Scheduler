"""Build a clean, secret-free portable Windows distribution bundle for TAMS Desktop."""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import sys
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR / "src"))

from tams import APP_NAME, RELEASE_DATE, __version__
from tams.security import redact_secrets

BUNDLE_NAME = f"tams-desktop-{__version__}-windows"
FORBIDDEN_NAMES = {"config.json", ".env", "tams_settings.json"}
FORBIDDEN_SUFFIXES = {".db", ".db-journal", ".pyc", ".pyo"}
TEXT_SUFFIXES = {".py", ".html", ".css", ".js", ".json", ".md", ".txt", ".bat", ".ps1"}

SECRET_PATTERNS = [
    re.compile(r"discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]{20,}"),
    re.compile(r"\b[MN][A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}\b"),
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"[0-9a-f]{32}\.r2\.cloudflarestorage\.com"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
]

LAUNCH_BAT = """@echo off
setlocal
set "APP_DIR=%~dp0"
set "VENV_PY=%APP_DIR%.venv\\Scripts\\python.exe"
if not exist "%VENV_PY%" (
  echo [TAMS] First-run setup: creating virtual environment and installing locked dependencies...
  where py >nul 2>&1
  if %errorlevel% equ 0 (
    py -3 -m venv "%APP_DIR%.venv"
  ) else (
    python -m venv "%APP_DIR%.venv"
  )
  if errorlevel 1 (
    echo [TAMS] ERROR: Python 3.10+ is required. Install Python from https://www.python.org/downloads/
    pause
    exit /b 1
  )
  "%VENV_PY%" -m pip install --disable-pip-version-check -r "%APP_DIR%requirements-lock.txt"
  if errorlevel 1 (
    echo [TAMS] ERROR: Dependency installation failed.
    pause
    exit /b 1
  )
)
set "PYTHONPATH=%APP_DIR%src"
"%VENV_PY%" -m tams.launcher %*
"""

LAUNCH_PS1 = """param(
  [int]$Port = 8765,
  [string]$DataDir = "",
  [switch]$NoBrowser,
  [switch]$Stop
)

$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $DataDir) {
  if ($env:TAMS_DATA_DIR) {
    $DataDir = $env:TAMS_DATA_DIR
  } elseif ($env:LOCALAPPDATA) {
    $DataDir = Join-Path $env:LOCALAPPDATA "TAMS"
  } else {
    $DataDir = Join-Path $HOME ".tams"
  }
}

$PidFile = Join-Path $DataDir "tams.pid"
if ($Stop) {
  if (Test-Path $PidFile) {
    $TargetPid = (Get-Content -Raw $PidFile).Trim()
    if ($TargetPid -match '^\\d+$') {
      Stop-Process -Id ([int]$TargetPid) -ErrorAction SilentlyContinue
      Write-Host "[TAMS] Sent stop signal to PID $TargetPid."
    }
    Remove-Item -Force -ErrorAction SilentlyContinue $PidFile
  } else {
    Write-Host "[TAMS] No running PID file found at $PidFile."
  }
  exit 0
}

$VenvPy = Join-Path $AppDir ".venv\\Scripts\\python.exe"
if (-not (Test-Path $VenvPy)) {
  Write-Host "[TAMS] First-run setup: creating virtual environment..."
  if (Get-Command py -ErrorAction SilentlyContinue) {
    py -3 -m venv (Join-Path $AppDir ".venv")
  } else {
    python -m venv (Join-Path $AppDir ".venv")
  }
  & $VenvPy -m pip install --disable-pip-version-check -r (Join-Path $AppDir "requirements-lock.txt")
}

$env:PYTHONPATH = Join-Path $AppDir "src"
$LaunchArgs = @("-m", "tams.launcher", "--port", "$Port", "--data-dir", $DataDir)
if ($NoBrowser) { $LaunchArgs += "--no-browser" }
& $VenvPy @LaunchArgs
"""

STOP_BAT = """@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Launch-TAMS.ps1" -Stop %*
"""

INSTALL_MD = f"""# {APP_NAME} v{__version__} — Windows Install & Usage Guide

**Release Date:** {RELEASE_DATE}  
**Requires:** Windows 10/11 + Python 3.10+ (available on `PATH` or via `py -3`)

## Install
1. Extract `{BUNDLE_NAME}.zip` to a writable folder (for example, `C:\\Apps\\TAMS`).
2. *(Optional)* Verify archive integrity against `SHA256SUMS.txt`.
3. No real credentials are bundled. Offline `mock:*` destinations work immediately.

## Startup
- **Double-click:** `Launch-TAMS.bat` (first run creates `.venv` and installs locked packages from `requirements-lock.txt`).
- **PowerShell:** `.\\Launch-TAMS.ps1` (supports `-Port`, `-DataDir`, `-NoBrowser`).
- The app opens `http://127.0.0.1:8765` in your default browser.

## Shutdown
- Press `Ctrl+C` in the launcher window, or
- Double-click `Stop-TAMS.bat` (or run `.\\Launch-TAMS.ps1 -Stop`).

## User Data Directory
Settings, catalog database, manifests, and reconstructed outputs are stored separately from the app folder:
- Default: `%LOCALAPPDATA%\\TAMS` (override with `TAMS_DATA_DIR` or `--data-dir`).
  - `tams_settings.json` — user preferences
  - `tams_ui_history.db` — transfer catalog, batch queue, and activity timeline
  - `tams_ui_runs\\` — manifests, temporary chunks, and verified outputs
  - `config.json` — optional user-supplied live provider credentials (never bundled)

## Optional Live Providers
Copy `config.example.json` to `%LOCALAPPDATA%\\TAMS\\config.json` and fill in your team-owned Discord/R2/Telegram credentials locally. Never share or commit `config.json`.
"""

RELEASE_NOTES_MD = f"""# {APP_NAME} v{__version__} Release Notes

**Release Date:** {RELEASE_DATE}

## Highlights
- **Calm Workspace UI & Navigation (Phases 34–38, 42):** Warm neutral Light theme, slate Dark theme (plus darker Admin workspace), sticky sidebar with brand mark and breadcrumb navigation, consistent stroke icons, accessible modal dialogs replacing native browser prompts, calm auto-dismissing toasts, skeleton loading placeholders, and Windows DPI-friendly `rem` scaling (`html {{ font-size: 100%; }}`).
- **One-Click Download & Transfer Experience (Phases 39–40):** Unified single `Download` action per file (reuses valid local SHA-256 verified copy, retrieves/verifies remotely if absent, protects existing files with overwrite confirmation, prevents duplicate concurrent downloads), per-file `.tx-card` progress cards, aggregate batch progress bar, live speed/ETA, retry controls, and cross-page sidebar progress indicator.
- **Refined File Library (Phase 41):** List and Grid views (persisted across restarts), quick filters (`All files`, `Recent`, `Favorites`, `Ready locally`, `Stored remotely`), inline favorite pinning, local image thumbnails in Grid view, unclipped fixed-position `⋯` context menus, tailored empty states, and plain-language File Details with collapsible technical metadata.
- **Cleaner Settings & Onboarding (Phase 43):** Dismissible/replayable first-run welcome guide with one-click **Try Guided Sample Upload**, plain-language destination explanations and unavailable hints, remembered preferred download folder with recent-folder chips, purpose-grouped Settings cards, non-clobbering theme/locale updates, confirmation dialog on **Reset to Defaults**, and **About TAMS** version/runtime details.
- **Professional Admin Workspace (Phase 44):** `GET /api/admin/summary`, concise 4-card Overview with separate local Uploaded/Downloaded/Hash-Verified byte strip, Providers table with availability badges and recorded usage, Experiments with mode scope badge and side-by-side TAMS vs Round-Robin cards (run-by-run table collapsible on demand), and Reports with synced filters and grouped byte-comparison SVG chart.
- **R2 Chunk-Key Collision Fix:** Scoped Cloudflare R2 object keys to `transfers/<transfer_id>/chunk_XXXXXXXX.bin` (backward compatible with older recorded manifest keys) and improved retrieval error reporting with chunk index, provider alias, and failure category.
- **Local Desktop Packaging:** Portable Windows zip with `Launch-TAMS.bat`, `Launch-TAMS.ps1`, `Stop-TAMS.bat`, isolated `%LOCALAPPDATA%\\TAMS` data directory, persistent local mock store across restarts, and `SHA256SUMS.txt`.

## Honest Limitations
- Discord and Telegram are chat platforms **not designed for storage** — no long-term retention or SLA guarantee.
- Live Telegram API (`api.telegram.org:443`) may be blocked in some networks (e.g., Pakistan); `TelegramBotAdapter` is verified in mock mode.
- User/Admin workspace separation is organizational only (no user accounts or role-based access control).
- Physical Windows DPI scaling (`100%`–`175%`), OS reduced-motion toggle, Windows Explorer Reveal, and installation on a bare Windows VM without preinstalled Python remain manual sign-off checks.
"""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


KNOWN_EXAMPLE_PLACEHOLDERS = (
    "https://YOUR_ACCOUNT_ID.r2.cloudflarestorage.com",
    "paste bot token",
    "insert bot token",
    "insert token",
)


def _verify_clean_bundle(bundle_dir: Path) -> None:
    for path in sorted(bundle_dir.rglob("*")):
        if path.is_dir():
            if path.name == "__pycache__":
                raise RuntimeError(f"Forbidden directory in bundle: {path}")
            continue
        if path.name in FORBIDDEN_NAMES or path.suffix.lower() in FORBIDDEN_SUFFIXES:
            raise RuntimeError(f"Forbidden file in bundle: {path}")
        if path.suffix.lower() in TEXT_SUFFIXES:
            text = path.read_text(encoding="utf-8", errors="ignore")
            scan_text = text
            if path.name == "config.example.json":
                for ph in KNOWN_EXAMPLE_PLACEHOLDERS:
                    scan_text = scan_text.replace(ph, "")
            # SECRET_PATTERNS runs on every text file including .py sources.
            # redact_secrets() runs on all non-.py assets/docs (since .py source
            # files legitimately contain words like "bot token" in docstrings/regexes).
            if path.suffix.lower() != ".py" and redact_secrets(scan_text) != scan_text:
                raise RuntimeError(f"redact_secrets flagged potential secret in {path}")
            for pat in SECRET_PATTERNS:
                if pat.search(scan_text):
                    raise RuntimeError(f"Secret regex matched in {path}")


def build_windows_package(*, out_dir: Path | None = None) -> tuple[Path, Path, int]:
    target_root = (out_dir or (ROOT_DIR / "dist")).resolve()
    target_root.mkdir(parents=True, exist_ok=True)
    bundle_dir = target_root / BUNDLE_NAME
    zip_path = target_root / f"{BUNDLE_NAME}.zip"

    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    if zip_path.exists():
        zip_path.unlink()

    bundle_dir.mkdir(parents=True, exist_ok=True)

    # 1. Copy src/tams allowlisted assets & Python sources
    src_tams = ROOT_DIR / "src" / "tams"
    dst_tams = bundle_dir / "src" / "tams"
    allowed_ui = {"ui_static.html", "ui_theme.css", "ui_shared.js", "locales.json"}
    for item in sorted(src_tams.rglob("*")):
        if "__pycache__" in item.parts or item.is_dir():
            continue
        if item.suffix == ".py" or item.name in allowed_ui:
            rel = item.relative_to(src_tams)
            dest = dst_tams / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dest)

    # 2. Copy root lock/template files
    shutil.copy2(ROOT_DIR / "requirements-lock.txt", bundle_dir / "requirements-lock.txt")
    shutil.copy2(ROOT_DIR / "config.example.json", bundle_dir / "config.example.json")

    # 3. Copy saved read-only evaluation JSONs so Admin Experiments/Reports work out-of-the-box
    for eval_dir_name in ("phase8-output", "phase12-output", "phase23-output"):
        src_eval = ROOT_DIR / eval_dir_name
        if not src_eval.is_dir():
            continue
        for jf in sorted(src_eval.glob("*.json")):
            dest = bundle_dir / eval_dir_name / jf.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(jf, dest)

    # 4. Write launcher & release metadata files
    (bundle_dir / "VERSION.txt").write_text(
        f"app={APP_NAME}\nversion={__version__}\nrelease_date={RELEASE_DATE}\npython_min=3.10\n",
        encoding="utf-8",
    )
    (bundle_dir / "Launch-TAMS.bat").write_text(LAUNCH_BAT, encoding="utf-8", newline="\r\n")
    (bundle_dir / "Launch-TAMS.ps1").write_text(LAUNCH_PS1, encoding="utf-8", newline="\r\n")
    (bundle_dir / "Stop-TAMS.bat").write_text(STOP_BAT, encoding="utf-8", newline="\r\n")
    (bundle_dir / "INSTALL.md").write_text(INSTALL_MD, encoding="utf-8")
    (bundle_dir / "RELEASE_NOTES.md").write_text(RELEASE_NOTES_MD, encoding="utf-8")

    # 5. Secret & forbidden-file gate before hashing/zipping
    _verify_clean_bundle(bundle_dir)

    # 6. Write deterministic SHA256SUMS.txt
    files = sorted(p for p in bundle_dir.rglob("*") if p.is_file())
    sums_lines = [f"{_sha256_file(p)}  {p.relative_to(bundle_dir).as_posix()}" for p in files]
    sums_path = bundle_dir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    # 7. Create portable zip archive
    all_files = sorted(p for p in bundle_dir.rglob("*") if p.is_file())
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in all_files:
            zf.write(f, arcname=f"{BUNDLE_NAME}/{f.relative_to(bundle_dir).as_posix()}")

    return bundle_dir, zip_path, len(all_files)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build TAMS Desktop portable Windows bundle")
    parser.add_argument("--out-dir", default=None, help="Output directory (default: <repo>/dist)")
    args = parser.parse_args()
    out_dir = Path(args.out_dir) if args.out_dir else None
    bundle_dir, zip_path, count = build_windows_package(out_dir=out_dir)
    print(f"[PACKAGED] files={count} dir={bundle_dir}")
    print(f"[PACKAGED] zip={zip_path} size_bytes={zip_path.stat().st_size}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
