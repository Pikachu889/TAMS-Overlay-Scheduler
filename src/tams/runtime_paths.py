"""Frozen-safe runtime path resolution helpers (stdlib-only).

Supports running both from source checkout and from a PyInstaller ``--onefile``
bundle (where read-only bundled assets live under ``sys._MEIPASS``).
"""

from __future__ import annotations

import sys
from pathlib import Path


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller frozen executable."""
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Path:
    """Return root directory containing bundled read-only datasets."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def package_asset_dir() -> Path:
    """Return directory containing ``ui_static.html``, CSS, JS, locales, and ``assets/``."""
    if is_frozen():
        cand = bundle_root() / "tams"
        if cand.is_dir():
            return cand
    return Path(__file__).resolve().parent


def asset_path(rel: str) -> Path:
    """Resolve a path relative to ``package_asset_dir()``."""
    return package_asset_dir() / rel
