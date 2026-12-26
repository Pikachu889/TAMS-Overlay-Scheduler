"""Discord Webhook adapter implementing the Phase 1 ``StorageProviderAdapter``.

Phase 3 confirmed capabilities (webhook-only):
  - upload:       SUPPORTED (POST ?wait=true)
  - lookup:       SUPPORTED (GET /messages/{id} for webhook's own messages)
  - list_objects: UNSUPPORTED (returns ProviderErrorCode.UNSUPPORTED)
  - download:     SUPPORTED (fresh lookup -> attachment download + SHA-256 check)
  - delete:       SUPPORTED (DELETE /messages/{id})

Never exposes webhook URLs or tokens in ``repr``, errors, or ``RemoteObjectRef``.
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

import httpx

from tams.contracts import (
    DestinationRef,
    ProviderCapabilities,
    ProviderError,
    ProviderErrorCode,
    ProviderOperation,
    ProviderResult,
    RateLimitInfo,
    RateLimitScope,
    RemoteObjectRef,
)

DISCORD_PROVISIONAL_MAX_CHUNK_BYTES = 8 * 1024 * 1024  # 8 MiB (Phase 3 verified)


def _parse_int(headers: httpx.Headers, name: str) -> int | None:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _parse_float(headers: httpx.Headers, name: str) -> float | None:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _parse_rate_limit(response: httpx.Response) -> RateLimitInfo:
    headers = response.headers
    limit = _parse_int(headers, "X-RateLimit-Limit")
    remaining = _parse_int(headers, "X-RateLimit-Remaining")
    reset_after = _parse_float(headers, "X-RateLimit-Reset-After")
    retry_after = _parse_float(headers, "Retry-After")

    if response.status_code == 429:
        try:
            body: Any = response.json()
            if isinstance(body, dict) and body.get("retry_after") is not None:
                retry_after = float(body["retry_after"])
        except (ValueError, TypeError):
            pass

    scope_hdr = (headers.get("X-RateLimit-Scope") or "").strip().lower()
    is_global_hdr = (headers.get("X-RateLimit-Global") or "").strip().lower() == "true"
    if scope_hdr == "global" or is_global_hdr:
        scope = RateLimitScope.GLOBAL
    elif headers.get("X-RateLimit-Bucket") is not None:
        scope = RateLimitScope.PER_DESTINATION
    else:
        scope = RateLimitScope.UNKNOWN

    return RateLimitInfo(
        limit=limit,
        remaining=remaining,
        reset_after=reset_after,
        retry_after=retry_after,
        scope=scope,
    )


def _error_from_status(
    status_code: int,
    rl: RateLimitInfo,
    safe_message: str,
) -> ProviderError:
    if status_code == 429:
        return ProviderError(
            code=ProviderErrorCode.RATE_LIMITED,
            message=safe_message or "Discord rate limit exceeded (HTTP 429).",
            retryable=True,
            status_code=status_code,
            rate_limit=rl,
        )
    if status_code in (401, 403):
        return ProviderError(
            code=ProviderErrorCode.AUTH_ERROR,
            message=safe_message or f"Discord permission/auth error (HTTP {status_code}).",
            retryable=False,
            status_code=status_code,
            rate_limit=rl,
        )
    if status_code == 404:
        return ProviderError(
            code=ProviderErrorCode.NOT_FOUND,
            message=safe_message or "Discord message not found (HTTP 404).",
            retryable=False,
            status_code=status_code,
            rate_limit=rl,
        )
    if status_code == 413:
        return ProviderError(
            code=ProviderErrorCode.PAYLOAD_TOO_LARGE,
            message=safe_message or "Discord payload too large (HTTP 413).",
            retryable=False,
            status_code=status_code,
            rate_limit=rl,
        )
    if status_code >= 500:
        return ProviderError(
            code=ProviderErrorCode.SERVER_ERROR,
            message=safe_message or f"Discord server error (HTTP {status_code}).",
            retryable=True,
            status_code=status_code,
            rate_limit=rl,
        )
    return ProviderError(
        code=ProviderErrorCode.BAD_RESPONSE,
        message=safe_message or f"Unexpected Discord HTTP {status_code}.",
        retryable=False,
        status_code=status_code,
        rate_limit=rl,
    )


class DiscordWebhookAdapter:
    """Async adapter for one or more team-owned Discord webhook destinations."""

    def __init__(
        self,
        webhook_urls: dict[str, str],
        *,
        timeout: float = 120.0,
        client: httpx.AsyncClient | None = None,
        max_chunk_bytes: int = DISCORD_PROVISIONAL_MAX_CHUNK_BYTES,
    ) -> None:
        if not webhook_urls:
            raise ValueError("DiscordWebhookAdapter requires at least one destination.")
        self._webhooks = {alias: url.strip() for alias, url in webhook_urls.items()}
        self._timeout = timeout
        self._external_client = client is not None
        self._client = client
        self._max_chunk_bytes = max_chunk_bytes

    def __repr__(self) -> str:
        aliases = sorted(self._webhooks.keys())
        return f"DiscordWebhookAdapter(destinations={aliases!r})"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider="discord",
            supports_upload=True,
            supports_lookup=True,
            supports_list=False,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self._max_chunk_bytes,
            notes="Webhook-only adapter: list_objects is unsupported without bot permissions.",
        )

    async def __aenter__(self) -> DiscordWebhookAdapter:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._client is not None and not self._external_client:
            await self._client.aclose()
            self._client = None

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("DiscordWebhookAdapter must be used as an async context manager.")
        return self._client

    def _get_webhook(self, alias: str) -> str:
        url = self._webhooks.get(alias)
        if not url:
            raise KeyError(f"Unknown Discord destination alias: {alias!r}")
        return url

    def _redact(self, text: str) -> str:
        redacted = text
        for url in self._webhooks.values():
            if url:
                redacted = redacted.replace(url, "<REDACTED_WEBHOOK_URL>")
        return redacted

    def _network_error_result(
        self,
        op: ProviderOperation,
        dest: DestinationRef,
        dispatch_ts: float,
        start_mono: float,
        exc: httpx.HTTPError,
    ) -> ProviderResult[Any]:
        code = (
            ProviderErrorCode.TIMEOUT
            if isinstance(exc, httpx.TimeoutException)
            else ProviderErrorCode.NETWORK_ERROR
        )
        return ProviderResult(
            operation=op,
            destination=dest,
            ok=False,
            dispatch_ts=dispatch_ts,
            complete_ts=time.time(),
            latency_ms=(time.perf_counter() - start_mono) * 1000.0,
            status_code=None,
            error=ProviderError(
                code=code,
                message=self._redact(f"Discord transport error: {type(exc).__name__}"),
                retryable=True,
            ),
        )

    async def upload(
        self,
        destination: DestinationRef,
        chunk_id: int,
        data: bytes,
        *,
        filename: str | None = None,
        transfer_id: str | None = None,
    ) -> ProviderResult[RemoteObjectRef]:
        client = self._require_client()
        wh_url = self._get_webhook(destination.alias)
        fname = filename or f"chunk_{chunk_id:08d}.bin"
        chunk_sha = hashlib.sha256(data).hexdigest()

        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.post(
                f"{wh_url}?wait=true",
                files={"file": (fname, data, "application/octet-stream")},
            )
        except httpx.HTTPError as exc:
            return self._network_error_result(
                ProviderOperation.UPLOAD, destination, dispatch_ts, start_mono, exc
            )

        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        rl = _parse_rate_limit(resp)

        if not (200 <= resp.status_code < 300):
            return ProviderResult(
                operation=ProviderOperation.UPLOAD,
                destination=destination,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=complete_ts,
                latency_ms=latency_ms,
                bytes_transferred=len(data),
                status_code=resp.status_code,
                rate_limit=rl,
                error=_error_from_status(resp.status_code, rl, ""),
            )

        try:
            body = resp.json()
            msg_id = str(body["id"])
            channel_id = str(body.get("channel_id", "")) or None
            attachments = body.get("attachments", [])
            att_size = int(attachments[0]["size"]) if attachments else len(data)
        except (ValueError, KeyError, TypeError, IndexError):
            return ProviderResult(
                operation=ProviderOperation.UPLOAD,
                destination=destination,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=complete_ts,
                latency_ms=latency_ms,
                status_code=resp.status_code,
                rate_limit=rl,
                error=ProviderError(
                    code=ProviderErrorCode.BAD_RESPONSE,
                    message="Malformed Discord upload response JSON.",
                    retryable=False,
                    status_code=resp.status_code,
                    rate_limit=rl,
                ),
            )

        ref = RemoteObjectRef(
            provider="discord",
            destination_alias=destination.alias,
            remote_id=msg_id,
            size_bytes=att_size,
            checksum_sha256=chunk_sha,
            container_id=channel_id,
        )
        return ProviderResult(
            operation=ProviderOperation.UPLOAD,
            destination=destination,
            ok=True,
            dispatch_ts=dispatch_ts,
            complete_ts=complete_ts,
            latency_ms=latency_ms,
            value=ref,
            bytes_transferred=len(data),
            status_code=resp.status_code,
            rate_limit=rl,
        )

    async def lookup(
        self,
        destination: DestinationRef,
        remote_id: str,
    ) -> ProviderResult[RemoteObjectRef]:
        client = self._require_client()
        wh_url = self._get_webhook(destination.alias)

        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.get(f"{wh_url}/messages/{remote_id}")
        except httpx.HTTPError as exc:
            return self._network_error_result(
                ProviderOperation.LOOKUP, destination, dispatch_ts, start_mono, exc
            )

        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        rl = _parse_rate_limit(resp)

        if not (200 <= resp.status_code < 300):
            return ProviderResult(
                operation=ProviderOperation.LOOKUP,
                destination=destination,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=complete_ts,
                latency_ms=latency_ms,
                status_code=resp.status_code,
                rate_limit=rl,
                error=_error_from_status(resp.status_code, rl, ""),
            )

        try:
            body = resp.json()
            msg_id = str(body["id"])
            channel_id = str(body.get("channel_id", "")) or None
            attachments = body.get("attachments", [])
            att_size = int(attachments[0]["size"]) if attachments else None
        except (ValueError, KeyError, TypeError, IndexError):
            return ProviderResult(
                operation=ProviderOperation.LOOKUP,
                destination=destination,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=complete_ts,
                latency_ms=latency_ms,
                status_code=resp.status_code,
                rate_limit=rl,
                error=ProviderError(
                    code=ProviderErrorCode.BAD_RESPONSE,
                    message="Malformed Discord lookup response JSON.",
                    retryable=False,
                    status_code=resp.status_code,
                    rate_limit=rl,
                ),
            )

        return ProviderResult(
            operation=ProviderOperation.LOOKUP,
            destination=destination,
            ok=True,
            dispatch_ts=dispatch_ts,
            complete_ts=complete_ts,
            latency_ms=latency_ms,
            value=RemoteObjectRef(
                provider="discord",
                destination_alias=destination.alias,
                remote_id=msg_id,
                size_bytes=att_size,
                container_id=channel_id,
            ),
            status_code=resp.status_code,
            rate_limit=rl,
        )

    async def list_objects(
        self,
        destination: DestinationRef,
        *,
        limit: int = 100,
        cursor: str | None = None,
    ) -> ProviderResult[list[RemoteObjectRef]]:
        now = time.time()
        return ProviderResult(
            operation=ProviderOperation.LIST,
            destination=destination,
            ok=False,
            dispatch_ts=now,
            complete_ts=now,
            latency_ms=0.0,
            error=ProviderError(
                code=ProviderErrorCode.UNSUPPORTED,
                message="list_objects is unsupported for Discord webhook-only adapter.",
                retryable=False,
            ),
        )

    async def download(
        self,
        remote_ref: RemoteObjectRef,
    ) -> ProviderResult[bytes]:
        client = self._require_client()
        dest = DestinationRef(provider="discord", alias=remote_ref.destination_alias)
        wh_url = self._get_webhook(remote_ref.destination_alias)

        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            # Always refresh the message via webhook lookup to get a fresh attachment URL.
            msg_resp = await client.get(f"{wh_url}/messages/{remote_ref.remote_id}")
        except httpx.HTTPError as exc:
            return self._network_error_result(
                ProviderOperation.DOWNLOAD, dest, dispatch_ts, start_mono, exc
            )

        rl = _parse_rate_limit(msg_resp)
        if not (200 <= msg_resp.status_code < 300):
            return ProviderResult(
                operation=ProviderOperation.DOWNLOAD,
                destination=dest,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=time.time(),
                latency_ms=(time.perf_counter() - start_mono) * 1000.0,
                status_code=msg_resp.status_code,
                rate_limit=rl,
                error=_error_from_status(msg_resp.status_code, rl, ""),
            )

        try:
            body = msg_resp.json()
            attachments = body.get("attachments", [])
            att_url = str(attachments[0]["url"])
        except (ValueError, KeyError, TypeError, IndexError):
            return ProviderResult(
                operation=ProviderOperation.DOWNLOAD,
                destination=dest,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=time.time(),
                latency_ms=(time.perf_counter() - start_mono) * 1000.0,
                status_code=msg_resp.status_code,
                rate_limit=rl,
                error=ProviderError(
                    code=ProviderErrorCode.BAD_RESPONSE,
                    message="Discord message has no downloadable attachment URL.",
                    retryable=False,
                    status_code=msg_resp.status_code,
                    rate_limit=rl,
                ),
            )

        try:
            dl_resp = await client.get(att_url)
        except httpx.HTTPError as exc:
            return self._network_error_result(
                ProviderOperation.DOWNLOAD, dest, dispatch_ts, start_mono, exc
            )

        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        if not (200 <= dl_resp.status_code < 300):
            dl_rl = _parse_rate_limit(dl_resp)
            return ProviderResult(
                operation=ProviderOperation.DOWNLOAD,
                destination=dest,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=complete_ts,
                latency_ms=latency_ms,
                status_code=dl_resp.status_code,
                rate_limit=dl_rl,
                error=_error_from_status(dl_resp.status_code, dl_rl, ""),
            )

        content = dl_resp.content
        if remote_ref.checksum_sha256 is not None:
            actual_sha = hashlib.sha256(content).hexdigest()
            if actual_sha != remote_ref.checksum_sha256:
                return ProviderResult(
                    operation=ProviderOperation.DOWNLOAD,
                    destination=dest,
                    ok=False,
                    dispatch_ts=dispatch_ts,
                    complete_ts=complete_ts,
                    latency_ms=latency_ms,
                    bytes_transferred=len(content),
                    status_code=dl_resp.status_code,
                    rate_limit=rl,
                    error=ProviderError(
                        code=ProviderErrorCode.CHECKSUM_MISMATCH,
                        message="Downloaded Discord chunk SHA-256 mismatch.",
                        retryable=False,
                        status_code=dl_resp.status_code,
                        rate_limit=rl,
                    ),
                )

        return ProviderResult(
            operation=ProviderOperation.DOWNLOAD,
            destination=dest,
            ok=True,
            dispatch_ts=dispatch_ts,
            complete_ts=complete_ts,
            latency_ms=latency_ms,
            value=content,
            bytes_transferred=len(content),
            status_code=dl_resp.status_code,
            rate_limit=rl,
        )

    async def delete(
        self,
        remote_ref: RemoteObjectRef,
    ) -> ProviderResult[bool]:
        client = self._require_client()
        dest = DestinationRef(provider="discord", alias=remote_ref.destination_alias)
        wh_url = self._get_webhook(remote_ref.destination_alias)

        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.delete(f"{wh_url}/messages/{remote_ref.remote_id}")
        except httpx.HTTPError as exc:
            return self._network_error_result(
                ProviderOperation.DELETE, dest, dispatch_ts, start_mono, exc
            )

        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        rl = _parse_rate_limit(resp)

        if not (200 <= resp.status_code < 300):
            return ProviderResult(
                operation=ProviderOperation.DELETE,
                destination=dest,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=complete_ts,
                latency_ms=latency_ms,
                status_code=resp.status_code,
                rate_limit=rl,
                error=_error_from_status(resp.status_code, rl, ""),
            )

        return ProviderResult(
            operation=ProviderOperation.DELETE,
            destination=dest,
            ok=True,
            dispatch_ts=dispatch_ts,
            complete_ts=complete_ts,
            latency_ms=latency_ms,
            value=True,
            status_code=resp.status_code,
            rate_limit=rl,
        )
