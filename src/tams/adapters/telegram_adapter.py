"""Telegram Bot API adapter implementing the Phase 1 ``StorageProviderAdapter``.

Documented Bot API capabilities:
  - upload:       sendDocument (15 MiB provisional cap; below hosted 20 MB getFile cap)
  - lookup:       getFile (returns metadata without exposing token/file URLs)
  - list_objects: UNSUPPORTED (Bot API has no arbitrary channel history listing)
  - download:     getFile -> HTTPS file download + SHA-256 verification
  - delete:       deleteMessage

Note: Live execution requires network reachability to ``api.telegram.org``.
In regions where Telegram is blocked (as observed during Phase 3), this adapter
is validated against mocked ``httpx`` transports.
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

TELEGRAM_API_BASE = "https://api.telegram.org"
TELEGRAM_PROVISIONAL_MAX_CHUNK_BYTES = 15 * 1024 * 1024  # 15 MiB


def _parse_telegram_rate_limit(response: httpx.Response, body: dict[str, Any]) -> RateLimitInfo:
    retry_after: float | None = None
    hdr = response.headers.get("Retry-After")
    if hdr is not None:
        try:
            retry_after = float(hdr)
        except ValueError:
            retry_after = None

    params = body.get("parameters")
    if isinstance(params, dict) and params.get("retry_after") is not None:
        try:
            retry_after = float(params["retry_after"])
        except (ValueError, TypeError):
            pass

    scope = RateLimitScope.GLOBAL if response.status_code == 429 else RateLimitScope.UNKNOWN
    return RateLimitInfo(retry_after=retry_after, scope=scope)


def _error_from_telegram(
    status_code: int,
    rl: RateLimitInfo,
    safe_desc: str,
) -> ProviderError:
    if status_code == 429:
        return ProviderError(
            code=ProviderErrorCode.RATE_LIMITED,
            message=safe_desc or "Telegram rate limit exceeded (HTTP 429).",
            retryable=True,
            status_code=status_code,
            rate_limit=rl,
        )
    if status_code in (401, 403):
        return ProviderError(
            code=ProviderErrorCode.AUTH_ERROR,
            message=safe_desc or f"Telegram auth/permission error (HTTP {status_code}).",
            retryable=False,
            status_code=status_code,
            rate_limit=rl,
        )
    if status_code == 404 or "not found" in safe_desc.lower():
        return ProviderError(
            code=ProviderErrorCode.NOT_FOUND,
            message=safe_desc or "Telegram file or message not found.",
            retryable=False,
            status_code=status_code,
            rate_limit=rl,
        )
    if status_code == 413 or "too big" in safe_desc.lower():
        return ProviderError(
            code=ProviderErrorCode.PAYLOAD_TOO_LARGE,
            message=safe_desc or "Telegram file exceeds hosted API limit.",
            retryable=False,
            status_code=status_code,
            rate_limit=rl,
        )
    if status_code >= 500:
        return ProviderError(
            code=ProviderErrorCode.SERVER_ERROR,
            message=safe_desc or f"Telegram server error (HTTP {status_code}).",
            retryable=True,
            status_code=status_code,
            rate_limit=rl,
        )
    return ProviderError(
        code=ProviderErrorCode.BAD_RESPONSE,
        message=safe_desc or f"Telegram API error (HTTP {status_code}).",
        retryable=False,
        status_code=status_code,
        rate_limit=rl,
    )


class TelegramBotAdapter:
    """Async adapter for team-owned Telegram destinations via official Bot API."""

    def __init__(
        self,
        bot_token: str,
        chat_ids: dict[str, str],
        *,
        api_base: str = TELEGRAM_API_BASE,
        timeout: float = 120.0,
        client: httpx.AsyncClient | None = None,
        max_chunk_bytes: int = TELEGRAM_PROVISIONAL_MAX_CHUNK_BYTES,
    ) -> None:
        if not bot_token or not bot_token.strip():
            raise ValueError("TelegramBotAdapter requires a non-empty bot_token.")
        if not chat_ids:
            raise ValueError("TelegramBotAdapter requires at least one destination chat ID.")
        self._token = bot_token.strip()
        self._chat_ids = {alias: str(cid).strip() for alias, cid in chat_ids.items()}
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout
        self._external_client = client is not None
        self._client = client
        self._max_chunk_bytes = max_chunk_bytes

    def __repr__(self) -> str:
        aliases = sorted(self._chat_ids.keys())
        return f"TelegramBotAdapter(destinations={aliases!r})"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider="telegram",
            supports_upload=True,
            supports_lookup=True,
            supports_list=False,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self._max_chunk_bytes,
            notes="Bot API adapter: list_objects unsupported; live reachability blocked from Pakistan during Phase 3.",
        )

    async def __aenter__(self) -> TelegramBotAdapter:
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
            raise RuntimeError("TelegramBotAdapter must be used as an async context manager.")
        return self._client

    def _get_chat_id(self, alias: str) -> str:
        cid = self._chat_ids.get(alias)
        if not cid:
            raise KeyError(f"Unknown Telegram destination alias: {alias!r}")
        return cid

    def _redact(self, text: str) -> str:
        return text.replace(self._token, "<REDACTED_BOT_TOKEN>")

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
            error=ProviderError(
                code=code,
                message=self._redact(f"Telegram transport error: {type(exc).__name__}"),
                retryable=True,
            ),
        )

    def _parse_json(self, resp: httpx.Response) -> dict[str, Any]:
        try:
            body = resp.json()
            return body if isinstance(body, dict) else {}
        except ValueError:
            return {}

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
        chat_id = self._get_chat_id(destination.alias)
        fname = filename or f"chunk_{chunk_id:08d}.bin"
        chunk_sha = hashlib.sha256(data).hexdigest()

        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.post(
                f"{self._api_base}/bot{self._token}/sendDocument",
                data={"chat_id": chat_id},
                files={"document": (fname, data, "application/octet-stream")},
            )
        except httpx.HTTPError as exc:
            return self._network_error_result(
                ProviderOperation.UPLOAD, destination, dispatch_ts, start_mono, exc
            )

        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        body = self._parse_json(resp)
        rl = _parse_telegram_rate_limit(resp, body)

        if not (200 <= resp.status_code < 300) or not body.get("ok"):
            desc = self._redact(str(body.get("description", "")))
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
                error=_error_from_telegram(resp.status_code, rl, desc),
            )

        try:
            result_obj = body["result"]
            msg_id = str(result_obj["message_id"])
            doc = result_obj["document"]
            file_id = str(doc["file_id"])
            file_size = int(doc.get("file_size", len(data)))
        except (KeyError, TypeError, ValueError):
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
                    message="Malformed Telegram sendDocument response JSON.",
                    retryable=False,
                    status_code=resp.status_code,
                    rate_limit=rl,
                ),
            )

        ref = RemoteObjectRef(
            provider="telegram",
            destination_alias=destination.alias,
            remote_id=file_id,
            size_bytes=file_size,
            checksum_sha256=chunk_sha,
            container_id=msg_id,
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
        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.get(
                f"{self._api_base}/bot{self._token}/getFile",
                params={"file_id": remote_id},
            )
        except httpx.HTTPError as exc:
            return self._network_error_result(
                ProviderOperation.LOOKUP, destination, dispatch_ts, start_mono, exc
            )

        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        body = self._parse_json(resp)
        rl = _parse_telegram_rate_limit(resp, body)

        if not (200 <= resp.status_code < 300) or not body.get("ok"):
            desc = self._redact(str(body.get("description", "")))
            return ProviderResult(
                operation=ProviderOperation.LOOKUP,
                destination=destination,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=complete_ts,
                latency_ms=latency_ms,
                status_code=resp.status_code,
                rate_limit=rl,
                error=_error_from_telegram(resp.status_code, rl, desc),
            )

        res_obj = body.get("result", {})
        size_raw = res_obj.get("file_size") if isinstance(res_obj, dict) else None
        return ProviderResult(
            operation=ProviderOperation.LOOKUP,
            destination=destination,
            ok=True,
            dispatch_ts=dispatch_ts,
            complete_ts=complete_ts,
            latency_ms=latency_ms,
            value=RemoteObjectRef(
                provider="telegram",
                destination_alias=destination.alias,
                remote_id=remote_id,
                size_bytes=int(size_raw) if size_raw is not None else None,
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
                message="list_objects is unsupported by the Telegram Bot API.",
                retryable=False,
            ),
        )

    async def download(
        self,
        remote_ref: RemoteObjectRef,
    ) -> ProviderResult[bytes]:
        client = self._require_client()
        dest = DestinationRef(provider="telegram", alias=remote_ref.destination_alias)

        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            gf_resp = await client.get(
                f"{self._api_base}/bot{self._token}/getFile",
                params={"file_id": remote_ref.remote_id},
            )
        except httpx.HTTPError as exc:
            return self._network_error_result(
                ProviderOperation.DOWNLOAD, dest, dispatch_ts, start_mono, exc
            )

        body = self._parse_json(gf_resp)
        rl = _parse_telegram_rate_limit(gf_resp, body)
        if not (200 <= gf_resp.status_code < 300) or not body.get("ok"):
            desc = self._redact(str(body.get("description", "")))
            return ProviderResult(
                operation=ProviderOperation.DOWNLOAD,
                destination=dest,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=time.time(),
                latency_ms=(time.perf_counter() - start_mono) * 1000.0,
                status_code=gf_resp.status_code,
                rate_limit=rl,
                error=_error_from_telegram(gf_resp.status_code, rl, desc),
            )

        file_path = (
            str(body.get("result", {}).get("file_path", "")).strip()
            if isinstance(body.get("result"), dict)
            else ""
        )
        if not file_path:
            return ProviderResult(
                operation=ProviderOperation.DOWNLOAD,
                destination=dest,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=time.time(),
                latency_ms=(time.perf_counter() - start_mono) * 1000.0,
                status_code=gf_resp.status_code,
                rate_limit=rl,
                error=ProviderError(
                    code=ProviderErrorCode.BAD_RESPONSE,
                    message="Telegram getFile response missing file_path.",
                    retryable=False,
                    status_code=gf_resp.status_code,
                    rate_limit=rl,
                ),
            )

        try:
            dl_resp = await client.get(f"{self._api_base}/file/bot{self._token}/{file_path}")
        except httpx.HTTPError as exc:
            return self._network_error_result(
                ProviderOperation.DOWNLOAD, dest, dispatch_ts, start_mono, exc
            )

        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        if not (200 <= dl_resp.status_code < 300):
            dl_body = self._parse_json(dl_resp)
            dl_rl = _parse_telegram_rate_limit(dl_resp, dl_body)
            desc = self._redact(str(dl_body.get("description", "")))
            return ProviderResult(
                operation=ProviderOperation.DOWNLOAD,
                destination=dest,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=complete_ts,
                latency_ms=latency_ms,
                status_code=dl_resp.status_code,
                rate_limit=dl_rl,
                error=_error_from_telegram(dl_resp.status_code, dl_rl, desc),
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
                        message="Downloaded Telegram chunk SHA-256 mismatch.",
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
        dest = DestinationRef(provider="telegram", alias=remote_ref.destination_alias)
        chat_id = self._get_chat_id(remote_ref.destination_alias)

        if not remote_ref.container_id:
            now = time.time()
            return ProviderResult(
                operation=ProviderOperation.DELETE,
                destination=dest,
                ok=False,
                dispatch_ts=now,
                complete_ts=now,
                latency_ms=0.0,
                error=ProviderError(
                    code=ProviderErrorCode.BAD_RESPONSE,
                    message="RemoteObjectRef.container_id (message_id) required for Telegram delete.",
                    retryable=False,
                ),
            )

        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.post(
                f"{self._api_base}/bot{self._token}/deleteMessage",
                data={"chat_id": chat_id, "message_id": int(remote_ref.container_id)},
            )
        except httpx.HTTPError as exc:
            return self._network_error_result(
                ProviderOperation.DELETE, dest, dispatch_ts, start_mono, exc
            )

        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        body = self._parse_json(resp)
        rl = _parse_telegram_rate_limit(resp, body)

        if not (200 <= resp.status_code < 300) or not body.get("ok"):
            desc = self._redact(str(body.get("description", "")))
            return ProviderResult(
                operation=ProviderOperation.DELETE,
                destination=dest,
                ok=False,
                dispatch_ts=dispatch_ts,
                complete_ts=complete_ts,
                latency_ms=latency_ms,
                status_code=resp.status_code,
                rate_limit=rl,
                error=_error_from_telegram(resp.status_code, rl, desc),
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
