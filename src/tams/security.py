"""Centralized path validation, filename sanitization, redaction, and limits."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

MAX_GLOBAL_WORKERS = 16
MAX_PER_PROVIDER_WORKERS = 6

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_BAD_CHARS_RE = re.compile(r'[<>:"/\\|?*]')
_DISCORD_WEBHOOK_RE = re.compile(
    r"https?://(?:discord(?:app)?\.com)/api/(?:v\d+/)?webhooks/\d+/[A-Za-z0-9._-]+",
    re.IGNORECASE,
)
_TELEGRAM_URL_RE = re.compile(
    r"https?://api\.telegram\.org/(?:file/)?bot\d+:[A-Za-z0-9_-]+",
    re.IGNORECASE,
)
_TELEGRAM_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_SIGV4_CRED_RE = re.compile(r"(Credential=)[^/,\s]+")
_SIGV4_SIG_RE = re.compile(r"(Signature=)[0-9a-fA-F]+")
_AUTH_HDR_RE = re.compile(r"(Bot\s+)[A-Za-z0-9._-]+", re.IGNORECASE)

_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def sanitize_filename(name: str, *, max_length: int = 180) -> str:
    """Validate and return a safe single-segment filename (no traversal)."""
    if not isinstance(name, str):
        raise ValueError("Filename must be a string.")
    if "\x00" in name:
        raise ValueError("Filename contains null byte.")
    if ".." in Path(name).parts or "/" in name or "\\" in name:
        raise ValueError(f"Path traversal or separator rejected in filename: {name!r}")

    cleaned = _CONTROL_CHAR_RE.sub("", name).strip()
    cleaned = _WINDOWS_BAD_CHARS_RE.sub("_", cleaned).strip(" .")
    if not cleaned:
        raise ValueError("Filename is empty after sanitization.")
    if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"Reserved OS filename rejected: {name!r}")
    if len(cleaned) > max_length:
        stem = Path(cleaned).stem[: max(1, max_length - len(Path(cleaned).suffix))]
        cleaned = f"{stem}{Path(cleaned).suffix}"
    return cleaned


def resolve_safe_child(base_dir: Path, filename: str) -> Path:
    """Resolve ``filename`` strictly inside ``base_dir`` or raise ``ValueError``."""
    safe_name = sanitize_filename(filename)
    base_resolved = base_dir.resolve()
    candidate = (base_resolved / safe_name).resolve()
    try:
        candidate.relative_to(base_resolved)
    except ValueError as exc:
        raise ValueError(f"Resolved path escapes base directory: {filename!r}") from exc
    if candidate == base_resolved:
        raise ValueError("Resolved path must refer to a file inside base directory.")
    return candidate


def clamp_workers(requested: int, *, hard_max: int = MAX_GLOBAL_WORKERS) -> int:
    """Clamp requested async worker count to ``[1, hard_max]``."""
    if requested <= 0:
        raise ValueError(f"Worker count must be positive, got {requested}")
    return min(requested, hard_max)


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Redact known credential patterns and caller-supplied secrets from text."""
    out = text
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "<REDACTED>")
    out = _DISCORD_WEBHOOK_RE.sub("<REDACTED_DISCORD_WEBHOOK>", out)
    out = _TELEGRAM_URL_RE.sub("https://api.telegram.org/bot<REDACTED>", out)
    out = _TELEGRAM_TOKEN_RE.sub("<REDACTED_TELEGRAM_TOKEN>", out)
    out = _BEARER_RE.sub(r"\1<REDACTED>", out)
    out = _AUTH_HDR_RE.sub(r"\1<REDACTED>", out)
    out = _SIGV4_CRED_RE.sub(r"\1<REDACTED>", out)
    out = _SIGV4_SIG_RE.sub(r"\1<REDACTED>", out)
    return out
