"""Versioned, validated local application settings store for TAMS Phase 16.

Stores non-secret user preferences atomically in JSON (no tokens, webhook URLs,
or file contents):
  - ``default_scheduler``: ``"tams"`` | ``"rr"``
  - ``preferred_chunk_size_bytes``: positive integer within allowlisted sizes
  - ``theme``: ``"dark"`` | ``"light"`` | ``"system"``
  - ``output_dir``: optional custom output directory (``""`` = default ``tams_ui_runs/``)
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from tams.adapters.relay_adapter import validate_relay_url
from tams.security import redact_secrets

SETTINGS_SCHEMA_VERSION = "1.0"

ALLOWED_SCHEDULERS: tuple[str, ...] = ("tams", "rr")
ALLOWED_THEMES: tuple[str, ...] = ("dark", "light", "system")
ALLOWED_LOCALES: tuple[str, ...] = ("en", "ur-Latn")
ALLOWED_LIBRARY_VIEWS: tuple[str, ...] = ("list", "grid")
ALLOWED_DENSITIES: tuple[str, ...] = ("comfortable", "compact")
ALLOWED_REDUCED_MOTION: tuple[str, ...] = ("system", "reduce", "normal")
ALLOWED_AVAILABILITY_INTERVAL_MINUTES: tuple[int, ...] = (15, 60, 360, 1440)
ALL_CHUNK_SIZE_CHOICES: tuple[tuple[int, str], ...] = (
    (262_144, "256 KiB (demo / fast)"),
    (1_048_576, "1 MiB"),
    (4_194_304, "4 MiB"),
    (8_388_608, "8 MiB (Discord provisional)"),
    (15_728_640, "15 MiB (Telegram provisional)"),
    (16_777_216, "16 MiB (Cloudflare R2)"),
)
PROVIDER_MAX_CHUNK_BYTES: dict[str, int] = {
    "discord": 8 * 1024 * 1024,
    "telegram": 15 * 1024 * 1024,
    "r2": 16 * 1024 * 1024,
    "mock": 16 * 1024 * 1024,
}
_FORBIDDEN_KEY_MARKERS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "webhook",
    "api_key",
    "access_key",
    "authorization",
)


MAX_RECENT_DIRS = 5


def default_settings() -> dict[str, Any]:
    """Return a fresh copy of documented Phase 16 defaults."""
    return {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "default_scheduler": "tams",
        "preferred_chunk_size_bytes": 262_144,
        "theme": "dark",
        "output_dir": "",
        "recent_output_dirs": [],
        "desktop_notifications": False,
        "locale": "en",
        "library_view": "list",
        "density": "comfortable",
        "reduced_motion": "system",
        "keyboard_shortcuts_enabled": True,
        "onboarding_completed": False,
        "availability_check_enabled": False,
        "availability_check_interval_minutes": 60,
        "availability_stale_after_minutes": 1440,
        "relay_url": "",
    }


def provider_chunk_choices(destinations: list[str] | None = None) -> dict[str, Any]:
    """Return chunk-size choices constrained by the selected destinations."""
    caps: list[int] = []
    for item in destinations or []:
        prov = str(item).split(":", 1)[0].strip().lower()
        if prov in PROVIDER_MAX_CHUNK_BYTES:
            caps.append(PROVIDER_MAX_CHUNK_BYTES[prov])
    effective_cap = min(caps) if caps else max(PROVIDER_MAX_CHUNK_BYTES.values())
    choices = [
        {"bytes": size, "label": label}
        for size, label in ALL_CHUNK_SIZE_CHOICES
        if size <= effective_cap
    ]
    return {"max_chunk_bytes": effective_cap, "chunk_sizes": choices}


def validate_settings(
    raw: dict[str, Any],
    *,
    destinations: list[str] | None = None,
) -> dict[str, Any]:
    """Validate incoming settings dict strictly without silently coercing bad values."""
    if not isinstance(raw, dict):
        raise ValueError("Settings payload must be a JSON object.")

    for key in raw.keys():
        kl = str(key).lower()
        for marker in _FORBIDDEN_KEY_MARKERS:
            if marker in kl:
                raise ValueError(f"Secret-like key {key!r} is forbidden in application settings.")

    defaults = default_settings()

    scheduler = str(raw.get("default_scheduler", defaults["default_scheduler"])).strip().lower()
    if scheduler not in ALLOWED_SCHEDULERS:
        raise ValueError(
            f"Invalid default_scheduler {scheduler!r}; expected one of {ALLOWED_SCHEDULERS}."
        )

    theme = str(raw.get("theme", defaults["theme"])).strip().lower()
    if theme not in ALLOWED_THEMES:
        raise ValueError(f"Invalid theme {theme!r}; expected one of {ALLOWED_THEMES}.")

    chunk_raw = raw.get("preferred_chunk_size_bytes", defaults["preferred_chunk_size_bytes"])
    if isinstance(chunk_raw, bool) or not isinstance(chunk_raw, (int, str)):
        raise ValueError("preferred_chunk_size_bytes must be a positive integer.")
    try:
        chunk_bytes = int(chunk_raw)
    except ValueError as exc:
        raise ValueError("preferred_chunk_size_bytes must be an integer.") from exc

    cap_info = provider_chunk_choices(destinations)
    max_allowed = cap_info["max_chunk_bytes"]
    if chunk_bytes <= 0 or chunk_bytes > max_allowed:
        raise ValueError(
            f"preferred_chunk_size_bytes ({chunk_bytes}) must be between 1 and {max_allowed} bytes "
            f"for the selected provider(s)."
        )

    out_dir_raw = raw.get("output_dir", defaults["output_dir"])
    if not isinstance(out_dir_raw, str):
        raise ValueError("output_dir must be a string.")
    out_dir = out_dir_raw.strip()
    if "\x00" in out_dir:
        raise ValueError("output_dir contains a null byte.")
    if out_dir and ".." in Path(out_dir).parts:
        raise ValueError("Path traversal ('..') is rejected in output_dir.")
    if redact_secrets(out_dir) != out_dir:
        raise ValueError("output_dir appears to contain a credential/URL pattern.")

    desk_raw = raw.get("desktop_notifications", defaults["desktop_notifications"])
    if not isinstance(desk_raw, bool):
        raise ValueError("desktop_notifications must be a boolean.")

    loc_raw = str(raw.get("locale", defaults["locale"])).strip()
    if loc_raw not in ALLOWED_LOCALES:
        raise ValueError(f"Invalid locale {loc_raw!r}; expected one of {ALLOWED_LOCALES}.")

    lib_view = str(raw.get("library_view", defaults["library_view"])).strip().lower()
    if lib_view not in ALLOWED_LIBRARY_VIEWS:
        raise ValueError(
            f"Invalid library_view {lib_view!r}; expected one of {ALLOWED_LIBRARY_VIEWS}."
        )

    density = str(raw.get("density", defaults["density"])).strip().lower()
    if density not in ALLOWED_DENSITIES:
        raise ValueError(
            f"Invalid density {density!r}; expected one of {ALLOWED_DENSITIES}."
        )

    reduced_motion = str(raw.get("reduced_motion", defaults["reduced_motion"])).strip().lower()
    if reduced_motion not in ALLOWED_REDUCED_MOTION:
        raise ValueError(
            f"Invalid reduced_motion {reduced_motion!r}; expected one of {ALLOWED_REDUCED_MOTION}."
        )

    shortcuts_raw = raw.get("keyboard_shortcuts_enabled", defaults["keyboard_shortcuts_enabled"])
    if not isinstance(shortcuts_raw, bool):
        raise ValueError("keyboard_shortcuts_enabled must be a boolean.")

    onb_raw = raw.get("onboarding_completed", defaults["onboarding_completed"])
    if not isinstance(onb_raw, bool):
        raise ValueError("onboarding_completed must be a boolean.")

    avail_enabled = raw.get("availability_check_enabled", defaults["availability_check_enabled"])
    if not isinstance(avail_enabled, bool):
        raise ValueError("availability_check_enabled must be a boolean.")

    avail_int_raw = raw.get(
        "availability_check_interval_minutes", defaults["availability_check_interval_minutes"]
    )
    if isinstance(avail_int_raw, bool) or not isinstance(avail_int_raw, (int, str)):
        raise ValueError("availability_check_interval_minutes must be an integer.")
    try:
        avail_interval = int(avail_int_raw)
    except ValueError as exc:
        raise ValueError("availability_check_interval_minutes must be an integer.") from exc
    if avail_interval not in ALLOWED_AVAILABILITY_INTERVAL_MINUTES:
        raise ValueError(
            f"Invalid availability_check_interval_minutes {avail_interval!r}; "
            f"expected one of {ALLOWED_AVAILABILITY_INTERVAL_MINUTES}."
        )

    avail_stale_raw = raw.get(
        "availability_stale_after_minutes", defaults["availability_stale_after_minutes"]
    )
    if isinstance(avail_stale_raw, bool) or not isinstance(avail_stale_raw, (int, str)):
        raise ValueError("availability_stale_after_minutes must be an integer.")
    try:
        avail_stale = int(avail_stale_raw)
    except ValueError as exc:
        raise ValueError("availability_stale_after_minutes must be an integer.") from exc
    if avail_stale < 1 or avail_stale > 43_200:
        raise ValueError("availability_stale_after_minutes must be between 1 and 43200 minutes.")

    recent_raw = raw.get("recent_output_dirs", defaults["recent_output_dirs"])
    if not isinstance(recent_raw, list):
        raise ValueError("recent_output_dirs must be a list of folder strings.")
    recent_dirs: list[str] = []
    for item in recent_raw:
        if not isinstance(item, str):
            raise ValueError("recent_output_dirs entries must be strings.")
        cleaned = item.strip()
        if not cleaned:
            continue
        if "\x00" in cleaned or ".." in Path(cleaned).parts:
            raise ValueError("Path traversal ('..') rejected in recent_output_dirs.")
        if redact_secrets(cleaned) != cleaned:
            raise ValueError("recent_output_dirs entry appears to contain a credential/URL pattern.")
        if cleaned not in recent_dirs:
            recent_dirs.append(cleaned)
    recent_dirs = recent_dirs[:MAX_RECENT_DIRS]

    relay_url_raw = raw.get("relay_url", defaults["relay_url"])
    relay_url = validate_relay_url(relay_url_raw)

    return {
        "schema_version": SETTINGS_SCHEMA_VERSION,
        "default_scheduler": scheduler,
        "preferred_chunk_size_bytes": chunk_bytes,
        "theme": theme,
        "output_dir": out_dir,
        "recent_output_dirs": recent_dirs,
        "desktop_notifications": desk_raw,
        "locale": loc_raw,
        "library_view": lib_view,
        "density": density,
        "reduced_motion": reduced_motion,
        "keyboard_shortcuts_enabled": shortcuts_raw,
        "onboarding_completed": onb_raw,
        "availability_check_enabled": avail_enabled,
        "availability_check_interval_minutes": avail_interval,
        "availability_stale_after_minutes": avail_stale,
        "relay_url": relay_url,
    }


class SettingsStore:
    """Atomic, versioned local preferences store (zero secrets)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def load(self) -> dict[str, Any]:
        """Load persisted settings, or return documented defaults if absent."""
        with self._lock:
            if not self.path.is_file():
                return default_settings()
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                return validate_settings(raw)
            except (OSError, json.JSONDecodeError, ValueError):
                return default_settings()

    def _write_atomic(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(data, indent=2) + "\n").encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            dir=self.path.parent,
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise

    def save(
        self,
        raw: dict[str, Any],
        *,
        destinations: list[str] | None = None,
    ) -> dict[str, Any]:
        """Validate and atomically persist settings (never overwrites on error)."""
        validated = validate_settings(raw, destinations=destinations)
        with self._lock:
            self._write_atomic(validated)
        return validated

    def record_recent_output_dir(self, folder: str) -> dict[str, Any]:
        """Validate and prepend ``folder`` to ``recent_output_dirs``."""
        cleaned = folder.strip()
        if not cleaned:
            return self.load()
        cur = self.load()
        updated = [cleaned] + [d for d in cur.get("recent_output_dirs", []) if d != cleaned]
        cur["recent_output_dirs"] = updated[:MAX_RECENT_DIRS]
        return self.save(cur)

    def set_library_view(self, view: str) -> dict[str, Any]:
        """Validate and persist preferred Library layout (``list`` or ``grid``)."""
        cur = self.load()
        cur["library_view"] = view
        return self.save(cur)

    def set_onboarding_completed(self, completed: bool) -> dict[str, Any]:
        """Persist whether the user finished or dismissed the first-run guide."""
        if not isinstance(completed, bool):
            raise ValueError("onboarding_completed must be a boolean.")
        cur = self.load()
        cur["onboarding_completed"] = completed
        return self.save(cur)

    def set_theme(self, theme: str) -> dict[str, Any]:
        """Persist theme without overwriting other user preferences."""
        cur = self.load()
        cur["theme"] = theme
        return self.save(cur)

    def set_locale(self, locale: str) -> dict[str, Any]:
        """Persist locale without overwriting other user preferences."""
        cur = self.load()
        cur["locale"] = locale
        return self.save(cur)

    def set_density(self, density: str) -> dict[str, Any]:
        """Persist UI density (``comfortable`` or ``compact``) without wiping other settings."""
        cur = self.load()
        cur["density"] = density
        return self.save(cur)

    def set_reduced_motion(self, mode: str) -> dict[str, Any]:
        """Persist motion preference (``system``, ``reduce``, or ``normal``)."""
        cur = self.load()
        cur["reduced_motion"] = mode
        return self.save(cur)

    def set_keyboard_shortcuts_enabled(self, enabled: bool) -> dict[str, Any]:
        """Persist global keyboard shortcuts toggle without wiping other settings."""
        if not isinstance(enabled, bool):
            raise ValueError("keyboard_shortcuts_enabled must be a boolean.")
        cur = self.load()
        cur["keyboard_shortcuts_enabled"] = enabled
        return self.save(cur)

    def set_availability_schedule(
        self,
        *,
        enabled: bool,
        interval_minutes: int,
        stale_after_minutes: int | None = None,
    ) -> dict[str, Any]:
        """Persist optional scheduled availability check preferences."""
        if not isinstance(enabled, bool):
            raise ValueError("availability_check_enabled must be a boolean.")
        cur = self.load()
        cur["availability_check_enabled"] = enabled
        cur["availability_check_interval_minutes"] = interval_minutes
        if stale_after_minutes is not None:
            cur["availability_stale_after_minutes"] = stale_after_minutes
        return self.save(cur)

    def reset(self) -> dict[str, Any]:
        """Atomically restore documented defaults."""
        defaults = default_settings()
        with self._lock:
            self._write_atomic(defaults)
        return defaults
