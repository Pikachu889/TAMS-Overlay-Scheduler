"""Release info and secret-free diagnostic report exports for TAMS Phase 58.

Uses only the Python standard library and existing ``tams`` modules.
Never includes provider credentials, webhook URLs, S3 keys, raw file contents,
or raw local folder paths in exported diagnostic reports.
"""

from __future__ import annotations

import platform
import sys
from typing import Any

from tams import (
    APP_NAME,
    RELEASE_CHANNEL,
    RELEASE_DATE,
    RELEASE_NOTES,
    UPDATE_POLICY,
    __version__,
)
from tams.desktop import desktop_capabilities
from tams.manifest import utc_now_iso
from tams.security import redact_secrets

DIAGNOSTIC_SCHEMA_VERSION = "1.0"

DIAGNOSTIC_EXCLUDED_ITEMS: tuple[str, ...] = (
    "config.json and all provider credentials (API keys, webhook URLs, S3 credentials)",
    "Raw file contents, bytes, and cached chunk payloads",
    "Local machine folder paths, custom output paths, and usernames",
    "Temporary staged uploads and unredacted error traces",
)

_FORBIDDEN_KEY_MARKERS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "webhook",
    "api_key",
    "access_key",
    "authorization",
    "private_key",
    "session_key",
)


def _sanitize_text(value: Any) -> str:
    return redact_secrets(str(value or ""))


def _assert_diagnostic_secret_free(value: Any, path: str = "root") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            kl = str(k).lower()
            for marker in _FORBIDDEN_KEY_MARKERS:
                if marker in kl:
                    raise ValueError(
                        f"Forbidden credential-like key {k!r} detected in diagnostics at {path}."
                    )
            _assert_diagnostic_secret_free(v, f"{path}.{k}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_diagnostic_secret_free(item, f"{path}[{idx}]")
    elif isinstance(value, str):
        if redact_secrets(value) != value:
            raise ValueError(
                f"Potential secret pattern detected in diagnostics at {path}."
            )


def build_release_info() -> dict[str, Any]:
    """Return secret-free application version, update policy, and release notes."""
    notes = [
        {
            "version": str(entry["version"]),
            "date": str(entry["date"]),
            "title": str(entry["title"]),
            "highlights": [str(h) for h in entry.get("highlights", ())],
        }
        for entry in RELEASE_NOTES
    ]
    return {
        "app": APP_NAME,
        "version": __version__,
        "release_date": RELEASE_DATE,
        "release_channel": RELEASE_CHANNEL,
        "python_version": platform.python_version(),
        "platform": platform.system(),
        "architecture": platform.machine(),
        "mode": "Local zero-secret service",
        "update_policy": UPDATE_POLICY,
        "release_notes": notes,
    }


def build_diagnostic_report(service: Any) -> dict[str, Any]:
    """Build a structured, secret-free diagnostic report for user support/debugging."""
    cfg = service.settings_store.load()
    recent_dirs = cfg.get("recent_output_dirs") or []
    settings_summary = {
        "schema_version": str(cfg.get("schema_version") or "1.0"),
        "default_scheduler": str(cfg.get("default_scheduler") or "tams"),
        "preferred_chunk_size_bytes": int(cfg.get("preferred_chunk_size_bytes") or 0),
        "theme": str(cfg.get("theme") or "dark"),
        "locale": str(cfg.get("locale") or "en"),
        "library_view": str(cfg.get("library_view") or "list"),
        "density": str(cfg.get("density") or "comfortable"),
        "reduced_motion": str(cfg.get("reduced_motion") or "system"),
        "keyboard_shortcuts_enabled": bool(cfg.get("keyboard_shortcuts_enabled", True)),
        "desktop_notifications": bool(cfg.get("desktop_notifications", False)),
        "onboarding_completed": bool(cfg.get("onboarding_completed", False)),
        "custom_output_dir_configured": bool(str(cfg.get("output_dir") or "").strip()),
        "recent_output_dirs_count": len(recent_dirs) if isinstance(recent_dirs, list) else 0,
    }

    overview = service.get_storage_overview()
    cat_info = overview.get("catalog") or {}
    local_disk = overview.get("local_disk") or {}
    local_cache = overview.get("local_cache") or {}

    rows = service.history.query(limit=5000)
    by_state: dict[str, int] = {}
    for row in rows:
        st = str(row.get("state") or "unknown").lower()
        by_state[st] = by_state.get(st, 0) + 1

    providers_clean: list[dict[str, Any]] = []
    for p in overview.get("providers") or []:
        providers_clean.append(
            {
                "provider": str(p.get("provider") or "unknown"),
                "label": _sanitize_text(p.get("label") or p.get("provider") or "unknown"),
                "status": str(p.get("status") or "unavailable"),
                "ready_destinations": int(p.get("ready_destinations") or 0),
                "total_destinations": int(p.get("total_destinations") or 0),
                "file_count": int(p.get("file_count") or 0),
                "recorded_chunks": int(p.get("recorded_chunks") or 0),
                "recorded_bytes": int(p.get("recorded_bytes") or 0),
                "capacity_reported": bool(p.get("capacity_reported", False)),
            }
        )

    raw_events = service.activity.list_events(limit=25)
    recent_activity: list[dict[str, Any]] = []
    for ev in raw_events:
        recent_activity.append(
            {
                "timestamp": str(ev.get("created_at") or ev.get("timestamp") or ""),
                "event_type": str(ev.get("event_type") or ""),
                "transfer_id": str(ev.get("transfer_id") or ""),
                "verified": bool(ev.get("verified", False)),
                "message": _sanitize_text(ev.get("message") or ""),
            }
        )

    caps_raw = desktop_capabilities()
    desktop_caps = {
        "os": str(caps_raw.get("os") or platform.system()),
        "native_notifications_supported": bool(caps_raw.get("native_notifications_supported", False)),
        "tray_supported": bool(caps_raw.get("tray_supported", False)),
        "file_manager_supported": bool(caps_raw.get("file_manager_supported", False)),
        "background_service": bool(caps_raw.get("background_service", True)),
    }

    report: dict[str, Any] = {
        "schema_version": DIAGNOSTIC_SCHEMA_VERSION,
        "generated_at": utc_now_iso(),
        "release": build_release_info(),
        "runtime": {
            "os": platform.system(),
            "os_release": platform.release(),
            "machine": platform.machine(),
            "python_version": platform.python_version(),
            "frozen": bool(getattr(sys, "frozen", False)),
            "desktop_capabilities": desktop_caps,
        },
        "settings_summary": settings_summary,
        "catalog": {
            "total_files": int(cat_info.get("total_files") or 0),
            "trashed_files": int(service.history.count_trash()),
            "collections_count": len(service.history.list_collections()),
            "active_transfers_count": len(service.active_transfer_ids()),
            "by_state": by_state,
            "total_recorded_bytes": int(cat_info.get("total_recorded_bytes") or 0),
            "local_cache_bytes": int(local_cache.get("reclaimable_bytes") or local_cache.get("total_bytes") or 0),
            "local_disk_free_bytes": (
                int(local_disk["free_bytes"])
                if local_disk.get("available_reported") and local_disk.get("free_bytes") is not None
                else None
            ),
        },
        "providers": providers_clean,
        "recent_activity": recent_activity,
        "trace_summary": (
            service.trace_store.summary()
            if getattr(service, "trace_store", None) is not None
            else {"buffered_entries": 0, "max_entries": 0}
        ),
        "privacy_guarantee": {
            "credentials_included": False,
            "excluded": list(DIAGNOSTIC_EXCLUDED_ITEMS),
        },
    }
    _assert_diagnostic_secret_free(report)
    return report


def format_diagnostic_text(report: dict[str, Any]) -> str:
    """Render a user-readable plain-text diagnostic report with privacy guarantee."""
    rel = report.get("release") or {}
    rt = report.get("runtime") or {}
    dc = rt.get("desktop_capabilities") or {}
    ss = report.get("settings_summary") or {}
    cat = report.get("catalog") or {}
    provs = report.get("providers") or []
    acts = report.get("recent_activity") or []
    priv = report.get("privacy_guarantee") or {}

    lines: list[str] = [
        "TAMS Desktop Diagnostic Report",
        "=" * 32,
        f"Application:     {rel.get('app', APP_NAME)} v{rel.get('version', __version__)}",
        f"Release Date:    {rel.get('release_date', RELEASE_DATE)}",
        f"Release Channel: {rel.get('release_channel', RELEASE_CHANNEL)}",
        f"Generated At:    {report.get('generated_at', '')}",
        f"Schema Version:  {report.get('schema_version', DIAGNOSTIC_SCHEMA_VERSION)}",
        "",
        "Runtime & Environment",
        "-" * 21,
        f"OS:              {rt.get('os', '')} {rt.get('os_release', '')} ({rt.get('machine', '')})",
        f"Python:          {rt.get('python_version', '')}",
        f"Packaged Binary: {'Yes' if rt.get('frozen') else 'No (source/venv)'}",
        f"Native Alerts:   {'Supported' if dc.get('native_notifications_supported') else 'Unavailable'}",
        f"Tray Helper:     {'Supported' if dc.get('tray_supported') else 'Unavailable'}",
        f"File Manager:    {'Supported' if dc.get('file_manager_supported') else 'Unavailable'}",
        "",
        "Preferences Summary",
        "-" * 19,
        f"Scheduler:       {ss.get('default_scheduler', 'tams')}",
        f"Chunk Size:      {ss.get('preferred_chunk_size_bytes', 0)} bytes",
        f"Theme / Density: {ss.get('theme', 'dark')} / {ss.get('density', 'comfortable')}",
        f"Reduced Motion:  {ss.get('reduced_motion', 'system')}",
        f"Locale:          {ss.get('locale', 'en')}",
        f"Shortcuts:       {'Enabled' if ss.get('keyboard_shortcuts_enabled') else 'Disabled'}",
        f"Desktop Alerts:  {'Enabled' if ss.get('desktop_notifications') else 'Disabled'}",
        f"Custom Folder:   {'Configured (path omitted)' if ss.get('custom_output_dir_configured') else 'Not set (default)'}",
        f"Recent Folders:  {ss.get('recent_output_dirs_count', 0)} saved (paths omitted)",
        "",
        "Catalog & Storage Health",
        "-" * 24,
        f"Active Files:    {cat.get('total_files', 0)}",
        f"Recycle Bin:     {cat.get('trashed_files', 0)}",
        f"Collections:     {cat.get('collections_count', 0)}",
        f"In Progress:     {cat.get('active_transfers_count', 0)}",
        f"Recorded Size:   {cat.get('total_recorded_bytes', 0)} bytes",
        f"Local Cache:     {cat.get('local_cache_bytes', 0)} bytes",
        f"Disk Free:       {cat.get('local_disk_free_bytes') if cat.get('local_disk_free_bytes') is not None else 'Unavailable'}",
    ]
    by_state = cat.get("by_state") or {}
    if by_state:
        state_str = ", ".join(f"{k}={v}" for k, v in sorted(by_state.items()))
        lines.append(f"By State:        {state_str}")

    lines.extend(["", "Providers (Secret-Free Readiness)", "-" * 33])
    if not provs:
        lines.append("No provider status entries available.")
    else:
        for p in provs:
            lines.append(
                f"- {p.get('label', p.get('provider'))} [{p.get('status')}]: "
                f"{p.get('ready_destinations', 0)}/{p.get('total_destinations', 0)} ready, "
                f"{p.get('file_count', 0)} file(s), "
                f"{p.get('recorded_chunks', 0)} chunk(s), "
                f"{p.get('recorded_bytes', 0)} bytes"
            )

    lines.extend(["", "Recent Activity (Redacted)", "-" * 26])
    if not acts:
        lines.append("No activity events recorded yet.")
    else:
        for a in acts:
            lines.append(
                f"- [{a.get('timestamp', '')}] {a.get('event_type', '')} "
                f"({a.get('transfer_id', '')}): {a.get('message', '')}"
            )

    lines.extend(["", "Privacy & Redaction Guarantee", "-" * 29, "Excluded from this report:"])
    for ex in priv.get("excluded") or DIAGNOSTIC_EXCLUDED_ITEMS:
        lines.append(f"- {ex}")

    text = "\n".join(lines) + "\n"
    if redact_secrets(text) != text:
        raise ValueError("Diagnostic report text triggered secret redaction safety check.")
    return text
