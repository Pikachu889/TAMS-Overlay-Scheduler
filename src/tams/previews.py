"""Safe local preview classification and read-only archive inspection (Phase 14).

Uses only Python standard library modules (no new dependencies). Enforces an
explicit format allowlist, strict base-directory containment, and read-only
archive listing (never calls ``extract`` or ``extractall``).
"""

from __future__ import annotations

import tarfile
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

IMAGE_MIMES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}
PDF_MIMES: dict[str, str] = {".pdf": "application/pdf"}
AUDIO_MIMES: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
}
VIDEO_MIMES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
}
TEXT_EXTS: frozenset[str] = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".csv",
        ".tsv",
        ".json",
        ".log",
        ".yaml",
        ".yml",
        ".xml",
        ".ini",
        ".cfg",
        ".toml",
        ".py",
        ".js",
        ".ts",
        ".css",
        ".html",
        ".htm",
        ".sh",
        ".bat",
        ".ps1",
        ".sql",
    }
)
ARCHIVE_EXTS: frozenset[str] = frozenset({".zip", ".tar", ".tgz", ".gz"})
MAX_ARCHIVE_ENTRIES = 100
MAX_TEXT_PREVIEW_BYTES = 262_144


def _normalized_ext(filename: str) -> str:
    lower = filename.lower()
    if lower.endswith(".tar.gz"):
        return ".tar.gz"
    return Path(lower).suffix


def classify_file(filename: str) -> dict[str, str]:
    """Return icon, human category, allowlisted preview_kind, and MIME type."""
    ext = _normalized_ext(filename)
    if ext in IMAGE_MIMES:
        return {"icon": "🖼️", "category": "image", "preview_kind": "image", "mime_type": IMAGE_MIMES[ext]}
    if ext in PDF_MIMES:
        return {"icon": "📄", "category": "pdf", "preview_kind": "pdf", "mime_type": PDF_MIMES[ext]}
    if ext in AUDIO_MIMES:
        return {"icon": "🎵", "category": "audio", "preview_kind": "audio", "mime_type": AUDIO_MIMES[ext]}
    if ext in VIDEO_MIMES:
        return {"icon": "🎬", "category": "video", "preview_kind": "video", "mime_type": VIDEO_MIMES[ext]}
    if ext in TEXT_EXTS:
        return {
            "icon": "📝",
            "category": "text",
            "preview_kind": "text",
            "mime_type": "text/plain; charset=utf-8",
        }
    if ext == ".tar.gz" or ext in ARCHIVE_EXTS:
        return {"icon": "🗜️", "category": "archive", "preview_kind": "archive", "mime_type": "application/octet-stream"}
    return {"icon": "📦", "category": "file", "preview_kind": "none", "mime_type": "application/octet-stream"}


def is_safe_preview_path(
    output_path: str | Path,
    allowed_root: Path,
    *,
    extra_roots: Sequence[Path] | None = None,
) -> Path | None:
    """Return resolved path only if it exists and stays inside managed roots."""
    raw = str(output_path)
    if not raw or "\x00" in raw or ".." in Path(raw).parts:
        return None
    try:
        candidate = Path(raw).resolve()
        roots = [allowed_root.resolve()]
        if extra_roots:
            for r in extra_roots:
                try:
                    roots.append(Path(r).resolve())
                except (OSError, ValueError):
                    continue
        if not any(_is_within_root(candidate, root) for root in roots):
            return None
    except (OSError, ValueError):
        return None
    if not candidate.is_file():
        return None
    return candidate


def _is_within_root(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def read_text_preview(
    file_path: Path,
    *,
    max_bytes: int = MAX_TEXT_PREVIEW_BYTES,
) -> dict[str, Any]:
    """Read a bounded UTF-8 text preview without loading large files into memory."""
    total_bytes = file_path.stat().st_size
    limit = max(1, int(max_bytes))
    with file_path.open("rb") as handle:
        raw = handle.read(limit + 1)
    truncated = len(raw) > limit
    sample = raw[:limit]
    if b"\x00" in sample:
        return {
            "is_binary": True,
            "text": "",
            "total_bytes": total_bytes,
            "shown_bytes": 0,
            "truncated": False,
            "line_count": 0,
        }
    text = sample.decode("utf-8", errors="replace")
    line_count = text.count("\n") + (1 if text else 0)
    return {
        "is_binary": False,
        "text": text,
        "total_bytes": total_bytes,
        "shown_bytes": len(sample),
        "truncated": truncated,
        "line_count": line_count,
    }


def parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse a single HTTP byte Range header against ``file_size``."""
    if file_size <= 0 or not range_header:
        return None
    hdr = range_header.strip()
    if not hdr.lower().startswith("bytes="):
        return None
    spec = hdr[6:].strip()
    if not spec or "," in spec or "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    start_s = start_s.strip()
    end_s = end_s.strip()
    try:
        if not start_s:
            # Suffix range: bytes=-N
            suffix = int(end_s)
            if suffix <= 0:
                return None
            length = min(suffix, file_size)
            return (file_size - length, file_size - 1)
        start = int(start_s)
        if start < 0 or start >= file_size:
            return None
        if not end_s:
            return (start, file_size - 1)
        end = int(end_s)
        if end < start:
            return None
        return (start, min(end, file_size - 1))
    except ValueError:
        return None


def inspect_archive_metadata(
    archive_path: Path,
    *,
    max_entries: int = MAX_ARCHIVE_ENTRIES,
) -> dict[str, Any]:
    """Read-only inspection of ZIP or TAR archive entries (no extraction)."""
    lower = archive_path.name.lower()
    entries: list[dict[str, Any]] = []
    truncated = False

    if lower.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            infos = zf.infolist()
            total = len(infos)
            for info in infos[:max_entries]:
                entries.append(
                    {
                        "name": info.filename,
                        "size_bytes": info.file_size,
                        "is_dir": info.is_dir(),
                    }
                )
            truncated = total > max_entries
            return {"format": "zip", "total_entries": total, "truncated": truncated, "entries": entries}

    if lower.endswith((".tar", ".tgz", ".tar.gz")):
        with tarfile.open(archive_path, "r:*") as tf:
            members = tf.getmembers()
            total = len(members)
            for member in members[:max_entries]:
                entries.append(
                    {
                        "name": member.name,
                        "size_bytes": member.size,
                        "is_dir": member.isdir(),
                    }
                )
            truncated = total > max_entries
            return {"format": "tar", "total_entries": total, "truncated": truncated, "entries": entries}

    raise ValueError(f"Unsupported archive format: {archive_path.suffix}")
