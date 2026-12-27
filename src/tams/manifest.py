"""Versioned local transfer manifest schema for crash-safe resumable transfers.

The local manifest is the authoritative catalog for chunk ordering, integrity
hashes, remote transport references, and transfer state. It must never store
API tokens, webhook URLs, signed download URLs, or other credentials.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from tams.contracts import RemoteObjectRef

SCHEMA_VERSION = "1.0"

_HEX_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "webhook_url",
    "bot_token",
    "signed_url",
)
_FORBIDDEN_VALUE_SUBSTRINGS: tuple[str, ...] = (
    "discord.com/api/webhooks/",
    "discordapp.com/api/webhooks/",
    "api.telegram.org/bot",
    "bearer ",
)


def utc_now_iso() -> str:
    """Return the current UTC timestamp formatted as ISO-8601 (``Z`` suffix)."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class TransferState(StrEnum):
    """Lifecycle states for an entire file transfer."""

    CREATED = "created"
    UPLOADING = "uploading"
    PAUSED = "paused"
    INTERRUPTED = "interrupted"
    UPLOADED = "uploaded"
    DOWNLOADING = "downloading"
    VERIFYING = "verifying"
    VERIFIED = "verified"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ChunkState(StrEnum):
    """Lifecycle states for a single indexed chunk."""

    PENDING = "pending"
    IN_FLIGHT = "in_flight"
    UPLOADED = "uploaded"
    FAILED = "failed"
    DOWNLOADED = "downloaded"
    VERIFIED = "verified"


def _validate_sha256(value: str | None, field_name: str) -> None:
    if value is not None and not _HEX_SHA256_RE.match(value):
        raise ValueError(f"{field_name} must be a 64-character hex SHA-256 digest.")


def _assert_no_secrets(obj: Any, path: str = "manifest") -> None:
    """Recursively reject secret-like keys or embedded credential URLs."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_lower = str(key).lower()
            for marker in _FORBIDDEN_KEY_SUBSTRINGS:
                if marker in key_lower:
                    raise ValueError(
                        f"Forbidden credential-like key {key!r} detected at {path}."
                    )
            _assert_no_secrets(value, f"{path}.{key}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_secrets(item, f"{path}[{idx}]")
    elif isinstance(obj, str):
        val_lower = obj.lower()
        for marker in _FORBIDDEN_VALUE_SUBSTRINGS:
            if marker in val_lower:
                raise ValueError(
                    f"Forbidden credential/URL pattern detected in {path}."
                )


@dataclass(slots=True)
class ChunkRecord:
    """Durable state for one indexed chunk inside a ``TransferManifest``."""

    chunk_id: int
    offset: int
    size_bytes: int
    sha256: str | None = None
    state: ChunkState = ChunkState.PENDING
    attempts: int = 0
    remote_refs: list[RemoteObjectRef] = field(default_factory=list)
    uncertain_uploads: list[dict[str, Any]] = field(default_factory=list)
    updated_at: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        if self.chunk_id < 0:
            raise ValueError("ChunkRecord.chunk_id must be non-negative.")
        if self.offset < 0:
            raise ValueError("ChunkRecord.offset must be non-negative.")
        if self.size_bytes < 0:
            raise ValueError("ChunkRecord.size_bytes must be non-negative.")
        if self.attempts < 0:
            raise ValueError("ChunkRecord.attempts must be non-negative.")
        _validate_sha256(self.sha256, f"chunks[{self.chunk_id}].sha256")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "chunk_id": self.chunk_id,
            "offset": self.offset,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "state": str(self.state),
            "attempts": self.attempts,
            "remote_refs": [ref.to_dict() for ref in self.remote_refs],
            "updated_at": self.updated_at,
        }
        if self.uncertain_uploads:
            out["uncertain_uploads"] = [dict(u) for u in self.uncertain_uploads]
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ChunkRecord:
        refs_raw = raw.get("remote_refs", [])
        if not isinstance(refs_raw, list):
            raise ValueError("ChunkRecord.remote_refs must be a list.")
        unc_raw = raw.get("uncertain_uploads", [])
        if not isinstance(unc_raw, list):
            raise ValueError("ChunkRecord.uncertain_uploads must be a list.")
        return cls(
            chunk_id=int(raw["chunk_id"]),
            offset=int(raw["offset"]),
            size_bytes=int(raw["size_bytes"]),
            sha256=str(raw["sha256"]) if raw.get("sha256") is not None else None,
            state=ChunkState(str(raw.get("state", ChunkState.PENDING))),
            attempts=int(raw.get("attempts", 0)),
            remote_refs=[RemoteObjectRef.from_dict(r) for r in refs_raw],
            uncertain_uploads=[dict(u) for u in unc_raw if isinstance(u, dict)],
            updated_at=str(raw.get("updated_at", utc_now_iso())),
        )


@dataclass(slots=True)
class TransferManifest:
    """Versioned, secret-free manifest supporting crash-safe resumable transfers."""

    transfer_id: str
    original_filename: str
    size_bytes: int
    chunk_size_bytes: int
    chunk_count: int
    chunks: list[ChunkRecord] = field(default_factory=list)
    mime_hint: str = "application/octet-stream"
    whole_file_sha256: str | None = None
    state: TransferState = TransferState.CREATED
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validate structural consistency, hashes, and absence of credentials."""
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported manifest schema_version {self.schema_version!r}; "
                f"expected {SCHEMA_VERSION!r}."
            )
        if not self.transfer_id or not self.transfer_id.strip():
            raise ValueError("transfer_id must be non-empty.")
        if not self.original_filename or not self.original_filename.strip():
            raise ValueError("original_filename must be non-empty.")
        if self.size_bytes < 0:
            raise ValueError("size_bytes must be non-negative.")
        if self.chunk_size_bytes <= 0:
            raise ValueError("chunk_size_bytes must be positive.")

        expected_count = (
            0 if self.size_bytes == 0 else math.ceil(self.size_bytes / self.chunk_size_bytes)
        )
        if self.chunk_count != expected_count:
            raise ValueError(
                f"chunk_count ({self.chunk_count}) does not match expected "
                f"{expected_count} for size_bytes={self.size_bytes}, "
                f"chunk_size_bytes={self.chunk_size_bytes}."
            )

        _validate_sha256(self.whole_file_sha256, "whole_file_sha256")

        if self.chunks:
            if len(self.chunks) != self.chunk_count:
                raise ValueError(
                    f"len(chunks) ({len(self.chunks)}) != chunk_count ({self.chunk_count})."
                )
            seen_ids: set[int] = set()
            total_chunk_bytes = 0
            for rec in self.chunks:
                if rec.chunk_id in seen_ids:
                    raise ValueError(f"Duplicate chunk_id {rec.chunk_id} in manifest.")
                seen_ids.add(rec.chunk_id)
                total_chunk_bytes += rec.size_bytes
            if total_chunk_bytes != self.size_bytes:
                raise ValueError(
                    f"Sum of chunk sizes ({total_chunk_bytes}) != "
                    f"size_bytes ({self.size_bytes})."
                )

    def pending_chunk_ids(self) -> list[int]:
        """Return chunk IDs that still need upload on resume."""
        resumable = {ChunkState.PENDING, ChunkState.IN_FLIGHT, ChunkState.FAILED}
        return [c.chunk_id for c in self.chunks if c.state in resumable]

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "transfer_id": self.transfer_id,
            "original_filename": self.original_filename,
            "size_bytes": self.size_bytes,
            "mime_hint": self.mime_hint,
            "chunk_size_bytes": self.chunk_size_bytes,
            "chunk_count": self.chunk_count,
            "whole_file_sha256": self.whole_file_sha256,
            "state": str(self.state),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "chunks": [chunk.to_dict() for chunk in self.chunks],
        }
        _assert_no_secrets(payload)
        return payload

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> TransferManifest:
        if not isinstance(raw, dict):
            raise ValueError("Manifest JSON root must be an object.")
        _assert_no_secrets(raw)

        chunks_raw = raw.get("chunks", [])
        if not isinstance(chunks_raw, list):
            raise ValueError("Manifest 'chunks' field must be a list.")

        return cls(
            schema_version=str(raw.get("schema_version", "")),
            transfer_id=str(raw["transfer_id"]),
            original_filename=str(raw["original_filename"]),
            size_bytes=int(raw["size_bytes"]),
            mime_hint=str(raw.get("mime_hint", "application/octet-stream")),
            chunk_size_bytes=int(raw["chunk_size_bytes"]),
            chunk_count=int(raw["chunk_count"]),
            whole_file_sha256=(
                str(raw["whole_file_sha256"])
                if raw.get("whole_file_sha256") is not None
                else None
            ),
            state=TransferState(str(raw.get("state", TransferState.CREATED))),
            created_at=str(raw.get("created_at", utc_now_iso())),
            updated_at=str(raw.get("updated_at", utc_now_iso())),
            chunks=[ChunkRecord.from_dict(item) for item in chunks_raw],
        )
