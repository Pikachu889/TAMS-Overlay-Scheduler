"""Provider-neutral adapter contracts for TAMS multi-provider transfers.

This module defines the typed interfaces shared by future Discord, Telegram,
and mock storage adapters without coupling the scheduler or manifest to any
provider-specific credential format, URL, or SDK object.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Generic, Protocol, TypeVar, runtime_checkable

T = TypeVar("T")


class RateLimitScope(StrEnum):
    """Scope reported (or inferred) for a provider rate-limit response."""

    PER_DESTINATION = "per_destination"
    GLOBAL = "global"
    UNKNOWN = "unknown"


class ProviderOperation(StrEnum):
    """Supported transport operations across provider adapters."""

    UPLOAD = "upload"
    LOOKUP = "lookup"
    LIST = "list"
    DOWNLOAD = "download"
    DELETE = "delete"


class ProviderErrorCode(StrEnum):
    """Normalized error categories returned by provider adapters."""

    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    NETWORK_ERROR = "network_error"
    AUTH_ERROR = "auth_error"
    NOT_FOUND = "not_found"
    PAYLOAD_TOO_LARGE = "payload_too_large"
    UNSUPPORTED = "unsupported"
    BAD_RESPONSE = "bad_response"
    CHECKSUM_MISMATCH = "checksum_mismatch"
    CONFLICT = "conflict"
    UNCERTAIN_WRITE = "uncertain_write"
    SERVER_ERROR = "server_error"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class RateLimitInfo:
    """Normalized rate-limit metadata extracted from provider responses.

    Unknown values remain ``None`` rather than being coerced to fake quotas.
    """

    limit: int | None = None
    remaining: int | None = None
    reset_after: float | None = None
    retry_after: float | None = None
    scope: RateLimitScope = RateLimitScope.UNKNOWN

    def effective_retry_after(self) -> float | None:
        """Return the best retry delay hint in seconds, if known."""
        if self.retry_after is not None and self.retry_after > 0:
            return self.retry_after
        if self.reset_after is not None and self.reset_after > 0:
            return self.reset_after
        return None


@dataclass(frozen=True, slots=True)
class DestinationRef:
    """Secret-free identifier for an authorized team-owned destination."""

    provider: str
    alias: str

    def __post_init__(self) -> None:
        if not self.provider or not self.provider.strip():
            raise ValueError("DestinationRef.provider must be non-empty.")
        if not self.alias or not self.alias.strip():
            raise ValueError("DestinationRef.alias must be non-empty.")


@dataclass(frozen=True, slots=True)
class RemoteObjectRef:
    """Secret-free reference to a chunk stored on a remote destination.

    Contains only provider/alias names and opaque platform IDs (e.g., message
    or file IDs) — never bearer tokens, webhook URLs, or signed download URLs.
    """

    provider: str
    destination_alias: str
    remote_id: str
    size_bytes: int | None = None
    checksum_sha256: str | None = None
    container_id: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.provider or not self.provider.strip():
            raise ValueError("RemoteObjectRef.provider must be non-empty.")
        if not self.destination_alias or not self.destination_alias.strip():
            raise ValueError("RemoteObjectRef.destination_alias must be non-empty.")
        if not self.remote_id or not self.remote_id.strip():
            raise ValueError("RemoteObjectRef.remote_id must be non-empty.")
        if self.size_bytes is not None and self.size_bytes < 0:
            raise ValueError("RemoteObjectRef.size_bytes must be non-negative.")

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "provider": self.provider,
            "destination_alias": self.destination_alias,
            "remote_id": self.remote_id,
        }
        if self.size_bytes is not None:
            data["size_bytes"] = self.size_bytes
        if self.checksum_sha256 is not None:
            data["checksum_sha256"] = self.checksum_sha256
        if self.container_id is not None:
            data["container_id"] = self.container_id
        if self.metadata:
            data["metadata"] = dict(self.metadata)
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, object]) -> RemoteObjectRef:
        metadata_raw = raw.get("metadata")
        metadata = (
            {str(k): str(v) for k, v in metadata_raw.items()}
            if isinstance(metadata_raw, dict)
            else {}
        )
        size_raw = raw.get("size_bytes")
        return cls(
            provider=str(raw["provider"]),
            destination_alias=str(raw["destination_alias"]),
            remote_id=str(raw["remote_id"]),
            size_bytes=int(size_raw) if size_raw is not None else None,
            checksum_sha256=(
                str(raw["checksum_sha256"])
                if raw.get("checksum_sha256") is not None
                else None
            ),
            container_id=(
                str(raw["container_id"])
                if raw.get("container_id") is not None
                else None
            ),
            metadata=metadata,
        )


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    """Declared operations and chunk limits for a provider adapter."""

    provider: str
    supports_upload: bool
    supports_lookup: bool
    supports_list: bool
    supports_download: bool
    supports_delete: bool
    max_chunk_bytes: int | None = None
    notes: str = ""


@dataclass(frozen=True, slots=True)
class ProviderError:
    """Normalized, secret-free error returned by a provider operation."""

    code: ProviderErrorCode
    message: str
    retryable: bool = False
    status_code: int | None = None
    rate_limit: RateLimitInfo | None = None

    @property
    def retry_after(self) -> float | None:
        if self.rate_limit is None:
            return None
        return self.rate_limit.effective_retry_after()

    @property
    def rate_limit_scope(self) -> RateLimitScope:
        if self.rate_limit is None:
            return RateLimitScope.UNKNOWN
        return self.rate_limit.scope


@dataclass(frozen=True, slots=True)
class ProviderResult(Generic[T]):
    """Unified outcome envelope for upload, lookup, list, download, and delete."""

    operation: ProviderOperation
    destination: DestinationRef
    ok: bool
    dispatch_ts: float
    complete_ts: float
    latency_ms: float
    value: T | None = None
    bytes_transferred: int = 0
    status_code: int | None = None
    rate_limit: RateLimitInfo | None = None
    error: ProviderError | None = None
    operation_id: str | None = None
    replayed: bool = False
    uncertain: bool = False
    relay_duration_ms: float | None = None
    upstream_duration_ms: float | None = None
    trace_id: str | None = None
    attempt_id: str | None = None

    @property
    def is_rate_limited(self) -> bool:
        return (
            self.error is not None and self.error.code == ProviderErrorCode.RATE_LIMITED
        ) or self.status_code == 429

    @property
    def retry_after(self) -> float | None:
        if self.rate_limit is not None:
            delay = self.rate_limit.effective_retry_after()
            if delay is not None:
                return delay
        if self.error is not None:
            return self.error.retry_after
        return None

    @property
    def rate_limit_scope(self) -> RateLimitScope:
        if self.rate_limit is not None and self.rate_limit.scope != RateLimitScope.UNKNOWN:
            return self.rate_limit.scope
        if self.error is not None:
            return self.error.rate_limit_scope
        return RateLimitScope.UNKNOWN


@runtime_checkable
class StorageProviderAdapter(Protocol):
    """Async contract implemented by Discord, Telegram, and mock adapters."""

    @property
    def capabilities(self) -> ProviderCapabilities:
        """Return declared capabilities and chunk-size limits."""
        ...

    async def upload(
        self,
        destination: DestinationRef,
        chunk_id: int,
        data: bytes,
        *,
        filename: str | None = None,
        transfer_id: str | None = None,
    ) -> ProviderResult[RemoteObjectRef]:
        """Upload a single chunk and return its secret-free remote reference."""
        ...

    async def lookup(
        self,
        destination: DestinationRef,
        remote_id: str,
    ) -> ProviderResult[RemoteObjectRef]:
        """Look up metadata for a previously uploaded chunk by remote ID."""
        ...

    async def list_objects(
        self,
        destination: DestinationRef,
        *,
        limit: int = 100,
        cursor: str | None = None,
    ) -> ProviderResult[list[RemoteObjectRef]]:
        """List accessible remote chunk references in a destination."""
        ...

    async def download(
        self,
        remote_ref: RemoteObjectRef,
    ) -> ProviderResult[bytes]:
        """Download the raw bytes for a previously uploaded chunk."""
        ...

    async def delete(
        self,
        remote_ref: RemoteObjectRef,
    ) -> ProviderResult[bool]:
        """Delete a remote chunk if supported by the provider."""
        ...
