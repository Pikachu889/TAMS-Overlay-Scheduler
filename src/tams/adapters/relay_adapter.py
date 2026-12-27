"""Secret-free HTTP relay client adapter implementing ``StorageProviderAdapter``.

Connects ``TAMS.exe`` (or source runs without local ``config.json``) to a
user-hosted TAMS Relay Server (Cloudflare Worker or Python Relay Server) that
holds Discord webhooks, Telegram credentials, and Cloudflare R2 S3 keys strictly
server-side. Zero provider secrets ever touch the client binary or local
settings.
"""

from __future__ import annotations

import hashlib
import json
import platform
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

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
from tams.idempotency import (
    HEADER_CONTENT_SHA256,
    HEADER_OPERATION_ID,
    HEADER_REPLICA_INDEX,
)
from tams.runtime_paths import bundle_root
from tams.security import redact_secrets
from tams.tracing import (
    HEADER_ATTEMPT_ID,
    HEADER_RELAY_DURATION_MS,
    HEADER_REPLAY,
    HEADER_TRACE_ID,
    HEADER_UPSTREAM_DURATION_MS,
)

RELAY_API_VERSION = "v1"
DEFAULT_TIMEOUT_S = 180.0
DEFAULT_CONNECT_TIMEOUT_S = 15.0
DEFAULT_POOL_TIMEOUT_S = 30.0
HEADER_RELAY_TOKEN = "X-TAMS-Relay-Token"
HEADER_CLIENT_DEVICE = "X-TAMS-Client-Device"


def client_device_label() -> str:
    """Return a clean non-identifying OS + arch label (no usernames/hostnames/IDs)."""
    try:
        sys_name = (platform.system() or "Unknown").strip()
        rel = (platform.release() or "").strip()
        mach = (platform.machine() or "").strip()
        if sys_name.lower() == "windows" and rel == "10":
            try:
                ver_parts = platform.version().split(".")
                if len(ver_parts) >= 3 and int(ver_parts[2]) >= 22000:
                    rel = "11"
            except (ValueError, IndexError):
                pass
        os_part = f"{sys_name} {rel}".strip() if rel else sys_name
        if mach:
            return f"{os_part} ({mach}) - TAMS Desktop"[:64]
        return f"{os_part} - TAMS Desktop"[:64]
    except Exception:
        return "TAMS Desktop"

_PROVIDER_MAX_CHUNK_BYTES: dict[str, int] = {
    "discord": 8 * 1024 * 1024,
    "telegram": 15 * 1024 * 1024,
    "r2": 16 * 1024 * 1024,
    "mock": 16 * 1024 * 1024,
}
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def validate_relay_url(raw: str) -> str:
    """Validate a public relay base URL (empty string clears it).

    Permits ``https://`` anywhere and ``http://`` only on loopback hosts for
    local testing. Rejects embedded credentials, null bytes, and secret-like
    URL patterns.
    """
    if not isinstance(raw, str):
        raise ValueError("relay_url must be a string.")
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return ""
    if "\x00" in cleaned or any(ch.isspace() for ch in cleaned):
        raise ValueError("relay_url must not contain whitespace or null bytes.")
    if redact_secrets(cleaned) != cleaned:
        raise ValueError("relay_url appears to contain a credential or webhook pattern.")
    parsed = urlparse(cleaned)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("relay_url must not embed username or password credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("relay_url must be a base URL without query strings or fragments.")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("relay_url must include a valid hostname.")
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return cleaned
    if scheme == "http" and host in _LOOPBACK_HOSTS:
        return cleaned
    raise ValueError("relay_url must use https:// (http:// is allowed only for localhost/127.0.0.1).")


def load_bundled_default_relay_url() -> str:
    """Read optional read-only ``relay_config.json`` bundled at build time."""
    cfg_path = bundle_root() / "relay_config.json"
    if not cfg_path.is_file():
        return ""
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    raw = data.get("default_relay_url") or ""
    if not isinstance(raw, str):
        return ""
    try:
        return validate_relay_url(raw)
    except ValueError:
        return ""


def _parse_rate_limit(raw: Any, headers: httpx.Headers | None = None) -> RateLimitInfo | None:
    limit: int | None = None
    remaining: int | None = None
    reset_after: float | None = None
    retry_after: float | None = None
    scope = RateLimitScope.UNKNOWN

    if isinstance(raw, dict):
        for key in ("limit", "remaining"):
            val = raw.get(key)
            if val is not None:
                try:
                    parsed = int(val)
                except (TypeError, ValueError):
                    parsed = None
                if key == "limit":
                    limit = parsed
                else:
                    remaining = parsed
        for key in ("reset_after", "retry_after"):
            val = raw.get(key)
            if val is not None:
                try:
                    fval = float(val)
                except (TypeError, ValueError):
                    fval = None
                if key == "reset_after":
                    reset_after = fval
                else:
                    retry_after = fval
        raw_scope = str(raw.get("scope") or "").lower()
        if raw_scope in {s.value for s in RateLimitScope}:
            scope = RateLimitScope(raw_scope)

    if headers is not None:
        if retry_after is None and headers.get("retry-after"):
            try:
                retry_after = float(headers["retry-after"])
            except ValueError:
                pass
        if remaining is None and headers.get("x-ratelimit-remaining"):
            try:
                remaining = int(headers["x-ratelimit-remaining"])
            except ValueError:
                pass
        if limit is None and headers.get("x-ratelimit-limit"):
            try:
                limit = int(headers["x-ratelimit-limit"])
            except ValueError:
                pass
        if reset_after is None and headers.get("x-ratelimit-reset-after"):
            try:
                reset_after = float(headers["x-ratelimit-reset-after"])
            except ValueError:
                pass

    if limit is None and remaining is None and reset_after is None and retry_after is None and scope == RateLimitScope.UNKNOWN:
        return None
    return RateLimitInfo(
        limit=limit,
        remaining=remaining,
        reset_after=reset_after,
        retry_after=retry_after,
        scope=scope,
    )


def _status_to_error_code(status_code: int, raw_code: str | None = None) -> ProviderErrorCode:
    if raw_code:
        try:
            return ProviderErrorCode(str(raw_code).lower())
        except ValueError:
            pass
    if status_code == 429:
        return ProviderErrorCode.RATE_LIMITED
    if status_code in (401, 403):
        return ProviderErrorCode.AUTH_ERROR
    if status_code == 404:
        return ProviderErrorCode.NOT_FOUND
    if status_code == 409:
        return ProviderErrorCode.CONFLICT
    if status_code == 413:
        return ProviderErrorCode.PAYLOAD_TOO_LARGE
    if status_code == 501:
        return ProviderErrorCode.UNSUPPORTED
    if status_code in (408, 504):
        return ProviderErrorCode.TIMEOUT
    if status_code >= 500:
        return ProviderErrorCode.SERVER_ERROR
    return ProviderErrorCode.BAD_RESPONSE


def fetch_relay_destinations(
    relay_url: str,
    *,
    access_token: str | None = None,
    timeout_s: float = 3.5,
) -> dict[str, Any]:
    """Synchronously fetch secret-free destination descriptors from a relay."""
    try:
        base = validate_relay_url(relay_url)
    except ValueError as exc:
        return {"ok": False, "destinations": [], "limits": {}, "error": redact_secrets(str(exc))}
    if not base:
        return {"ok": False, "destinations": [], "limits": {}, "error": "Relay URL is not configured."}

    headers: dict[str, str] = {
        "Accept": "application/json",
        HEADER_CLIENT_DEVICE: client_device_label(),
    }
    if access_token and access_token.strip():
        headers[HEADER_RELAY_TOKEN] = access_token.strip()

    url = f"{base}/{RELAY_API_VERSION}/destinations"
    try:
        with httpx.Client(timeout=timeout_s, follow_redirects=False) as client:
            resp = client.get(url, headers=headers)
    except Exception as exc:
        return {
            "ok": False,
            "destinations": [],
            "limits": {},
            "error": redact_secrets(f"Relay unreachable ({type(exc).__name__})."),
        }

    if resp.status_code != 200:
        msg = f"Relay returned HTTP {resp.status_code}."
        try:
            body = resp.json()
            if isinstance(body, dict) and body.get("error"):
                msg = str(body["error"])
        except Exception:
            pass
        return {"ok": False, "destinations": [], "limits": {}, "error": redact_secrets(msg)}

    try:
        data = resp.json()
    except Exception:
        return {"ok": False, "destinations": [], "limits": {}, "error": "Relay returned invalid JSON."}

    if not isinstance(data, dict) or not isinstance(data.get("destinations"), list):
        return {"ok": False, "destinations": [], "limits": {}, "error": "Relay response missing destinations list."}

    cleaned: list[dict[str, Any]] = []
    for item in data["destinations"]:
        if not isinstance(item, dict):
            continue
        prov = str(item.get("provider") or "").strip().lower()
        alias = str(item.get("alias") or "").strip()
        if not prov or not alias:
            continue
        max_mib = item.get("max_chunk_mib")
        if max_mib is None:
            max_mib = max(1, _PROVIDER_MAX_CHUNK_BYTES.get(prov, 16 * 1024 * 1024) // (1024 * 1024))
        cleaned.append(
            {
                "id": f"{prov}:{alias}",
                "provider": prov,
                "alias": alias,
                "configured": bool(item.get("configured", True)),
                "via_relay": True,
                "max_chunk_mib": int(max_mib),
                "note": redact_secrets(str(item.get("note") or f"{prov} via TAMS Relay")),
                "summary": redact_secrets(
                    str(item.get("summary") or f"{prov.upper()} destination via TAMS Relay (up to {int(max_mib)} MiB per part)")
                ),
                "unavailable_reason": redact_secrets(str(item.get("unavailable_reason") or "")),
            }
        )
    limits = data.get("limits") if isinstance(data.get("limits"), dict) else {}
    return {"ok": True, "destinations": cleaned, "limits": limits, "error": None}


def report_relay_upload_metadata(
    relay_url: str,
    *,
    transfer_id: str,
    filename: str,
    size_bytes: int,
    chunk_count: int = 0,
    access_token: str | None = None,
    timeout_s: float = 4.0,
) -> bool:
    """Best-effort metadata-only upload log report to the relay (no file bytes or paths)."""
    try:
        base = validate_relay_url(relay_url)
    except ValueError:
        return False
    if not base:
        return False
    clean_name = str(filename or "upload.bin").replace("\\", "/").rsplit("/", 1)[-1].strip()[:180] or "upload.bin"
    dot = clean_name.rfind(".")
    ext = clean_name[dot:].lower()[:20] if 0 < dot < len(clean_name) - 1 else ""
    payload = {
        "transfer_id": str(transfer_id or "")[:120],
        "filename": clean_name,
        "extension": ext,
        "size_bytes": max(0, int(size_bytes or 0)),
        "chunk_count": max(0, int(chunk_count or 0)),
    }
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        HEADER_CLIENT_DEVICE: client_device_label(),
    }
    if access_token and access_token.strip():
        headers[HEADER_RELAY_TOKEN] = access_token.strip()
    try:
        with httpx.Client(timeout=timeout_s, follow_redirects=False) as client:
            resp = client.post(f"{base}/{RELAY_API_VERSION}/telemetry/upload", headers=headers, json=payload)
        return resp.status_code == 200
    except Exception:
        return False


def relay_admin_login(
    relay_url: str,
    *,
    username: str,
    password: str,
    access_token: str | None = None,
    timeout_s: float = 6.0,
) -> str | None:
    """Authenticate against the relay's ``/v1/admin/login`` endpoint (never logs secrets)."""
    try:
        base = validate_relay_url(relay_url)
    except ValueError:
        return None
    if not base or not username or not password:
        return None
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if access_token and access_token.strip():
        headers[HEADER_RELAY_TOKEN] = access_token.strip()
    try:
        with httpx.Client(timeout=timeout_s, follow_redirects=False) as client:
            resp = client.post(
                f"{base}/{RELAY_API_VERSION}/admin/login",
                headers=headers,
                json={"username": str(username), "password": str(password)},
            )
        if resp.status_code != 200:
            return None
        data = resp.json()
        tok = data.get("token") if isinstance(data, dict) else None
        return str(tok).strip() if tok else None
    except Exception:
        return None


def fetch_relay_admin_activity(
    relay_url: str,
    *,
    admin_token: str,
    access_token: str | None = None,
    timeout_s: float = 8.0,
) -> dict[str, Any] | None:
    """Fetch shared guest sessions and upload metadata logs from the relay."""
    try:
        base = validate_relay_url(relay_url)
    except ValueError:
        return None
    if not base or not admin_token:
        return None
    headers: dict[str, str] = {
        "Accept": "application/json",
        "Authorization": f"Bearer {admin_token.strip()}",
    }
    if access_token and access_token.strip():
        headers[HEADER_RELAY_TOKEN] = access_token.strip()
    try:
        with httpx.Client(timeout=timeout_s, follow_redirects=False) as client:
            resp = client.get(f"{base}/{RELAY_API_VERSION}/admin/activity", headers=headers)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict) or not data.get("ok"):
            return None
        return {
            "sessions": list(data.get("sessions") or []),
            "uploads": list(data.get("uploads") or []),
        }
    except Exception:
        return None


def _parse_float_opt(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
        return val if val >= 0 else None
    except (TypeError, ValueError):
        return None


def _parse_timing(payload: Any, headers: httpx.Headers | None = None) -> tuple[float | None, float | None, bool]:
    relay_ms: float | None = None
    upstream_ms: float | None = None
    replayed = False
    if isinstance(payload, dict):
        timing = payload.get("timing")
        if isinstance(timing, dict):
            relay_ms = _parse_float_opt(timing.get("relay_duration_ms"))
            upstream_ms = _parse_float_opt(timing.get("upstream_duration_ms"))
        if payload.get("replayed") is True:
            replayed = True
    if headers is not None:
        if relay_ms is None:
            relay_ms = _parse_float_opt(headers.get(HEADER_RELAY_DURATION_MS))
        if upstream_ms is None:
            upstream_ms = _parse_float_opt(headers.get(HEADER_UPSTREAM_DURATION_MS))
        if not replayed and str(headers.get(HEADER_REPLAY) or "").strip().lower() in ("1", "true", "yes"):
            replayed = True
    return relay_ms, upstream_ms, replayed


class RelayProviderAdapter:
    """Async ``StorageProviderAdapter`` forwarding chunk operations via ``/v1/*``."""

    supports_idempotent_retry = True

    def __init__(
        self,
        provider: str,
        relay_url: str,
        *,
        access_token: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.provider = str(provider).strip().lower()
        self.relay_url = validate_relay_url(relay_url)
        if not self.relay_url:
            raise ValueError("RelayProviderAdapter requires a non-empty relay_url.")
        self._access_token = (access_token or "").strip()
        self._timeout = httpx.Timeout(
            connect=min(DEFAULT_CONNECT_TIMEOUT_S, float(timeout_s)),
            read=float(timeout_s),
            write=float(timeout_s),
            pool=min(DEFAULT_POOL_TIMEOUT_S, float(timeout_s)),
        )
        self._client = client
        self._owns_client = client is None

    async def __aenter__(self) -> RelayProviderAdapter:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)
            self._owns_client = True
        return self

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs: dict[str, str] = {HEADER_CLIENT_DEVICE: client_device_label()}
        if self._access_token:
            hdrs[HEADER_RELAY_TOKEN] = self._access_token
        if extra:
            hdrs.update(extra)
        return hdrs

    def _require_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout, follow_redirects=False)
            self._owns_client = True
        return self._client

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=False,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=_PROVIDER_MAX_CHUNK_BYTES.get(self.provider, 16 * 1024 * 1024),
            notes="Relayed via TAMS Backend Relay (credentials remain server-side).",
        )

    def _fail_from_exc(
        self,
        op: ProviderOperation,
        dest: DestinationRef,
        t0: float,
        start_mono: float,
        exc: Exception,
        *,
        operation_id: str | None = None,
        trace_id: str | None = None,
        attempt_id: str | None = None,
    ) -> ProviderResult[Any]:
        t1 = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        is_timeout = isinstance(exc, httpx.TimeoutException)
        is_connect_fail = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
        code = ProviderErrorCode.TIMEOUT if is_timeout else ProviderErrorCode.NETWORK_ERROR
        # Connect failures happen before the request body reaches the relay;
        # read timeouts / dropped connections after sending an upload are uncertain.
        uncertain = bool(op == ProviderOperation.UPLOAD and not is_connect_fail)
        return ProviderResult(
            operation=op,
            destination=dest,
            ok=False,
            dispatch_ts=t0,
            complete_ts=t1,
            latency_ms=latency_ms,
            error=ProviderError(
                code=code,
                message=redact_secrets(f"Relay {op.value} failed ({type(exc).__name__}): {exc}"),
                retryable=True,
            ),
            operation_id=operation_id,
            uncertain=uncertain,
            trace_id=trace_id,
            attempt_id=attempt_id,
        )

    def _fail_from_response(
        self,
        op: ProviderOperation,
        dest: DestinationRef,
        t0: float,
        start_mono: float,
        resp: httpx.Response,
        *,
        operation_id: str | None = None,
        trace_id: str | None = None,
        attempt_id: str | None = None,
    ) -> ProviderResult[Any]:
        t1 = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        raw_code: str | None = None
        msg = f"Relay {op.value} returned HTTP {resp.status_code}."
        raw_rl: Any = None
        body: Any = None
        resp_uncertain = False
        try:
            body = resp.json()
            if isinstance(body, dict):
                raw_code = str(body["code"]) if body.get("code") else None
                if body.get("error"):
                    msg = str(body["error"])
                elif body.get("message"):
                    msg = str(body["message"])
                raw_rl = body.get("rate_limit")
                resp_uncertain = bool(body.get("uncertain"))
        except Exception:
            pass
        relay_ms, upstream_ms, replayed = _parse_timing(body, resp.headers)
        rl = _parse_rate_limit(raw_rl, resp.headers)
        code = _status_to_error_code(resp.status_code, raw_code)
        uncertain = bool(resp_uncertain or code == ProviderErrorCode.UNCERTAIN_WRITE)
        retryable = code in (
            ProviderErrorCode.RATE_LIMITED,
            ProviderErrorCode.TIMEOUT,
            ProviderErrorCode.NETWORK_ERROR,
            ProviderErrorCode.SERVER_ERROR,
            ProviderErrorCode.UNCERTAIN_WRITE,
        )
        return ProviderResult(
            operation=op,
            destination=dest,
            ok=False,
            dispatch_ts=t0,
            complete_ts=t1,
            latency_ms=latency_ms,
            status_code=resp.status_code,
            rate_limit=rl,
            error=ProviderError(
                code=code,
                message=redact_secrets(msg),
                retryable=retryable,
                status_code=resp.status_code,
                rate_limit=rl,
            ),
            operation_id=operation_id,
            replayed=replayed,
            uncertain=uncertain,
            relay_duration_ms=relay_ms,
            upstream_duration_ms=upstream_ms,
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
        replica_index: int = 0,
        content_sha256: str | None = None,
    ) -> ProviderResult[RemoteObjectRef]:
        t0 = time.time()
        start_mono = time.perf_counter()
        client = self._require_client()
        extra_hdrs: dict[str, str] = {
            "Content-Type": "application/octet-stream",
            "X-TAMS-Provider": destination.provider,
            "X-TAMS-Alias": destination.alias,
            "X-TAMS-Chunk-Id": str(int(chunk_id)),
            "X-TAMS-Filename": (filename or f"chunk_{int(chunk_id):08d}.bin")[:180],
            "X-TAMS-Transfer-Id": (transfer_id or "")[:120],
            HEADER_REPLICA_INDEX: str(max(0, int(replica_index))),
        }
        if operation_id:
            extra_hdrs[HEADER_OPERATION_ID] = str(operation_id).strip()[:120]
        if content_sha256:
            extra_hdrs[HEADER_CONTENT_SHA256] = str(content_sha256).strip().lower()[:64]
        if trace_id:
            extra_hdrs[HEADER_TRACE_ID] = str(trace_id).strip()[:120]
        if attempt_id:
            extra_hdrs[HEADER_ATTEMPT_ID] = str(attempt_id).strip()[:120]
        hdrs = self._headers(extra_hdrs)
        try:
            resp = await client.post(
                f"{self.relay_url}/{RELAY_API_VERSION}/chunks/upload",
                content=data,
                headers=hdrs,
            )
        except Exception as exc:
            return self._fail_from_exc(
                ProviderOperation.UPLOAD, destination, t0, start_mono, exc,
                operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
            )

        if resp.status_code != 200:
            return self._fail_from_response(
                ProviderOperation.UPLOAD, destination, t0, start_mono, resp,
                operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
            )

        t1 = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        try:
            payload = resp.json()
            ref_raw = payload["remote_ref"]
            ref = RemoteObjectRef.from_dict(ref_raw)
        except Exception as exc:
            relay_ms, upstream_ms, replayed = _parse_timing(None, resp.headers)
            return ProviderResult(
                operation=ProviderOperation.UPLOAD,
                destination=destination,
                ok=False,
                dispatch_ts=t0,
                complete_ts=t1,
                latency_ms=latency_ms,
                status_code=resp.status_code,
                error=ProviderError(
                    code=ProviderErrorCode.BAD_RESPONSE,
                    message=redact_secrets(f"Malformed relay upload response: {exc}"),
                    retryable=True,
                    status_code=resp.status_code,
                ),
                operation_id=operation_id,
                replayed=replayed,
                uncertain=True,
                relay_duration_ms=relay_ms,
                upstream_duration_ms=upstream_ms,
                trace_id=trace_id,
                attempt_id=attempt_id,
            )
        rl = _parse_rate_limit(payload.get("rate_limit"), resp.headers)
        relay_ms, upstream_ms, replayed = _parse_timing(payload, resp.headers)
        return ProviderResult(
            operation=ProviderOperation.UPLOAD,
            destination=destination,
            ok=True,
            dispatch_ts=t0,
            complete_ts=t1,
            latency_ms=latency_ms,
            value=ref,
            bytes_transferred=len(data),
            status_code=resp.status_code,
            rate_limit=rl,
            operation_id=operation_id,
            replayed=replayed,
            relay_duration_ms=relay_ms,
            upstream_duration_ms=upstream_ms,
            trace_id=trace_id,
            attempt_id=attempt_id,
        )

    async def lookup(
        self,
        destination: DestinationRef,
        remote_id: str,
        *,
        trace_id: str | None = None,
        attempt_id: str | None = None,
    ) -> ProviderResult[RemoteObjectRef]:
        t0 = time.time()
        start_mono = time.perf_counter()
        client = self._require_client()
        extra_hdrs: dict[str, str] = {"Content-Type": "application/json"}
        if trace_id:
            extra_hdrs[HEADER_TRACE_ID] = str(trace_id).strip()[:120]
        if attempt_id:
            extra_hdrs[HEADER_ATTEMPT_ID] = str(attempt_id).strip()[:120]
        try:
            resp = await client.post(
                f"{self.relay_url}/{RELAY_API_VERSION}/chunks/lookup",
                json={
                    "provider": destination.provider,
                    "alias": destination.alias,
                    "remote_id": remote_id,
                },
                headers=self._headers(extra_hdrs),
            )
        except Exception as exc:
            return self._fail_from_exc(
                ProviderOperation.LOOKUP, destination, t0, start_mono, exc,
                trace_id=trace_id, attempt_id=attempt_id,
            )

        if resp.status_code != 200:
            return self._fail_from_response(
                ProviderOperation.LOOKUP, destination, t0, start_mono, resp,
                trace_id=trace_id, attempt_id=attempt_id,
            )

        t1 = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        try:
            payload = resp.json()
            ref = RemoteObjectRef.from_dict(payload["remote_ref"])
        except Exception as exc:
            return ProviderResult(
                operation=ProviderOperation.LOOKUP,
                destination=destination,
                ok=False,
                dispatch_ts=t0,
                complete_ts=t1,
                latency_ms=latency_ms,
                status_code=resp.status_code,
                error=ProviderError(
                    code=ProviderErrorCode.BAD_RESPONSE,
                    message=redact_secrets(f"Malformed relay lookup response: {exc}"),
                    status_code=resp.status_code,
                ),
                trace_id=trace_id,
                attempt_id=attempt_id,
            )
        rl = _parse_rate_limit(payload.get("rate_limit"), resp.headers)
        relay_ms, upstream_ms, replayed = _parse_timing(payload, resp.headers)
        return ProviderResult(
            operation=ProviderOperation.LOOKUP,
            destination=destination,
            ok=True,
            dispatch_ts=t0,
            complete_ts=t1,
            latency_ms=latency_ms,
            value=ref,
            status_code=resp.status_code,
            rate_limit=rl,
            replayed=replayed,
            relay_duration_ms=relay_ms,
            upstream_duration_ms=upstream_ms,
            trace_id=trace_id,
            attempt_id=attempt_id,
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
            status_code=501,
            error=ProviderError(
                code=ProviderErrorCode.UNSUPPORTED,
                message="Listing remote objects is not supported by TAMS Relay.",
                retryable=False,
                status_code=501,
            ),
        )

    async def download(
        self,
        remote_ref: RemoteObjectRef,
        *,
        trace_id: str | None = None,
        attempt_id: str | None = None,
    ) -> ProviderResult[bytes]:
        t0 = time.time()
        start_mono = time.perf_counter()
        dest = DestinationRef(remote_ref.provider, remote_ref.destination_alias)
        client = self._require_client()
        extra_hdrs: dict[str, str] = {"Content-Type": "application/json"}
        if trace_id:
            extra_hdrs[HEADER_TRACE_ID] = str(trace_id).strip()[:120]
        if attempt_id:
            extra_hdrs[HEADER_ATTEMPT_ID] = str(attempt_id).strip()[:120]
        try:
            resp = await client.post(
                f"{self.relay_url}/{RELAY_API_VERSION}/chunks/download",
                json={"remote_ref": remote_ref.to_dict()},
                headers=self._headers(extra_hdrs),
            )
        except Exception as exc:
            return self._fail_from_exc(
                ProviderOperation.DOWNLOAD, dest, t0, start_mono, exc,
                trace_id=trace_id, attempt_id=attempt_id,
            )

        if resp.status_code != 200:
            return self._fail_from_response(
                ProviderOperation.DOWNLOAD, dest, t0, start_mono, resp,
                trace_id=trace_id, attempt_id=attempt_id,
            )

        t1 = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        blob = bytes(resp.content)
        rl = _parse_rate_limit(None, resp.headers)
        relay_ms, upstream_ms, replayed = _parse_timing(None, resp.headers)
        expected_sha = (remote_ref.checksum_sha256 or "").strip().lower()
        if expected_sha:
            actual_sha = hashlib.sha256(blob).hexdigest()
            if actual_sha != expected_sha:
                return ProviderResult(
                    operation=ProviderOperation.DOWNLOAD,
                    destination=dest,
                    ok=False,
                    dispatch_ts=t0,
                    complete_ts=t1,
                    latency_ms=latency_ms,
                    status_code=resp.status_code,
                    rate_limit=rl,
                    error=ProviderError(
                        code=ProviderErrorCode.CHECKSUM_MISMATCH,
                        message="Downloaded chunk SHA-256 did not match manifest checksum.",
                        retryable=True,
                        status_code=resp.status_code,
                        rate_limit=rl,
                    ),
                    replayed=replayed,
                    relay_duration_ms=relay_ms,
                    upstream_duration_ms=upstream_ms,
                    trace_id=trace_id,
                    attempt_id=attempt_id,
                )
        return ProviderResult(
            operation=ProviderOperation.DOWNLOAD,
            destination=dest,
            ok=True,
            dispatch_ts=t0,
            complete_ts=t1,
            latency_ms=latency_ms,
            value=blob,
            bytes_transferred=len(blob),
            status_code=resp.status_code,
            rate_limit=rl,
            replayed=replayed,
            relay_duration_ms=relay_ms,
            upstream_duration_ms=upstream_ms,
            trace_id=trace_id,
            attempt_id=attempt_id,
        )

    async def delete(
        self,
        remote_ref: RemoteObjectRef,
        *,
        trace_id: str | None = None,
        attempt_id: str | None = None,
    ) -> ProviderResult[bool]:
        t0 = time.time()
        start_mono = time.perf_counter()
        dest = DestinationRef(remote_ref.provider, remote_ref.destination_alias)
        client = self._require_client()
        extra_hdrs: dict[str, str] = {"Content-Type": "application/json"}
        if trace_id:
            extra_hdrs[HEADER_TRACE_ID] = str(trace_id).strip()[:120]
        if attempt_id:
            extra_hdrs[HEADER_ATTEMPT_ID] = str(attempt_id).strip()[:120]
        try:
            resp = await client.post(
                f"{self.relay_url}/{RELAY_API_VERSION}/chunks/delete",
                json={"remote_ref": remote_ref.to_dict()},
                headers=self._headers(extra_hdrs),
            )
        except Exception as exc:
            return self._fail_from_exc(
                ProviderOperation.DELETE, dest, t0, start_mono, exc,
                trace_id=trace_id, attempt_id=attempt_id,
            )

        if resp.status_code not in (200, 204):
            return self._fail_from_response(
                ProviderOperation.DELETE, dest, t0, start_mono, resp,
                trace_id=trace_id, attempt_id=attempt_id,
            )

        t1 = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0
        rl = _parse_rate_limit(None, resp.headers)
        relay_ms, upstream_ms, replayed = _parse_timing(None, resp.headers)
        return ProviderResult(
            operation=ProviderOperation.DELETE,
            destination=dest,
            ok=True,
            dispatch_ts=t0,
            complete_ts=t1,
            latency_ms=latency_ms,
            value=True,
            status_code=resp.status_code,
            rate_limit=rl,
            replayed=replayed,
            relay_duration_ms=relay_ms,
            upstream_duration_ms=upstream_ms,
            trace_id=trace_id,
            attempt_id=attempt_id,
        )
