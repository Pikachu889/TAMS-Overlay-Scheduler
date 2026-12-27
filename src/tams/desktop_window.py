"""Lightweight Windows Edge WebView2 desktop window host (pywebview wrapper).

Degrades cleanly when WebView2 Runtime or ``pywebview`` is unavailable (returning
``(False, reason)`` so the launcher can fall back to the default browser offline).
Zero secrets stored or logged.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

_WEBVIEW2_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
_REG_SUBKEYS = (
    rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_GUID}",
    rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{_WEBVIEW2_GUID}",
)

DEFAULT_WIDTH = 1366
DEFAULT_HEIGHT = 820
MIN_WIDTH = 900
MIN_HEIGHT = 620
MAX_WIDTH = 3840
MAX_HEIGHT = 2160


def detect_webview2_runtime() -> dict[str, Any]:
    """Detect whether Microsoft Edge WebView2 Runtime and pywebview are usable."""
    if str(os.environ.get("TAMS_SIMULATE_NO_WEBVIEW2", "")).strip() in ("1", "true", "yes"):
        return {
            "available": False,
            "runtime_installed": False,
            "pywebview_installed": False,
            "version": None,
            "reason": "Simulated missing WebView2 Runtime (TAMS_SIMULATE_NO_WEBVIEW2=1).",
        }

    pywebview_ok = False
    try:
        import webview  # noqa: F401

        pywebview_ok = True
    except Exception:
        pywebview_ok = False

    if sys.platform != "win32":
        return {
            "available": False,
            "runtime_installed": False,
            "pywebview_installed": pywebview_ok,
            "version": None,
            "reason": "Edge WebView2 desktop window host is Windows-only.",
        }

    version: str | None = None
    try:
        import winreg

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in _REG_SUBKEYS:
                try:
                    with winreg.OpenKey(hive, sub) as key:
                        val, _ = winreg.QueryValueEx(key, "pv")
                        if val and str(val).strip() not in ("", "0.0.0.0"):
                            version = str(val).strip()
                            break
                except OSError:
                    continue
            if version:
                break
    except Exception:
        version = None

    runtime_ok = bool(version)
    if not runtime_ok:
        reason = (
            "Microsoft Edge WebView2 Runtime is not installed on this machine. "
            "Install the Microsoft Edge WebView2 Evergreen Standalone Installer when online, "
            "or continue using TAMS in your default browser."
        )
    elif not pywebview_ok:
        reason = "pywebview window host package is not available in this environment."
    else:
        reason = "Ready"

    return {
        "available": bool(runtime_ok and pywebview_ok),
        "runtime_installed": runtime_ok,
        "pywebview_installed": pywebview_ok,
        "version": version,
        "reason": reason,
    }


def _clamp_bounds(raw: dict[str, Any]) -> dict[str, int]:
    try:
        w = int(raw.get("width", DEFAULT_WIDTH))
    except (TypeError, ValueError):
        w = DEFAULT_WIDTH
    try:
        h = int(raw.get("height", DEFAULT_HEIGHT))
    except (TypeError, ValueError):
        h = DEFAULT_HEIGHT
    w = max(MIN_WIDTH, min(w, MAX_WIDTH))
    h = max(MIN_HEIGHT, min(h, MAX_HEIGHT))
    out: dict[str, int] = {"width": w, "height": h}
    for k, lo, hi in (("x", -100, 3840), ("y", -100, 2160)):
        if k in raw and raw[k] is not None:
            try:
                val = int(raw[k])
                if lo <= val <= hi:
                    out[k] = val
            except (TypeError, ValueError):
                pass
    return out


def load_window_bounds(path: Path) -> dict[str, int]:
    """Load clamped window bounds from ``window_state.json`` (safe defaults if absent/corrupt)."""
    if not path.is_file():
        return {"width": DEFAULT_WIDTH, "height": DEFAULT_HEIGHT}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return _clamp_bounds(data)
    except (OSError, json.JSONDecodeError):
        pass
    return {"width": DEFAULT_WIDTH, "height": DEFAULT_HEIGHT}


def save_window_bounds(path: Path, bounds: dict[str, Any]) -> None:
    """Persist clamped window bounds atomically."""
    clean = _clamp_bounds(bounds)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".tams_win_", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(clean, fh, indent=2)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    except OSError:
        pass


def launch_desktop_window(
    url: str,
    *,
    title: str,
    icon_path: Path | None = None,
    bounds_path: Path | None = None,
    on_closing: Callable[[], None] | None = None,
) -> tuple[bool, str]:
    """Open ``url`` in a native Edge WebView2 window and block until closed.

    Returns ``(True, "closed")`` on normal window lifecycle or ``(False, reason)``
    if WebView2 / pywebview cannot initialize (so callers fall back to a browser).
    """
    info = detect_webview2_runtime()
    if not info["available"]:
        return False, str(info["reason"])

    try:
        import webview
    except Exception as exc:
        return False, f"Failed to import pywebview ({type(exc).__name__}: {exc})."

    bounds = load_window_bounds(bounds_path) if bounds_path else {"width": DEFAULT_WIDTH, "height": DEFAULT_HEIGHT}
    kwargs: dict[str, Any] = {
        "title": title,
        "url": url,
        "width": bounds["width"],
        "height": bounds["height"],
        "min_size": (MIN_WIDTH, MIN_HEIGHT),
        "resizable": True,
        "text_select": True,
    }
    if "x" in bounds and "y" in bounds:
        kwargs["x"] = bounds["x"]
        kwargs["y"] = bounds["y"]

    try:
        win = webview.create_window(**kwargs)

        def _handle_closing() -> None:
            if bounds_path is not None:
                try:
                    save_window_bounds(
                        bounds_path,
                        {
                            "width": getattr(win, "width", bounds["width"]),
                            "height": getattr(win, "height", bounds["height"]),
                            "x": getattr(win, "x", None),
                            "y": getattr(win, "y", None),
                        },
                    )
                except Exception:
                    pass
            if callable(on_closing):
                try:
                    on_closing()
                except Exception:
                    pass

        win.events.closing += _handle_closing

        def _register_native_dnd() -> None:
            try:
                from webview.dom import DOMEventHandler

                def _on_native_drop(e: Any) -> None:
                    try:
                        dt = (e or {}).get("dataTransfer") if isinstance(e, dict) else None
                        raw_files = (dt or {}).get("files") if isinstance(dt, dict) else None
                        if not isinstance(raw_files, list) or not raw_files:
                            return
                        items: list[dict[str, Any]] = []
                        for rf in raw_files:
                            if not isinstance(rf, dict):
                                continue
                            fp_raw = str(rf.get("pywebviewFullPath") or "").strip()
                            if not fp_raw:
                                continue
                            p = Path(fp_raw)
                            if p.is_file():
                                items.append(
                                    {
                                        "filename": p.name,
                                        "size_bytes": p.stat().st_size,
                                        "source_path": str(p),
                                    }
                                )
                        if items:
                            payload_js = json.dumps(items)
                            win.evaluate_js(
                                f"window._tamsAcceptNativeDrop && window._tamsAcceptNativeDrop({payload_js})"
                            )
                    except Exception:
                        pass

                win.dom.document.events.drop += DOMEventHandler(
                    _on_native_drop, prevent_default=False, stop_propagation=False
                )
            except Exception:
                pass

        try:
            win.events.loaded += _register_native_dnd
        except Exception:
            pass

        try:
            webview.settings["ALLOW_DOWNLOADS"] = True
        except Exception:
            pass

        start_kwargs: dict[str, Any] = {"gui": "edgechromium", "private_mode": False}
        if icon_path is not None and icon_path.is_file():
            start_kwargs["icon"] = str(icon_path)
        webview.start(**start_kwargs)
        return True, "closed"
    except Exception as exc:
        return False, f"WebView2 window failed to start ({type(exc).__name__}: {exc})."
