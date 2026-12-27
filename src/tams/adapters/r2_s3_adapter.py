"""Cloudflare R2 (S3-compatible) adapter with pure-Python AWS SigV4 signing.

Uses only Python stdlib (``hmac``, ``hashlib``, ``xml.etree.ElementTree``) and
the existing ``httpx`` dependency — zero new packages required.

Configuration expected in local untracked ``config.json`` under ``cloudflare-r2``:
  - ``endpoint_url``: e.g., ``https://<account_id>.r2.cloudflarestorage.com``
  - ``bucket``: target R2 bucket name
  - ``access_key_id``: R2 S3 Access Key ID
  - ``secret_access_key``: R2 S3 Secret Access Key
  - ``region``: optional (default ``"auto"``)

Never logs or embeds credentials, signatures, or signed URLs in ``repr``,
errors, or ``RemoteObjectRef``.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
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

R2_DEFAULT_MAX_CHUNK_BYTES = 16 * 1024 * 1024  # 16 MiB practical chunk size
_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _sanitize_key_segment(value: str) -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", value.strip()).strip("._")
    cleaned = cleaned.replace("..", "_")
    return cleaned


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _derive_signing_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def _sign_s3_request(
    *,
    method: str,
    endpoint_url: str,
    bucket: str,
    object_key: str,
    query: dict[str, str] | None,
    payload: bytes,
    access_key_id: str,
    secret_access_key: str,
    region: str = "auto",
    content_type: str | None = None,
    extra_headers: dict[str, str] | None = None,
    now_dt: datetime | None = None,
) -> tuple[str, dict[str, str]]:
    """Build URL and AWS SigV4 headers for an S3-compatible path-style request."""
    dt = now_dt or datetime.now(timezone.utc)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = dt.strftime("%Y%m%d")

    parsed = urllib.parse.urlparse(endpoint_url)
    host = parsed.netloc
    encoded_key = urllib.parse.quote(object_key.lstrip("/"), safe="/-_.~")
    canonical_uri = f"/{bucket}/{encoded_key}" if object_key else f"/{bucket}"

    q_items = sorted((urllib.parse.quote(k, safe="-_.~"), urllib.parse.quote(v, safe="-_.~")) for k, v in (query or {}).items())
    canonical_query = "&".join(f"{k}={v}" for k, v in q_items)
    payload_hash = _sha256_hex(payload)

    headers_to_sign: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if content_type is not None:
        headers_to_sign["content-type"] = content_type
    if extra_headers:
        for k, v in extra_headers.items():
            if v is not None and str(v).strip():
                headers_to_sign[str(k).strip().lower()] = str(v).strip()

    sorted_hdrs = sorted(headers_to_sign.items())
    canonical_headers = "".join(f"{k}:{v}\n" for k, v in sorted_hdrs)
    signed_headers = ";".join(k for k, _ in sorted_hdrs)

    canonical_request = "\n".join(
        [method.upper(), canonical_uri, canonical_query, canonical_headers, signed_headers, payload_hash]
    )
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, credential_scope, _sha256_hex(canonical_request.encode("utf-8"))]
    )
    signing_key = _derive_signing_key(secret_access_key, date_stamp, region, "s3")
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    auth_header = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )

    full_url = f"{parsed.scheme}://{host}{canonical_uri}"
    if canonical_query:
        full_url = f"{full_url}?{canonical_query}"

    out_headers = {
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": auth_header,
    }
    if content_type is not None:
        out_headers["Content-Type"] = content_type
    if extra_headers:
        for k, v in extra_headers.items():
            if v is not None and str(v).strip():
                out_headers[str(k).strip().lower()] = str(v).strip()
    return full_url, out_headers


def _parse_rl(headers: httpx.Headers, status_code: int) -> RateLimitInfo:
    retry_after: float | None = None
    raw = headers.get("Retry-After")
    if raw is not None:
        try:
            retry_after = float(raw)
        except ValueError:
            retry_after = None
    scope = RateLimitScope.GLOBAL if status_code in (429, 503) else RateLimitScope.UNKNOWN
    return RateLimitInfo(retry_after=retry_after, scope=scope)


def _error_from_s3(status_code: int, rl: RateLimitInfo) -> ProviderError:
    if status_code == 429:
        return ProviderError(ProviderErrorCode.RATE_LIMITED, "R2 rate limited (HTTP 429).", True, status_code, rl)
    if status_code in (401, 403):
        return ProviderError(ProviderErrorCode.AUTH_ERROR, f"R2 auth/permission error (HTTP {status_code}).", False, status_code, rl)
    if status_code == 404:
        return ProviderError(ProviderErrorCode.NOT_FOUND, "R2 object not found (HTTP 404).", False, status_code, rl)
    if status_code == 413:
        return ProviderError(ProviderErrorCode.PAYLOAD_TOO_LARGE, "R2 payload too large (HTTP 413).", False, status_code, rl)
    if status_code >= 500:
        return ProviderError(ProviderErrorCode.SERVER_ERROR, f"R2 server error (HTTP {status_code}).", True, status_code, rl)
    return ProviderError(ProviderErrorCode.BAD_RESPONSE, f"Unexpected R2 HTTP {status_code}.", False, status_code, rl)


class CloudflareR2Adapter:
    """Async S3-compatible adapter for Cloudflare R2 behind ``StorageProviderAdapter``."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        region: str = "auto",
        key_prefix: str = "",
        timeout: float = 120.0,
        client: httpx.AsyncClient | None = None,
        max_chunk_bytes: int = R2_DEFAULT_MAX_CHUNK_BYTES,
    ) -> None:
        if not endpoint_url.strip() or not bucket.strip():
            raise ValueError("CloudflareR2Adapter requires endpoint_url and bucket.")
        if not access_key_id.strip() or not secret_access_key.strip():
            raise ValueError("CloudflareR2Adapter requires access_key_id and secret_access_key.")
        self._endpoint_url = endpoint_url.rstrip("/")
        self._bucket = bucket.strip()
        self._access_key_id = access_key_id.strip()
        self._secret_access_key = secret_access_key.strip()
        self._region = region.strip() or "auto"
        self._key_prefix = key_prefix.strip("/")
        self._timeout = timeout
        self._external_client = client is not None
        self._client = client
        self._max_chunk_bytes = max_chunk_bytes

    def __repr__(self) -> str:
        return f"CloudflareR2Adapter(bucket={self._bucket!r}, region={self._region!r})"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider="r2",
            supports_upload=True,
            supports_lookup=True,
            supports_list=True,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self._max_chunk_bytes,
            notes="Cloudflare R2 S3-compatible adapter (SigV4).",
        )

    async def __aenter__(self) -> CloudflareR2Adapter:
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
            raise RuntimeError("CloudflareR2Adapter must be used as an async context manager.")
        return self._client

    def _object_key(
        self,
        alias: str,
        name: str,
        *,
        transfer_id: str | None = None,
    ) -> str:
        safe_name = _sanitize_key_segment(name) or "chunk.bin"
        safe_tid = _sanitize_key_segment(transfer_id) if transfer_id else ""
        if not safe_tid:
            safe_tid = f"unscoped-{uuid.uuid4().hex[:12]}"
        parts = [p for p in (self._key_prefix, "transfers", safe_tid, safe_name) if p]
        return "/".join(parts)

    def _network_err(
        self,
        op: ProviderOperation,
        dest: DestinationRef,
        dispatch_ts: float,
        start_mono: float,
        exc: httpx.HTTPError,
        *,
        operation_id: str | None = None,
        trace_id: str | None = None,
        attempt_id: str | None = None,
    ) -> ProviderResult[Any]:
        code = ProviderErrorCode.TIMEOUT if isinstance(exc, httpx.TimeoutException) else ProviderErrorCode.NETWORK_ERROR
        is_connect_fail = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
        uncertain = bool(op == ProviderOperation.UPLOAD and not is_connect_fail)
        return ProviderResult(
            operation=op,
            destination=dest,
            ok=False,
            dispatch_ts=dispatch_ts,
            complete_ts=time.time(),
            latency_ms=(time.perf_counter() - start_mono) * 1000.0,
            error=ProviderError(code, f"R2 transport error: {type(exc).__name__}", retryable=True),
            operation_id=operation_id,
            uncertain=uncertain,
            trace_id=trace_id,
            attempt_id=attempt_id,
        )

    async def upload(
        self,
        destination: DestinationRef,
        chunk_id: int,
        data: bytes,
        *,
        filename: str | None = None,
        transfer_id: str | None = None,
        operation_id: str | None = None,
        trace_id: str | None = None,
        attempt_id: str | None = None,
    ) -> ProviderResult[RemoteObjectRef]:
        client = self._require_client()
        name = filename or f"chunk_{chunk_id:08d}.bin"
        safe_tid = _sanitize_key_segment(transfer_id) if transfer_id else ""
        key = self._object_key(destination.alias, name, transfer_id=safe_tid or None)
        chunk_sha = _sha256_hex(data)
        extra_meta: dict[str, str] = {"x-amz-meta-sha256": chunk_sha}
        if operation_id:
            extra_meta["x-amz-meta-operation-id"] = str(operation_id).strip()
        url, headers = _sign_s3_request(
            method="PUT",
            endpoint_url=self._endpoint_url,
            bucket=self._bucket,
            object_key=key,
            query=None,
            payload=data,
            access_key_id=self._access_key_id,
            secret_access_key=self._secret_access_key,
            region=self._region,
            content_type="application/octet-stream",
            extra_headers=extra_meta,
        )
        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.put(url, content=data, headers=headers)
        except httpx.HTTPError as exc:
            return self._network_err(
                ProviderOperation.UPLOAD, destination, dispatch_ts, start_mono, exc,
                operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
            )
        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        rl = _parse_rl(resp.headers, resp.status_code)
        if not (200 <= resp.status_code < 300):
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, dispatch_ts, complete_ts, latency_ms,
                bytes_transferred=len(data), status_code=resp.status_code, rate_limit=rl,
                error=_error_from_s3(resp.status_code, rl),
                operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
            )
        meta: dict[str, str] = {}
        if safe_tid:
            meta["transfer_id"] = safe_tid
        if operation_id:
            meta["operation_id"] = str(operation_id).strip()
        ref = RemoteObjectRef(
            provider="r2",
            destination_alias=destination.alias,
            remote_id=key,
            size_bytes=len(data),
            checksum_sha256=chunk_sha,
            container_id=self._bucket,
            metadata=meta,
        )
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, dispatch_ts, complete_ts, latency_ms,
            value=ref, bytes_transferred=len(data), status_code=resp.status_code, rate_limit=rl,
            operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
        )

    async def reconcile_upload(
        self,
        destination: DestinationRef,
        chunk_id: int,
        *,
        size_bytes: int,
        sha256: str,
        transfer_id: str | None = None,
        operation_id: str | None = None,
        filename: str | None = None,
        trace_id: str | None = None,
        attempt_id: str | None = None,
    ) -> ProviderResult[RemoteObjectRef]:
        """Reconcile an uncertain upload via signed HEAD on the deterministic key."""
        client = self._require_client()
        name = filename or f"chunk_{chunk_id:08d}.bin"
        safe_tid = _sanitize_key_segment(transfer_id) if transfer_id else ""
        if not safe_tid:
            now = time.time()
            return ProviderResult(
                ProviderOperation.LOOKUP, destination, False, now, now, 0.0,
                error=ProviderError(ProviderErrorCode.NOT_FOUND, "Cannot reconcile R2 key without transfer_id.", False),
                operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
            )
        key = self._object_key(destination.alias, name, transfer_id=safe_tid)
        url, headers = _sign_s3_request(
            method="HEAD",
            endpoint_url=self._endpoint_url,
            bucket=self._bucket,
            object_key=key,
            query=None,
            payload=b"",
            access_key_id=self._access_key_id,
            secret_access_key=self._secret_access_key,
            region=self._region,
        )
        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.head(url, headers=headers)
        except httpx.HTTPError as exc:
            return self._network_err(
                ProviderOperation.LOOKUP, destination, dispatch_ts, start_mono, exc,
                operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
            )
        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        rl = _parse_rl(resp.headers, resp.status_code)
        if not (200 <= resp.status_code < 300):
            return ProviderResult(
                ProviderOperation.LOOKUP, destination, False, dispatch_ts, complete_ts, latency_ms,
                status_code=resp.status_code, rate_limit=rl, error=_error_from_s3(resp.status_code, rl),
                operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
            )
        cl = resp.headers.get("Content-Length")
        remote_size = int(cl) if cl and cl.isdigit() else None
        remote_sha = (resp.headers.get("x-amz-meta-sha256") or "").strip().lower()
        remote_op = (resp.headers.get("x-amz-meta-operation-id") or "").strip()
        expected_sha = (sha256 or "").strip().lower()
        if remote_op and operation_id and remote_op == operation_id:
            if (remote_size is not None and remote_size != size_bytes) or (remote_sha and expected_sha and remote_sha != expected_sha):
                return ProviderResult(
                    ProviderOperation.LOOKUP, destination, False, dispatch_ts, complete_ts, latency_ms,
                    status_code=409, rate_limit=rl,
                    error=ProviderError(ProviderErrorCode.CONFLICT, "R2 object metadata conflicts with operation_id.", False, 409),
                    operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
                )
        if remote_size is not None and remote_size != size_bytes:
            return ProviderResult(
                ProviderOperation.LOOKUP, destination, False, dispatch_ts, complete_ts, latency_ms,
                status_code=409, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.CONFLICT, "R2 object size does not match expected chunk.", False, 409),
                operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
            )
        if remote_sha and expected_sha and remote_sha != expected_sha:
            return ProviderResult(
                ProviderOperation.LOOKUP, destination, False, dispatch_ts, complete_ts, latency_ms,
                status_code=409, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.CONFLICT, "R2 object digest does not match expected chunk.", False, 409),
                operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
            )
        meta = {"transfer_id": safe_tid}
        if remote_op or operation_id:
            meta["operation_id"] = remote_op or str(operation_id)
        return ProviderResult(
            ProviderOperation.LOOKUP, destination, True, dispatch_ts, complete_ts, latency_ms,
            value=RemoteObjectRef(
                provider="r2",
                destination_alias=destination.alias,
                remote_id=key,
                size_bytes=remote_size if remote_size is not None else size_bytes,
                checksum_sha256=remote_sha or expected_sha or None,
                container_id=self._bucket,
                metadata=meta,
            ),
            status_code=resp.status_code, rate_limit=rl,
            operation_id=operation_id, replayed=True, trace_id=trace_id, attempt_id=attempt_id,
        )

    async def lookup(self, destination: DestinationRef, remote_id: str) -> ProviderResult[RemoteObjectRef]:
        client = self._require_client()
        url, headers = _sign_s3_request(
            method="HEAD",
            endpoint_url=self._endpoint_url,
            bucket=self._bucket,
            object_key=remote_id,
            query=None,
            payload=b"",
            access_key_id=self._access_key_id,
            secret_access_key=self._secret_access_key,
            region=self._region,
        )
        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.head(url, headers=headers)
        except httpx.HTTPError as exc:
            return self._network_err(ProviderOperation.LOOKUP, destination, dispatch_ts, start_mono, exc)
        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        rl = _parse_rl(resp.headers, resp.status_code)
        if not (200 <= resp.status_code < 300):
            return ProviderResult(
                ProviderOperation.LOOKUP, destination, False, dispatch_ts, complete_ts, latency_ms,
                status_code=resp.status_code, rate_limit=rl, error=_error_from_s3(resp.status_code, rl),
            )
        cl = resp.headers.get("Content-Length")
        size = int(cl) if cl and cl.isdigit() else None
        return ProviderResult(
            ProviderOperation.LOOKUP, destination, True, dispatch_ts, complete_ts, latency_ms,
            value=RemoteObjectRef(provider="r2", destination_alias=destination.alias, remote_id=remote_id, size_bytes=size, container_id=self._bucket),
            status_code=resp.status_code, rate_limit=rl,
        )

    async def list_objects(
        self,
        destination: DestinationRef,
        *,
        limit: int = 100,
        cursor: str | None = None,
    ) -> ProviderResult[list[RemoteObjectRef]]:
        client = self._require_client()
        prefix = "/".join(p for p in (self._key_prefix, "transfers") if p) + "/"
        query: dict[str, str] = {"list-type": "2", "max-keys": str(limit), "prefix": prefix}
        if cursor:
            query["continuation-token"] = cursor
        url, headers = _sign_s3_request(
            method="GET",
            endpoint_url=self._endpoint_url,
            bucket=self._bucket,
            object_key="",
            query=query,
            payload=b"",
            access_key_id=self._access_key_id,
            secret_access_key=self._secret_access_key,
            region=self._region,
        )
        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            return self._network_err(ProviderOperation.LIST, destination, dispatch_ts, start_mono, exc)
        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        rl = _parse_rl(resp.headers, resp.status_code)
        if not (200 <= resp.status_code < 300):
            return ProviderResult(
                ProviderOperation.LIST, destination, False, dispatch_ts, complete_ts, latency_ms,
                status_code=resp.status_code, rate_limit=rl, error=_error_from_s3(resp.status_code, rl),
            )
        refs: list[RemoteObjectRef] = []
        try:
            root = ET.fromstring(resp.text)
            for node in root.iter():
                if node.tag.endswith("Contents"):
                    key_text = ""
                    size_val: int | None = None
                    for child in node:
                        if child.tag.endswith("Key") and child.text:
                            key_text = child.text
                        elif child.tag.endswith("Size") and child.text and child.text.isdigit():
                            size_val = int(child.text)
                    if key_text:
                        refs.append(RemoteObjectRef(provider="r2", destination_alias=destination.alias, remote_id=key_text, size_bytes=size_val, container_id=self._bucket))
        except ET.ParseError:
            return ProviderResult(
                ProviderOperation.LIST, destination, False, dispatch_ts, complete_ts, latency_ms,
                status_code=resp.status_code, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.BAD_RESPONSE, "Malformed R2 ListObjectsV2 XML.", False, resp.status_code, rl),
            )
        return ProviderResult(
            ProviderOperation.LIST, destination, True, dispatch_ts, complete_ts, latency_ms,
            value=refs, status_code=resp.status_code, rate_limit=rl,
        )

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        client = self._require_client()
        dest = DestinationRef(provider="r2", alias=remote_ref.destination_alias)
        url, headers = _sign_s3_request(
            method="GET",
            endpoint_url=self._endpoint_url,
            bucket=self._bucket,
            object_key=remote_ref.remote_id,
            query=None,
            payload=b"",
            access_key_id=self._access_key_id,
            secret_access_key=self._secret_access_key,
            region=self._region,
        )
        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            return self._network_err(ProviderOperation.DOWNLOAD, dest, dispatch_ts, start_mono, exc)
        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        rl = _parse_rl(resp.headers, resp.status_code)
        if not (200 <= resp.status_code < 300):
            return ProviderResult(
                ProviderOperation.DOWNLOAD, dest, False, dispatch_ts, complete_ts, latency_ms,
                status_code=resp.status_code, rate_limit=rl, error=_error_from_s3(resp.status_code, rl),
            )
        data = resp.content
        if remote_ref.checksum_sha256 is not None and _sha256_hex(data) != remote_ref.checksum_sha256:
            return ProviderResult(
                ProviderOperation.DOWNLOAD, dest, False, dispatch_ts, complete_ts, latency_ms,
                bytes_transferred=len(data), status_code=resp.status_code, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.CHECKSUM_MISMATCH, "Downloaded R2 chunk SHA-256 mismatch.", False, resp.status_code, rl),
            )
        return ProviderResult(
            ProviderOperation.DOWNLOAD, dest, True, dispatch_ts, complete_ts, latency_ms,
            value=data, bytes_transferred=len(data), status_code=resp.status_code, rate_limit=rl,
        )

    async def delete(self, remote_ref: RemoteObjectRef) -> ProviderResult[bool]:
        client = self._require_client()
        dest = DestinationRef(provider="r2", alias=remote_ref.destination_alias)
        url, headers = _sign_s3_request(
            method="DELETE",
            endpoint_url=self._endpoint_url,
            bucket=self._bucket,
            object_key=remote_ref.remote_id,
            query=None,
            payload=b"",
            access_key_id=self._access_key_id,
            secret_access_key=self._secret_access_key,
            region=self._region,
        )
        dispatch_ts = time.time()
        start_mono = time.perf_counter()
        try:
            resp = await client.delete(url, headers=headers)
        except httpx.HTTPError as exc:
            return self._network_err(ProviderOperation.DELETE, dest, dispatch_ts, start_mono, exc)
        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        rl = _parse_rl(resp.headers, resp.status_code)
        if not (200 <= resp.status_code < 300):
            return ProviderResult(
                ProviderOperation.DELETE, dest, False, dispatch_ts, complete_ts, latency_ms,
                status_code=resp.status_code, rate_limit=rl, error=_error_from_s3(resp.status_code, rl),
            )
        return ProviderResult(
            ProviderOperation.DELETE, dest, True, dispatch_ts, complete_ts, latency_ms,
            value=True, status_code=resp.status_code, rate_limit=rl,
        )
