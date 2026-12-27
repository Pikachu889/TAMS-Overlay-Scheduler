# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for standalone Windows x64 TAMS.exe (onefile + WebView2).

Build via:
    .\\.venv\\Scripts\\python.exe scripts/build_windows_exe.py

Outputs to a fresh temporary directory by default (never overwrites dist/).
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(SPECPATH).resolve()
SRC = ROOT / "src"
TAMS_PKG = SRC / "tams"

# Explicit allowlist of read-only bundled UI assets, brand media, and saved datasets
DATAS = [
    (str(TAMS_PKG / "ui_static.html"), "tams"),
    (str(TAMS_PKG / "ui_theme.css"), "tams"),
    (str(TAMS_PKG / "ui_shared.js"), "tams"),
    (str(TAMS_PKG / "locales.json"), "tams"),
    (str(TAMS_PKG / "assets" / "tams.ico"), "tams/assets"),
    (str(TAMS_PKG / "assets" / "tams_logo.png"), "tams/assets"),
    (str(TAMS_PKG / "assets" / "startup_splash.mp4"), "tams/assets"),
    (str(ROOT / "config.example.json"), "."),
]

for rel in (
    "phase4-output/summary_comparison.csv",
    "phase8-output/matrix_results.json",
    "phase12-output/simulation_runs.csv",
    "phase23-output/adaptive_summary.json",
    "phase65-output/data/ablation_summary.json",
):
    candidate = ROOT / rel
    if candidate.is_file():
        DATAS.append((str(candidate), str(Path(rel).parent.as_posix())))

VERSION_FILE = os.environ.get("TAMS_PYI_VERSION_FILE") or None
RELAY_CONFIG_FILE = os.environ.get("TAMS_PYI_RELAY_CONFIG") or None
if RELAY_CONFIG_FILE and Path(RELAY_CONFIG_FILE).is_file():
    DATAS.append((RELAY_CONFIG_FILE, "."))
ICON_FILE = str(TAMS_PKG / "assets" / "tams.ico")

HIDDEN_IMPORTS = [
    "tams",
    "tams.runtime_paths",
    "tams.desktop_window",
    "tams.tracing",
    "tams.idempotency",
    "tams.fair_scheduler",
    "tams.replication",
    "tams.adapters.discord_adapter",
    "tams.adapters.r2_s3_adapter",
    "tams.adapters.relay_adapter",
    "tams.adapters.telegram_adapter",
    "webview",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "clr",
    "clr_loader",
    "pythonnet",
]

EXCLUDES = [
    "matplotlib",
    "pandas",
    "numpy",
    "PIL",
    "pytest",
    "tkinter",
    "unittest",
]

a = Analysis(
    [str(TAMS_PKG / "launcher.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=DATAS,
    hiddenimports=HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="TAMS",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    # console=True keeps --version, --help, --setup-admin, and --no-browser stdout working.
    # launcher.py hides the console automatically when opening the native WebView2 window.
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch="x86_64",
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON_FILE if Path(ICON_FILE).is_file() else None,
    version=VERSION_FILE if (VERSION_FILE and Path(VERSION_FILE).is_file()) else None,
)
