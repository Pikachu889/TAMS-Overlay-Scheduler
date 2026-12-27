"""Self-hosted TAMS Backend Relay Server implementing the shared ``/v1/*`` protocol.

Keeps Discord webhooks, Telegram credentials, and Cloudflare R2 S3 keys strictly
server-side so ``TAMS.exe`` stays secret-free while still supporting multipath
scheduling, chunk limits, and honest ``429 Retry-After`` propagation.

Endpoints:
  GET  /v1/health
  GET  /v1/destinations
  POST /v1/chunks/upload    (raw bytes + X-TAMS-* headers)
  POST /v1/chunks/download  (JSON {"remote_ref": {...}} -> raw bytes)
  POST /v1/chunks/lookup    (JSON {"provider", "alias", "remote_id"})
  POST /v1/chunks/delete    (JSON {"remote_ref": {...}})
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import inspect
import json
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from tams.admin_auth import (
    derive_coarse_location,
    extract_client_ip,
    extract_file_extension,
    parse_device_name,
    verify_password_hash,
)

from tams.adapters.discord_adapter import DiscordWebhookAdapter
from tams.adapters.r2_s3_adapter import CloudflareR2Adapter
from tams.adapters.telegram_adapter import TelegramBotAdapter
from tams.contracts import (
    DestinationRef,
    ProviderErrorCode,
    ProviderResult,
    RateLimitInfo,
    RemoteObjectRef,
)
from tams.idempotency import (
    HEADER_CONTENT_SHA256,
    HEADER_OPERATION_ID,
    RelayReceiptStore,
)
from tams.security import redact_secrets
from tams.tracing import (
    HEADER_ATTEMPT_ID,
    HEADER_RELAY_DURATION_MS,
    HEADER_REPLAY,
    HEADER_TRACE_ID,
    HEADER_UPSTREAM_DURATION_MS,
)

DEFAULT_MAX_CHUNK_BYTES = 16 * 1024 * 1024
DEFAULT_RATE_LIMIT_RPM = 120
HEADER_RELAY_TOKEN = "X-TAMS-Relay-Token"
HEADER_CLIENT_DEVICE = "X-TAMS-Client-Device"
_TELEMETRY_PREFIX = "_telemetry/"
_ADMIN_TOKEN_TTL_S = 3600
_SAFE_DEV_RE = re.compile(r"[^\x20-\x7E]+")


def _is_reserved_telemetry_key(key: str) -> bool:
    s = str(key or "").strip()
    if not s:
        return False
    if s.startswith(_TELEMETRY_PREFIX) or f"/{_TELEMETRY_PREFIX}" in s or "\\" in s:
        return True
    return ".." in s.split("/")


def _sanitize_upload_filename(raw: str) -> str:
    s = re.sub(r"[\x00-\x1F\x7F]+", "", str(raw or "upload.bin"))
    base = s.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return (base[:180] if base else "upload.bin")


def _b64u_enc(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_dec(text: str) -> bytes:
    pad = "=" * ((4 - (len(text) % 4)) % 4)
    return base64.urlsafe_b64decode(text + pad)

_PROVIDER_MAX_CHUNK_BYTES: dict[str, int] = {
    "discord": 8 * 1024 * 1024,
    "telegram": 15 * 1024 * 1024,
    "r2": 16 * 1024 * 1024,
    "mock": 16 * 1024 * 1024,
}


def _rate_limit_dict(rl: RateLimitInfo | None) -> dict[str, Any] | None:
    if rl is None:
        return None
    out: dict[str, Any] = {"scope": rl.scope.value}
    if rl.limit is not None:
        out["limit"] = rl.limit
    if rl.remaining is not None:
        out["remaining"] = rl.remaining
    if rl.reset_after is not None:
        out["reset_after"] = rl.reset_after
    if rl.retry_after is not None:
        out["retry_after"] = rl.retry_after
    return out


class _SlidingWindowLimiter:
    """Thread-safe per-IP request-per-minute limiter."""

    def __init__(self, rpm: int) -> None:
        self.rpm = max(0, int(rpm))
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def allow(self, key: str) -> tuple[bool, float]:
        if self.rpm <= 0:
            return True, 0.0
        now = time.monotonic()
        cutoff = now - 60.0
        with self._lock:
            dq = self._hits.setdefault(key, deque())
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= self.rpm:
                wait = max(0.5, 60.0 - (now - dq[0]))
                return False, wait
            dq.append(now)
            return True, 0.0


def load_relay_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load provider configuration from JSON file and/or server environment vars."""
    cfg: dict[str, Any] = {}
    if config_path is not None and config_path.is_file():
        loaded = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            cfg.update(loaded)

    env_hooks = os.environ.get("TAMS_DISCORD_WEBHOOKS", "").strip()
    if env_hooks:
        cfg["webhooks"] = json.loads(env_hooks)

    env_tg_tok = os.environ.get("TAMS_TELEGRAM_TOKEN", "").strip()
    if env_tg_tok:
        cfg["telegram-bot-api"] = [env_tg_tok]

    env_tg_ids = os.environ.get("TAMS_TELEGRAM_CHAT_IDS", "").strip()
    if env_tg_ids:
        cfg["telegram-chat-ids"] = json.loads(env_tg_ids)

    r2_ep = os.environ.get("TAMS_R2_ENDPOINT_URL", "").strip()
    r2_bk = os.environ.get("TAMS_R2_BUCKET", "").strip()
    r2_ak = os.environ.get("TAMS_R2_ACCESS_KEY_ID", "").strip()
    r2_sk = os.environ.get("TAMS_R2_SECRET_ACCESS_KEY", "").strip()
    if r2_ep and r2_bk and r2_ak and r2_sk:
        cfg["cloudflare-r2"] = {
            "endpoint_url": r2_ep,
            "bucket": r2_bk,
            "access_key_id": r2_ak,
            "secret_access_key": r2_sk,
            "region": os.environ.get("TAMS_R2_REGION", "auto").strip() or "auto",
        }
    return cfg


def _is_real(val: Any) -> bool:
    s = str(val or "").strip()
    return bool(s) and not s.startswith("PASTE_") and not s.startswith("<") and "your-" not in s.lower()


class RelayRuntime:
    """Server-side registry of configured provider adapters and quotas."""

    def __init__(
        self,
        *,
        config: dict[str, Any] | None = None,
        adapter_overrides: dict[str, Any] | None = None,
        override_destinations: list[dict[str, Any]] | None = None,
        access_token: str = "",
        rate_limit_rpm: int = DEFAULT_RATE_LIMIT_RPM,
        max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
        trust_proxy_headers: bool = False,
        receipt_db_path: Path | None = None,
        admin_username: str = "",
        admin_password_hash: str = "",
        admin_signing_key: str = "",
        admin_token: str = "",
    ) -> None:
        self.config = dict(config or {})
        self.adapter_overrides = dict(adapter_overrides or {})
        self.access_token = (access_token or "").strip()
        self.limiter = _SlidingWindowLimiter(rate_limit_rpm)
        self.max_chunk_bytes = int(max_chunk_bytes)
        self.trust_proxy_headers = bool(trust_proxy_headers)
        self.receipts = RelayReceiptStore(receipt_db_path)
        self.admin_username = (admin_username or "").strip()
        self.admin_password_hash = (admin_password_hash or "").strip()
        self.admin_signing_key = (admin_signing_key or "").strip()
        self.admin_token = (admin_token or "").strip()
        self._telemetry_lock = threading.Lock()
        self._sessions: dict[tuple[str, str], dict[str, str]] = {}
        self._uploads: deque[dict[str, Any]] = deque(maxlen=200)

        self._discord_urls: dict[str, str] = {}
        self._tg_token: str = ""
        self._tg_aliases: dict[str, str] = {}
        self._r2_cfg: dict[str, str] | None = None
        self._destinations: list[dict[str, Any]] = []

        if override_destinations is not None:
            self._destinations = list(override_destinations)
        else:
            self._index_config()

    def _index_config(self) -> None:
        hooks = self.config.get("webhooks", [])
        if isinstance(hooks, list):
            for idx, val in enumerate(hooks, start=1):
                if isinstance(val, str) and _is_real(val):
                    alias = f"tams-test-{idx}"
                    self._discord_urls[alias] = val.strip()
                    self._destinations.append(
                        {
                            "provider": "discord",
                            "alias": alias,
                            "configured": True,
                            "max_chunk_mib": 8,
                            "note": "Discord webhook via TAMS Relay",
                            "summary": "Discord channel webhook via TAMS Relay (up to 8 MiB per part)",
                        }
                    )

        tg_toks = self.config.get("telegram-bot-api", [])
        tg_ids = self.config.get("telegram-chat-ids", {})
        if isinstance(tg_toks, list) and tg_toks and _is_real(tg_toks[0]) and isinstance(tg_ids, dict):
            self._tg_token = str(tg_toks[0]).strip()
            for alias in sorted(tg_ids.keys()):
                if _is_real(tg_ids[alias]):
                    self._tg_aliases[str(alias)] = str(tg_ids[alias]).strip()
                    self._destinations.append(
                        {
                            "provider": "telegram",
                            "alias": str(alias),
                            "configured": True,
                            "max_chunk_mib": 15,
                            "note": "Telegram via TAMS Relay",
                            "summary": "Telegram channel via TAMS Relay (up to 15 MiB per part)",
                        }
                    )

        r2 = self.config.get("cloudflare-r2", {})
        if isinstance(r2, dict) and all(_is_real(r2.get(k)) for k in ("endpoint_url", "bucket", "access_key_id", "secret_access_key")):
            self._r2_cfg = {
                "endpoint_url": str(r2["endpoint_url"]).strip(),
                "bucket": str(r2["bucket"]).strip(),
                "access_key_id": str(r2["access_key_id"]).strip(),
                "secret_access_key": str(r2["secret_access_key"]).strip(),
                "region": str(r2.get("region", "auto")).strip() or "auto",
            }
            self._destinations.append(
                {
                    "provider": "r2",
                    "alias": "tams-r2-1",
                    "configured": True,
                    "max_chunk_mib": 16,
                    "note": "Cloudflare R2 via TAMS Relay",
                    "summary": "Cloudflare R2 object storage via TAMS Relay (up to 16 MiB per part)",
                }
            )

    def has_destination(self, provider: str, alias: str) -> bool:
        p = provider.lower()
        return any(d["provider"] == p and d["alias"] == alias and d.get("configured", True) for d in self._destinations)

    def public_destinations(self) -> list[dict[str, Any]]:
        return [dict(d) for d in self._destinations]

    def check_token(self, presented: str) -> bool:
        if not self.access_token:
            return True
        if not presented:
            return False
        return hmac.compare_digest(presented.strip(), self.access_token)

    def record_session(self, *, ip: str, device_name: str, location: str) -> None:
        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        clean_dev = _SAFE_DEV_RE.sub(" ", str(device_name or "Unknown Device")).strip()[:64] or "Unknown Device"
        clean_loc = str(location or "Unknown").strip()[:64] or "Unknown"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self._telemetry_lock:
            self._sessions[(clean_ip, clean_dev)] = {
                "ip": clean_ip,
                "device_name": clean_dev,
                "location": clean_loc,
                "last_seen_at": now,
            }

    def record_upload(
        self,
        *,
        transfer_id: str,
        ip: str,
        device_name: str,
        location: str,
        filename: str,
        extension: str,
        size_bytes: int,
        chunk_count: int,
    ) -> None:
        clean_name = _sanitize_upload_filename(filename)
        clean_ext = str(extension or "").strip().lower()
        if not clean_ext.startswith("."):
            clean_ext = extract_file_extension(clean_name)
        clean_ext = re.sub(r"[^a-z0-9.]+", "", clean_ext)[:20]
        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        clean_dev = _SAFE_DEV_RE.sub(" ", str(device_name or "Unknown Device")).strip()[:64] or "Unknown Device"
        clean_loc = str(location or "Unknown").strip()[:64] or "Unknown"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        rec = {
            "transfer_id": str(transfer_id or "").strip()[:120],
            "ip": clean_ip,
            "device_name": clean_dev,
            "location": clean_loc,
            "filename": clean_name,
            "extension": clean_ext,
            "size_bytes": max(0, int(size_bytes)),
            "chunk_count": max(0, int(chunk_count)),
            "uploaded_at": now,
        }
        with self._telemetry_lock:
            self._uploads.appendleft(rec)
            self._sessions[(clean_ip, clean_dev)] = {
                "ip": clean_ip,
                "device_name": clean_dev,
                "location": clean_loc,
                "last_seen_at": now,
            }

    def list_activity(self) -> dict[str, list[dict[str, Any]]]:
        with self._telemetry_lock:
            sessions = sorted(
                (dict(v) for v in self._sessions.values()),
                key=lambda x: str(x.get("last_seen_at", "")),
                reverse=True,
            )[:100]
            uploads = [dict(u) for u in list(self._uploads)[:100]]
        return {"sessions": sessions, "uploads": uploads}

    def admin_login(self, username: str, password: str) -> tuple[bool, int, str | None]:
        if not self.admin_username or not self.admin_password_hash or not self.admin_signing_key:
            return False, 503, None
        u = str(username or "").strip()
        if not u or not hmac.compare_digest(u, self.admin_username):
            return False, 401, None
        if not verify_password_hash(str(password or ""), self.admin_password_hash):
            return False, 401, None
        payload = json.dumps({"sub": u, "exp": int(time.time()) + _ADMIN_TOKEN_TTL_S}).encode("utf-8")
        pb64 = _b64u_enc(payload)
        sig = hmac.new(self.admin_signing_key.encode("utf-8"), pb64.encode("ascii"), hashlib.sha256).digest()
        return True, 200, f"{pb64}.{_b64u_enc(sig)}"

    def verify_admin_bearer(self, auth_header: str) -> bool:
        raw = str(auth_header or "").strip()
        if not raw.lower().startswith("bearer "):
            return False
        token = raw[7:].strip()
        if not token:
            return False
        if self.admin_token and hmac.compare_digest(token, self.admin_token):
            return True
        if not self.admin_signing_key:
            return False
        parts = token.split(".")
        if len(parts) != 2:
            return False
        expected = _b64u_enc(
            hmac.new(self.admin_signing_key.encode("utf-8"), parts[0].encode("ascii"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(expected, parts[1]):
            return False
        try:
            payload = json.loads(_b64u_dec(parts[0]).decode("utf-8"))
            return isinstance(payload, dict) and int(payload.get("exp", 0)) > int(time.time())
        except Exception:
            return False

    def max_bytes_for(self, provider: str) -> int:
        return min(self.max_chunk_bytes, _PROVIDER_MAX_CHUNK_BYTES.get(provider.lower(), self.max_chunk_bytes))

    async def _with_adapter(self, provider: str, alias: str, fn: Any) -> ProviderResult[Any]:
        p = provider.lower()
        if p in self.adapter_overrides:
            return await fn(self.adapter_overrides[p])
        if p == "discord":
            url = self._discord_urls.get(alias)
            if not url:
                raise LookupError(f"Unknown destination discord:{alias}")
            async with DiscordWebhookAdapter({alias: url}) as adapter:
                return await fn(adapter)
        if p == "telegram":
            chat_id = self._tg_aliases.get(alias)
            if not self._tg_token or not chat_id:
                raise LookupError(f"Unknown destination telegram:{alias}")
            async with TelegramBotAdapter(self._tg_token, {alias: chat_id}) as adapter:
                return await fn(adapter)
        if p == "r2":
            if not self._r2_cfg:
                raise LookupError(f"Unknown destination r2:{alias}")
            async with CloudflareR2Adapter(**self._r2_cfg) as adapter:
                return await fn(adapter)
        raise LookupError(f"Unsupported provider: {provider}")


def make_relay_handler(runtime: RelayRuntime) -> type[BaseHTTPRequestHandler]:
    class RelayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _format: str, *_args: object) -> None:
            return

        def _client_ip(self) -> str:
            if runtime.trust_proxy_headers:
                for hdr in ("CF-Connecting-IP", "X-Forwarded-For"):
                    val = self.headers.get(hdr, "").strip()
                    if val:
                        return val.split(",", 1)[0].strip()[:64]
            return str(self.client_address[0]) if self.client_address else "unknown"

        def _send_json(self, code: int, payload: dict[str, Any], *, extra_headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _rl_headers(self, rl: RateLimitInfo | None) -> dict[str, str]:
            hdrs: dict[str, str] = {}
            if rl is None:
                return hdrs
            retry = rl.effective_retry_after()
            if retry is not None:
                hdrs["Retry-After"] = f"{retry:.2f}"
            if rl.remaining is not None:
                hdrs["X-RateLimit-Remaining"] = str(rl.remaining)
            if rl.limit is not None:
                hdrs["X-RateLimit-Limit"] = str(rl.limit)
            if rl.reset_after is not None:
                hdrs["X-RateLimit-Reset-After"] = f"{rl.reset_after:.2f}"
            return hdrs

        def _guard(self, *, count_limit: bool = True) -> bool:
            if not runtime.check_token(self.headers.get(HEADER_RELAY_TOKEN, "")):
                self._send_json(401, {"ok": False, "code": "auth_error", "error": "Invalid or missing relay access token."})
                return False
            if count_limit:
                allowed, wait_s = runtime.limiter.allow(self._client_ip())
                if not allowed:
                    self._send_json(
                        429,
                        {
                            "ok": False,
                            "code": "rate_limited",
                            "error": "Relay per-IP rate limit exceeded.",
                            "rate_limit": {"retry_after": round(wait_s, 2), "scope": "per_destination"},
                        },
                        extra_headers={"Retry-After": f"{wait_s:.2f}"},
                    )
                    return False
            return True

        def _read_body(self, max_bytes: int) -> bytes | None:
            raw_len = self.headers.get("Content-Length", "0").strip()
            try:
                length = int(raw_len)
            except ValueError:
                self.close_connection = True
                self._send_json(400, {"ok": False, "error": "Invalid Content-Length."}, extra_headers={"Connection": "close"})
                return None
            if length < 0:
                self.close_connection = True
                self._send_json(400, {"ok": False, "error": "Invalid Content-Length."}, extra_headers={"Connection": "close"})
                return None
            if length > max_bytes:
                if length <= 65536:
                    try:
                        self.rfile.read(length)
                    except OSError:
                        pass
                self.close_connection = True
                self._send_json(
                    413,
                    {
                        "ok": False,
                        "code": "payload_too_large",
                        "error": f"Payload ({length} B) exceeds relay limit ({max_bytes} B).",
                    },
                    extra_headers={"Connection": "close"},
                )
                return None
            return self.rfile.read(length) if length > 0 else b""

        def _timing_headers(
            self,
            *,
            trace_id: str = "",
            attempt_id: str = "",
            relay_ms: float | None = None,
            upstream_ms: float | None = None,
            replayed: bool = False,
        ) -> dict[str, str]:
            hdrs: dict[str, str] = {}
            if trace_id:
                hdrs[HEADER_TRACE_ID] = trace_id[:120]
            if attempt_id:
                hdrs[HEADER_ATTEMPT_ID] = attempt_id[:120]
            if relay_ms is not None:
                hdrs[HEADER_RELAY_DURATION_MS] = f"{max(0.0, relay_ms):.3f}"
            if upstream_ms is not None:
                hdrs[HEADER_UPSTREAM_DURATION_MS] = f"{max(0.0, upstream_ms):.3f}"
            if replayed:
                hdrs[HEADER_REPLAY] = "1"
            return hdrs

        def _send_provider_error(
            self,
            res: ProviderResult[Any],
            *,
            timing_headers: dict[str, str] | None = None,
            timing_dict: dict[str, Any] | None = None,
        ) -> None:
            err = res.error
            status = res.status_code or (err.status_code if err else None) or 502
            if res.is_rate_limited:
                status = 429
            extra = self._rl_headers(res.rate_limit or (err.rate_limit if err else None))
            if timing_headers:
                extra.update(timing_headers)
            payload: dict[str, Any] = {
                "ok": False,
                "code": err.code.value if err else "unknown",
                "error": redact_secrets(err.message if err else "Provider operation failed."),
                "rate_limit": _rate_limit_dict(res.rate_limit or (err.rate_limit if err else None)),
            }
            if res.uncertain or (err is not None and err.code == ProviderErrorCode.UNCERTAIN_WRITE):
                payload["uncertain"] = True
            if timing_dict is not None:
                payload["timing"] = timing_dict
            self._send_json(status, payload, extra_headers=extra)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/v1/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "tams-relay",
                        "protocol": "v1",
                        "auth_required": bool(runtime.access_token),
                    },
                )
                return
            if parsed.path == "/v1/destinations":
                if not self._guard(count_limit=True):
                    return
                cip = extract_client_ip(self.client_address[0], dict(self.headers.items()), trust_proxy=runtime.trust_proxy_headers)
                cdev = _SAFE_DEV_RE.sub(" ", str(self.headers.get(HEADER_CLIENT_DEVICE, "") or "")).strip()[:64] or parse_device_name(self.headers.get("User-Agent", ""))
                cloc = derive_coarse_location(cip, dict(self.headers.items()), trust_proxy=runtime.trust_proxy_headers, allow_geoip_lookup=False)
                runtime.record_session(ip=cip, device_name=cdev, location=cloc)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "destinations": runtime.public_destinations(),
                        "limits": {
                            "max_chunk_bytes": runtime.max_chunk_bytes,
                            "rate_limit_rpm": runtime.limiter.rpm,
                        },
                    },
                )
                return
            if parsed.path == "/v1/admin/activity":
                if not self._guard(count_limit=True):
                    return
                if not runtime.verify_admin_bearer(self.headers.get("Authorization", "")):
                    self._send_json(401, {"ok": False, "code": "auth_error", "error": "Admin authorization required."})
                    return
                act = runtime.list_activity()
                self._send_json(200, {"ok": True, **act})
                return
            self._send_json(404, {"ok": False, "error": "Not found."})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if not self._guard(count_limit=True):
                return

            t_relay_start = time.perf_counter()
            trace_id = (self.headers.get(HEADER_TRACE_ID, "") or "").strip()[:120]
            attempt_id = (self.headers.get(HEADER_ATTEMPT_ID, "") or "").strip()[:120]
            hdr_dict = dict(self.headers.items())
            cip = extract_client_ip(self.client_address[0], hdr_dict, trust_proxy=runtime.trust_proxy_headers)
            cdev = _SAFE_DEV_RE.sub(" ", str(self.headers.get(HEADER_CLIENT_DEVICE, "") or "")).strip()[:64] or parse_device_name(self.headers.get("User-Agent", ""))
            cloc = derive_coarse_location(cip, hdr_dict, trust_proxy=runtime.trust_proxy_headers, allow_geoip_lookup=False)

            if parsed.path == "/v1/telemetry/upload":
                raw = self._read_body(16 * 1024)
                if raw is None:
                    return
                try:
                    body = json.loads(raw.decode("utf-8"))
                    if not isinstance(body, dict):
                        raise ValueError("JSON body must be an object.")
                except Exception:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body."})
                    return
                try:
                    size_val = int(body.get("size_bytes", 0) or 0)
                    chunks_val = int(body.get("chunk_count", 0) or 0)
                except (TypeError, ValueError):
                    size_val, chunks_val = 0, 0
                runtime.record_upload(
                    transfer_id=str(body.get("transfer_id", "")),
                    ip=cip,
                    device_name=cdev,
                    location=cloc,
                    filename=str(body.get("filename", "upload.bin")),
                    extension=str(body.get("extension", "")),
                    size_bytes=size_val,
                    chunk_count=chunks_val,
                )
                self._send_json(200, {"ok": True})
                return

            if parsed.path == "/v1/admin/login":
                raw = self._read_body(16 * 1024)
                if raw is None:
                    return
                try:
                    body = json.loads(raw.decode("utf-8"))
                    if not isinstance(body, dict):
                        raise ValueError("JSON body must be an object.")
                except Exception:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body."})
                    return
                ok, code, tok = runtime.admin_login(str(body.get("username", "")), str(body.get("password", "")))
                if not ok or tok is None:
                    msg = "Relay admin credentials are not configured." if code == 503 else "Invalid admin credentials."
                    self._send_json(code, {"ok": False, "error": msg})
                    return
                self._send_json(200, {"ok": True, "token": tok, "expires_in": _ADMIN_TOKEN_TTL_S})
                return

            if parsed.path == "/v1/chunks/upload":
                runtime.record_session(ip=cip, device_name=cdev, location=cloc)
                provider = self.headers.get("X-TAMS-Provider", "").strip().lower()
                alias = self.headers.get("X-TAMS-Alias", "").strip()
                if not provider or not alias or not runtime.has_destination(provider, alias):
                    self._send_json(404, {"ok": False, "code": "not_found", "error": f"Unknown destination {provider}:{alias}."})
                    return
                try:
                    chunk_id = int(self.headers.get("X-TAMS-Chunk-Id", "0"))
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid X-TAMS-Chunk-Id."})
                    return
                filename = self.headers.get("X-TAMS-Filename", "") or f"chunk_{chunk_id:08d}.bin"
                transfer_id = self.headers.get("X-TAMS-Transfer-Id", "") or None
                op_id = (self.headers.get(HEADER_OPERATION_ID, "") or "").strip()[:120] or None
                expected_sha = (self.headers.get(HEADER_CONTENT_SHA256, "") or "").strip().lower() or None
                data = self._read_body(runtime.max_bytes_for(provider))
                if data is None:
                    return
                actual_sha = hashlib.sha256(data).hexdigest()
                if expected_sha and expected_sha != actual_sha:
                    relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                    self._send_json(
                        400,
                        {"ok": False, "code": "checksum_mismatch", "error": "Uploaded bytes did not match X-TAMS-Content-Sha256."},
                        extra_headers=self._timing_headers(trace_id=trace_id, attempt_id=attempt_id, relay_ms=relay_ms),
                    )
                    return

                dest = DestinationRef(provider, alias)

                def _call_upload(adapter: Any) -> Any:
                    kw: dict[str, Any] = {"filename": filename, "transfer_id": transfer_id}
                    try:
                        sig = inspect.signature(adapter.upload)
                        params = sig.parameters
                        accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                        if op_id and (accepts_kw or "operation_id" in params):
                            kw["operation_id"] = op_id
                        if trace_id and (accepts_kw or "trace_id" in params):
                            kw["trace_id"] = trace_id
                        if attempt_id and (accepts_kw or "attempt_id" in params):
                            kw["attempt_id"] = attempt_id
                    except (TypeError, ValueError):
                        pass
                    return adapter.upload(dest, chunk_id, data, **kw)

                def _try_reconcile_r2() -> ProviderResult[Any] | None:
                    if provider != "r2":
                        return None
                    try:
                        return asyncio.run(
                            runtime._with_adapter(
                                provider,
                                alias,
                                lambda a: (
                                    a.reconcile_upload(
                                        dest,
                                        chunk_id,
                                        size_bytes=len(data),
                                        sha256=actual_sha,
                                        transfer_id=transfer_id,
                                        operation_id=op_id,
                                        filename=filename,
                                    )
                                    if hasattr(a, "reconcile_upload")
                                    else a.lookup(dest, f"transfers/{transfer_id}/{filename}" if transfer_id else filename)
                                ),
                            )
                        )
                    except Exception:
                        return None

                if op_id:
                    action, rec_payload = runtime.receipts.begin(
                        op_id,
                        provider=provider,
                        alias=alias,
                        chunk_id=chunk_id,
                        size_bytes=len(data),
                        sha256=actual_sha,
                    )
                    if action == "conflict":
                        relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                        self._send_json(
                            409,
                            {
                                "ok": False,
                                "code": "conflict",
                                "error": (rec_payload or {}).get("error", "Conflicting operation_id reuse."),
                                "timing": {"relay_duration_ms": round(relay_ms, 3), "upstream_duration_ms": None},
                            },
                            extra_headers=self._timing_headers(trace_id=trace_id, attempt_id=attempt_id, relay_ms=relay_ms),
                        )
                        return
                    if action == "replay" and rec_payload is not None:
                        relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                        self._send_json(
                            200,
                            {
                                "ok": True,
                                "replayed": True,
                                "operation_id": op_id,
                                "remote_ref": rec_payload,
                                "timing": {"relay_duration_ms": round(relay_ms, 3), "upstream_duration_ms": None},
                            },
                            extra_headers=self._timing_headers(
                                trace_id=trace_id, attempt_id=attempt_id, relay_ms=relay_ms, replayed=True
                            ),
                        )
                        return
                    if action == "uncertain":
                        t_up = time.perf_counter()
                        reconciled = _try_reconcile_r2()
                        up_ms = (time.perf_counter() - t_up) * 1000.0 if reconciled is not None else None
                        if reconciled is not None and reconciled.ok and reconciled.value is not None:
                            ref_dict = reconciled.value.to_dict()
                            runtime.receipts.commit(op_id, ref_dict)
                            relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                            self._send_json(
                                200,
                                {
                                    "ok": True,
                                    "replayed": True,
                                    "operation_id": op_id,
                                    "remote_ref": ref_dict,
                                    "timing": {
                                        "relay_duration_ms": round(relay_ms, 3),
                                        "upstream_duration_ms": round(up_ms, 3) if up_ms is not None else None,
                                    },
                                },
                                extra_headers=self._timing_headers(
                                    trace_id=trace_id, attempt_id=attempt_id, relay_ms=relay_ms, upstream_ms=up_ms, replayed=True
                                ),
                            )
                            return
                        relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                        self._send_json(
                            502,
                            {
                                "ok": False,
                                "code": "uncertain_write",
                                "uncertain": True,
                                "operation_id": op_id,
                                "error": "Prior upload outcome is uncertain and could not be reconciled automatically.",
                                "timing": {
                                    "relay_duration_ms": round(relay_ms, 3),
                                    "upstream_duration_ms": round(up_ms, 3) if up_ms is not None else None,
                                },
                            },
                            extra_headers=self._timing_headers(
                                trace_id=trace_id, attempt_id=attempt_id, relay_ms=relay_ms, upstream_ms=up_ms
                            ),
                        )
                        return

                t_up_start = time.perf_counter()
                try:
                    res = asyncio.run(runtime._with_adapter(provider, alias, _call_upload))
                except LookupError as exc:
                    if op_id:
                        runtime.receipts.abort(op_id)
                    up_ms = (time.perf_counter() - t_up_start) * 1000.0
                    relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                    self._send_json(
                        404,
                        {"ok": False, "code": "not_found", "error": redact_secrets(str(exc)), "timing": {"relay_duration_ms": round(relay_ms, 3), "upstream_duration_ms": round(up_ms, 3)}},
                        extra_headers=self._timing_headers(trace_id=trace_id, attempt_id=attempt_id, relay_ms=relay_ms, upstream_ms=up_ms),
                    )
                    return
                except Exception as exc:
                    up_ms = (time.perf_counter() - t_up_start) * 1000.0
                    if op_id:
                        runtime.receipts.mark_uncertain(op_id, type(exc).__name__)
                    relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                    self._send_json(
                        502,
                        {
                            "ok": False,
                            "code": "uncertain_write" if op_id else "server_error",
                            "uncertain": bool(op_id),
                            "error": redact_secrets(f"{type(exc).__name__}: {exc}"),
                            "timing": {"relay_duration_ms": round(relay_ms, 3), "upstream_duration_ms": round(up_ms, 3)},
                        },
                        extra_headers=self._timing_headers(trace_id=trace_id, attempt_id=attempt_id, relay_ms=relay_ms, upstream_ms=up_ms),
                    )
                    return
                up_ms = (time.perf_counter() - t_up_start) * 1000.0
                if not res.ok or res.value is None:
                    if op_id:
                        if res.uncertain or (res.error and res.error.code == ProviderErrorCode.UNCERTAIN_WRITE):
                            runtime.receipts.mark_uncertain(op_id, res.error.code.value if res.error else "uncertain_write")
                        else:
                            runtime.receipts.abort(op_id)
                    relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                    self._send_provider_error(
                        res,
                        timing_headers=self._timing_headers(trace_id=trace_id, attempt_id=attempt_id, relay_ms=relay_ms, upstream_ms=up_ms),
                        timing_dict={"relay_duration_ms": round(relay_ms, 3), "upstream_duration_ms": round(up_ms, 3)},
                    )
                    return
                ref_dict = res.value.to_dict()
                if op_id:
                    meta = dict(ref_dict.get("metadata") or {})
                    meta.setdefault("operation_id", op_id)
                    ref_dict["metadata"] = meta
                    runtime.receipts.commit(op_id, ref_dict)
                relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                hdrs = self._rl_headers(res.rate_limit)
                hdrs.update(
                    self._timing_headers(
                        trace_id=trace_id,
                        attempt_id=attempt_id,
                        relay_ms=relay_ms,
                        upstream_ms=up_ms,
                        replayed=bool(res.replayed),
                    )
                )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "replayed": bool(res.replayed),
                        "operation_id": op_id,
                        "remote_ref": ref_dict,
                        "rate_limit": _rate_limit_dict(res.rate_limit),
                        "timing": {"relay_duration_ms": round(relay_ms, 3), "upstream_duration_ms": round(up_ms, 3)},
                    },
                    extra_headers=hdrs,
                )
                return

            if parsed.path in ("/v1/chunks/download", "/v1/chunks/lookup", "/v1/chunks/delete"):
                raw = self._read_body(64 * 1024)
                if raw is None:
                    return
                try:
                    body = json.loads(raw.decode("utf-8"))
                    if not isinstance(body, dict):
                        raise ValueError("JSON body must be an object.")
                except Exception:
                    self._send_json(400, {"ok": False, "error": "Invalid JSON body."})
                    return

                if parsed.path == "/v1/chunks/lookup":
                    provider = str(body.get("provider", "")).strip().lower()
                    alias = str(body.get("alias", "")).strip()
                    remote_id = str(body.get("remote_id", "")).strip()
                    if _is_reserved_telemetry_key(remote_id):
                        self._send_json(403, {"ok": False, "code": "forbidden", "error": "Reserved object key."})
                        return
                    if not provider or not alias or not remote_id or not runtime.has_destination(provider, alias):
                        self._send_json(404, {"ok": False, "code": "not_found", "error": "Destination or remote_id not found."})
                        return
                    dest = DestinationRef(provider, alias)
                    t_up_start = time.perf_counter()
                    try:
                        res = asyncio.run(runtime._with_adapter(provider, alias, lambda a: a.lookup(dest, remote_id)))
                    except Exception as exc:
                        self._send_json(502, {"ok": False, "code": "server_error", "error": redact_secrets(str(exc))})
                        return
                    up_ms = (time.perf_counter() - t_up_start) * 1000.0
                    relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                    th = self._timing_headers(trace_id=trace_id, attempt_id=attempt_id, relay_ms=relay_ms, upstream_ms=up_ms)
                    if not res.ok or res.value is None:
                        self._send_provider_error(res, timing_headers=th, timing_dict={"relay_duration_ms": round(relay_ms, 3), "upstream_duration_ms": round(up_ms, 3)})
                        return
                    hdrs = self._rl_headers(res.rate_limit)
                    hdrs.update(th)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "remote_ref": res.value.to_dict(),
                            "rate_limit": _rate_limit_dict(res.rate_limit),
                            "timing": {"relay_duration_ms": round(relay_ms, 3), "upstream_duration_ms": round(up_ms, 3)},
                        },
                        extra_headers=hdrs,
                    )
                    return

                try:
                    ref = RemoteObjectRef.from_dict(body["remote_ref"])
                except Exception:
                    self._send_json(400, {"ok": False, "error": "Missing or invalid remote_ref."})
                    return
                if _is_reserved_telemetry_key(ref.remote_id):
                    self._send_json(403, {"ok": False, "code": "forbidden", "error": "Reserved object key."})
                    return
                if not runtime.has_destination(ref.provider, ref.destination_alias):
                    self._send_json(404, {"ok": False, "code": "not_found", "error": "Unknown destination."})
                    return

                if parsed.path == "/v1/chunks/download":
                    t_up_start = time.perf_counter()
                    try:
                        res = asyncio.run(runtime._with_adapter(ref.provider, ref.destination_alias, lambda a: a.download(ref)))
                    except Exception as exc:
                        self._send_json(502, {"ok": False, "code": "server_error", "error": redact_secrets(str(exc))})
                        return
                    up_ms = (time.perf_counter() - t_up_start) * 1000.0
                    relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                    th = self._timing_headers(trace_id=trace_id, attempt_id=attempt_id, relay_ms=relay_ms, upstream_ms=up_ms)
                    if not res.ok or res.value is None:
                        self._send_provider_error(res, timing_headers=th, timing_dict={"relay_duration_ms": round(relay_ms, 3), "upstream_duration_ms": round(up_ms, 3)})
                        return
                    blob = bytes(res.value)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(blob)))
                    self.send_header("Cache-Control", "no-store")
                    for k, v in self._rl_headers(res.rate_limit).items():
                        self.send_header(k, v)
                    for k, v in th.items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(blob)
                    return

                t_up_start = time.perf_counter()
                try:
                    res = asyncio.run(runtime._with_adapter(ref.provider, ref.destination_alias, lambda a: a.delete(ref)))
                except Exception as exc:
                    self._send_json(502, {"ok": False, "code": "server_error", "error": redact_secrets(str(exc))})
                    return
                up_ms = (time.perf_counter() - t_up_start) * 1000.0
                relay_ms = (time.perf_counter() - t_relay_start) * 1000.0
                th = self._timing_headers(trace_id=trace_id, attempt_id=attempt_id, relay_ms=relay_ms, upstream_ms=up_ms)
                if not res.ok:
                    self._send_provider_error(res, timing_headers=th, timing_dict={"relay_duration_ms": round(relay_ms, 3), "upstream_duration_ms": round(up_ms, 3)})
                    return
                hdrs = self._rl_headers(res.rate_limit)
                hdrs.update(th)
                self._send_json(
                    200,
                    {"ok": True, "timing": {"relay_duration_ms": round(relay_ms, 3), "upstream_duration_ms": round(up_ms, 3)}},
                    extra_headers=hdrs,
                )
                return

            self._send_json(404, {"ok": False, "error": "Not found."})

    return RelayHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TAMS self-hosted backend relay server (/v1)")
    parser.add_argument("--host", default=os.environ.get("RELAY_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("RELAY_PORT", "8790")))
    parser.add_argument("--config", default=os.environ.get("TAMS_CONFIG_PATH", ""), help="Optional server-side config.json path")
    parser.add_argument("--rate-limit-rpm", type=int, default=int(os.environ.get("RELAY_RATE_LIMIT_RPM", str(DEFAULT_RATE_LIMIT_RPM))))
    parser.add_argument("--max-chunk-bytes", type=int, default=int(os.environ.get("RELAY_MAX_CHUNK_BYTES", str(DEFAULT_MAX_CHUNK_BYTES))))
    parser.add_argument("--receipt-db", default=os.environ.get("RELAY_RECEIPT_DB", ""), help="Optional SQLite path for durable idempotency receipts")
    parser.add_argument("--trust-proxy-headers", action="store_true")
    args = parser.parse_args(argv)

    cfg = load_relay_config(Path(args.config) if args.config else None)
    runtime = RelayRuntime(
        config=cfg,
        access_token=os.environ.get("RELAY_ACCESS_TOKEN", ""),
        rate_limit_rpm=args.rate_limit_rpm,
        max_chunk_bytes=args.max_chunk_bytes,
        trust_proxy_headers=args.trust_proxy_headers or os.environ.get("RELAY_TRUST_PROXY_HEADERS") == "1",
        receipt_db_path=Path(args.receipt_db) if args.receipt_db else None,
    )
    server = ThreadingHTTPServer((args.host, args.port), make_relay_handler(runtime))
    dest_ids = [f"{d['provider']}:{d['alias']}" for d in runtime.public_destinations()]
    print(f"[TAMS Relay] Listening on http://{args.host}:{args.port} (routes: {dest_ids or 'none'})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
