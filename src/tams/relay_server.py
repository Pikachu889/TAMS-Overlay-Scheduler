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
import hmac
import json
import os
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from tams.adapters.discord_adapter import DiscordWebhookAdapter
from tams.adapters.r2_s3_adapter import CloudflareR2Adapter
from tams.adapters.telegram_adapter import TelegramBotAdapter
from tams.contracts import (
    DestinationRef,
    ProviderResult,
    RateLimitInfo,
    RemoteObjectRef,
)
from tams.security import redact_secrets

DEFAULT_MAX_CHUNK_BYTES = 16 * 1024 * 1024
DEFAULT_RATE_LIMIT_RPM = 120
HEADER_RELAY_TOKEN = "X-TAMS-Relay-Token"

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
    ) -> None:
        self.config = dict(config or {})
        self.adapter_overrides = dict(adapter_overrides or {})
        self.access_token = (access_token or "").strip()
        self.limiter = _SlidingWindowLimiter(rate_limit_rpm)
        self.max_chunk_bytes = int(max_chunk_bytes)
        self.trust_proxy_headers = bool(trust_proxy_headers)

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

        def _send_provider_error(self, res: ProviderResult[Any]) -> None:
            err = res.error
            status = res.status_code or (err.status_code if err else None) or 502
            if res.is_rate_limited:
                status = 429
            self._send_json(
                status,
                {
                    "ok": False,
                    "code": err.code.value if err else "unknown",
                    "error": redact_secrets(err.message if err else "Provider operation failed."),
                    "rate_limit": _rate_limit_dict(res.rate_limit or (err.rate_limit if err else None)),
                },
                extra_headers=self._rl_headers(res.rate_limit or (err.rate_limit if err else None)),
            )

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
            self._send_json(404, {"ok": False, "error": "Not found."})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if not self._guard(count_limit=True):
                return

            if parsed.path == "/v1/chunks/upload":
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
                data = self._read_body(runtime.max_bytes_for(provider))
                if data is None:
                    return
                dest = DestinationRef(provider, alias)
                try:
                    res = asyncio.run(
                        runtime._with_adapter(
                            provider,
                            alias,
                            lambda a: a.upload(dest, chunk_id, data, filename=filename, transfer_id=transfer_id),
                        )
                    )
                except LookupError as exc:
                    self._send_json(404, {"ok": False, "code": "not_found", "error": redact_secrets(str(exc))})
                    return
                except Exception as exc:
                    self._send_json(502, {"ok": False, "code": "server_error", "error": redact_secrets(f"{type(exc).__name__}: {exc}")})
                    return
                if not res.ok or res.value is None:
                    self._send_provider_error(res)
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "remote_ref": res.value.to_dict(),
                        "rate_limit": _rate_limit_dict(res.rate_limit),
                    },
                    extra_headers=self._rl_headers(res.rate_limit),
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
                    if not provider or not alias or not remote_id or not runtime.has_destination(provider, alias):
                        self._send_json(404, {"ok": False, "code": "not_found", "error": "Destination or remote_id not found."})
                        return
                    dest = DestinationRef(provider, alias)
                    try:
                        res = asyncio.run(runtime._with_adapter(provider, alias, lambda a: a.lookup(dest, remote_id)))
                    except Exception as exc:
                        self._send_json(502, {"ok": False, "code": "server_error", "error": redact_secrets(str(exc))})
                        return
                    if not res.ok or res.value is None:
                        self._send_provider_error(res)
                        return
                    self._send_json(
                        200,
                        {"ok": True, "remote_ref": res.value.to_dict(), "rate_limit": _rate_limit_dict(res.rate_limit)},
                        extra_headers=self._rl_headers(res.rate_limit),
                    )
                    return

                try:
                    ref = RemoteObjectRef.from_dict(body["remote_ref"])
                except Exception:
                    self._send_json(400, {"ok": False, "error": "Missing or invalid remote_ref."})
                    return
                if not runtime.has_destination(ref.provider, ref.destination_alias):
                    self._send_json(404, {"ok": False, "code": "not_found", "error": "Unknown destination."})
                    return

                if parsed.path == "/v1/chunks/download":
                    try:
                        res = asyncio.run(runtime._with_adapter(ref.provider, ref.destination_alias, lambda a: a.download(ref)))
                    except Exception as exc:
                        self._send_json(502, {"ok": False, "code": "server_error", "error": redact_secrets(str(exc))})
                        return
                    if not res.ok or res.value is None:
                        self._send_provider_error(res)
                        return
                    blob = bytes(res.value)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(blob)))
                    self.send_header("Cache-Control", "no-store")
                    for k, v in self._rl_headers(res.rate_limit).items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(blob)
                    return

                try:
                    res = asyncio.run(runtime._with_adapter(ref.provider, ref.destination_alias, lambda a: a.delete(ref)))
                except Exception as exc:
                    self._send_json(502, {"ok": False, "code": "server_error", "error": redact_secrets(str(exc))})
                    return
                if not res.ok:
                    self._send_provider_error(res)
                    return
                self._send_json(200, {"ok": True}, extra_headers=self._rl_headers(res.rate_limit))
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
    parser.add_argument("--trust-proxy-headers", action="store_true")
    args = parser.parse_args(argv)

    cfg = load_relay_config(Path(args.config) if args.config else None)
    runtime = RelayRuntime(
        config=cfg,
        access_token=os.environ.get("RELAY_ACCESS_TOKEN", ""),
        rate_limit_rpm=args.rate_limit_rpm,
        max_chunk_bytes=args.max_chunk_bytes,
        trust_proxy_headers=args.trust_proxy_headers or os.environ.get("RELAY_TRUST_PROXY_HEADERS") == "1",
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
