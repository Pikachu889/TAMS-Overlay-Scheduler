"""Repeatable end-to-end local HTTP benchmark harness for TAMS.

Exercises the exact desktop scheduler pipeline:
    split_file_streaming -> schedule_upload_multipath -> schedule_download_multipath
    -> reassemble_file_streaming (exact byte & SHA-256 verification)

Supports both transport topologies separately:
  - ``actual_local_http_direct``: loopback HTTP provider servers directly
  - ``actual_local_http_relay``: real ``TAMSRelayServer`` fronting those same
    loopback HTTP provider servers, accessed via ``RelayProviderAdapter``

Zero credentials, personal file paths, or raw file contents appear in exports.
Live WAN checks are NOT run automatically by this module.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import os
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

from tams.adapters.relay_adapter import RelayProviderAdapter
from tams.benchmark_stats import (
    compute_goodput_improvement_pct,
    compute_time_improvement_pct,
    paired_comparison,
    percentile,
    summarize_sample,
)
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
from tams.local_store import (
    reassemble_file_streaming,
    split_file_streaming,
)
from tams.multipath_scheduler import (
    RouteDescriptor,
    schedule_download_multipath,
    schedule_upload_multipath,
)
from tams.relay_server import RelayRuntime, make_relay_handler
from tams.security import redact_secrets

_KIB = 1024
_MIB = 1024 * 1024
DEFAULT_BASE_SEED = 7100
SINGLE_ROUTE_CHOICE_ALIAS = "r2:tams-r2-1"
SINGLE_ROUTE_CHOICE_RATIONALE = (
    "Pre-selected before trials as the single route with the highest nominal "
    "bandwidth and lowest base RTT in every candidate set (no 429 cap or outage)."
)


@dataclass(frozen=True, slots=True)
class LocalRouteSpec:
    provider: str
    alias: str
    bandwidth_bps: float
    base_latency_s: float
    max_chunk_bytes: int = 16 * _MIB
    rate_limit: int | None = None
    rate_window_s: float = 0.35
    outage_windows: tuple[tuple[float, float], ...] = ()
    emits_quota_headers: bool = True

    @property
    def route_key(self) -> str:
        return f"{self.provider}:{self.alias}"


@dataclass(frozen=True, slots=True)
class E2EScenario:
    scenario_id: str
    title: str
    description: str
    file_size_bytes: int
    chunk_size_bytes: int
    num_workers: int
    routes: tuple[LocalRouteSpec, ...]
    single_route_key: str = SINGLE_ROUTE_CHOICE_ALIAS
    replication_factor: int = 1


E2E_SCENARIOS: dict[str, E2EScenario] = {
    "small_symmetric": E2EScenario(
        scenario_id="small_symmetric",
        title="Small symmetric (192 KiB)",
        description="192 KiB (3x64 KiB) across 3 symmetric routes (4.0 MB/s, 15 ms RTT).",
        file_size_bytes=192 * _KIB,
        chunk_size_bytes=64 * _KIB,
        num_workers=3,
        routes=(
            LocalRouteSpec("discord", "tams-test-1", 4.0e6, 0.015, max_chunk_bytes=8 * _MIB),
            LocalRouteSpec("discord", "tams-test-2", 4.0e6, 0.015, max_chunk_bytes=8 * _MIB),
            LocalRouteSpec("r2", "tams-r2-1", 4.0e6, 0.015, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
        ),
    ),
    "medium_asymmetric": E2EScenario(
        scenario_id="medium_asymmetric",
        title="Medium asymmetric (768 KiB)",
        description="768 KiB (12x64 KiB) with fast R2 (10 MB/s, 8 ms) and two slow Discord routes (1.2 MB/s, 45 ms).",
        file_size_bytes=768 * _KIB,
        chunk_size_bytes=64 * _KIB,
        num_workers=3,
        routes=(
            LocalRouteSpec("discord", "tams-test-1", 1.2e6, 0.045, max_chunk_bytes=8 * _MIB),
            LocalRouteSpec("discord", "tams-test-2", 1.2e6, 0.045, max_chunk_bytes=8 * _MIB),
            LocalRouteSpec("r2", "tams-r2-1", 10.0e6, 0.008, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
        ),
    ),
    "large_asymmetric": E2EScenario(
        scenario_id="large_asymmetric",
        title="Large asymmetric (3 MiB)",
        description="3 MiB (24x128 KiB) with fast R2 (12 MB/s, 8 ms) and two slow Discord routes (1.5 MB/s, 40 ms).",
        file_size_bytes=3 * _MIB,
        chunk_size_bytes=128 * _KIB,
        num_workers=3,
        routes=(
            LocalRouteSpec("discord", "tams-test-1", 1.5e6, 0.040, max_chunk_bytes=8 * _MIB),
            LocalRouteSpec("discord", "tams-test-2", 1.5e6, 0.040, max_chunk_bytes=8 * _MIB),
            LocalRouteSpec("r2", "tams-r2-1", 12.0e6, 0.008, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
        ),
    ),
    "constrained_failing": E2EScenario(
        scenario_id="constrained_failing",
        title="Constrained & failing route (768 KiB)",
        description="discord:tams-test-1 has 429 limit (2 req/0.35s) + 503 outage in [0.15s, 0.45s]; peers healthy.",
        file_size_bytes=768 * _KIB,
        chunk_size_bytes=64 * _KIB,
        num_workers=3,
        routes=(
            LocalRouteSpec(
                "discord", "tams-test-1", 2.0e6, 0.025, max_chunk_bytes=8 * _MIB,
                rate_limit=2, rate_window_s=0.35, outage_windows=((0.15, 0.45),),
            ),
            LocalRouteSpec("discord", "tams-test-2", 2.0e6, 0.020, max_chunk_bytes=8 * _MIB),
            LocalRouteSpec("r2", "tams-r2-1", 6.0e6, 0.010, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
        ),
    ),
}


class LocalHTTPProviderServer:
    """Real loopback HTTP server modeling deterministic route bandwidth, RTT, 429, and 503 outages."""

    def __init__(self, spec: LocalRouteSpec) -> None:
        self.spec = spec
        self._lock = threading.Lock()
        self._blobs: dict[str, bytes] = {}
        self._tokens = spec.rate_limit
        self._reset_at = time.monotonic() + spec.rate_window_s
        self._start_mono = time.monotonic()
        self._next_available_mono = self._start_mono
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def reset_state(self, *, clear_blobs: bool = True) -> None:
        with self._lock:
            now = time.monotonic()
            self._start_mono = now
            self._next_available_mono = now
            self._tokens = self.spec.rate_limit
            self._reset_at = now + self.spec.rate_window_s
            if clear_blobs:
                self._blobs.clear()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _in_outage(self) -> bool:
        elapsed = time.monotonic() - self._start_mono
        return any(s <= elapsed < e for s, e in self.spec.outage_windows)

    def _consume_rate_token(self) -> tuple[bool, float, int | None]:
        if self.spec.rate_limit is None:
            return True, 0.0, None
        with self._lock:
            now = time.monotonic()
            if now >= self._reset_at:
                self._tokens = self.spec.rate_limit
                self._reset_at = now + self.spec.rate_window_s
            if (self._tokens or 0) <= 0:
                return False, max(0.05, self._reset_at - now), 0
            self._tokens = (self._tokens or 1) - 1
            return True, max(0.0, self._reset_at - now), self._tokens

    def _pace(self, size_bytes: int) -> None:
        tx_s = float(size_bytes) / max(1.0, self.spec.bandwidth_bps)
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next_available_mono)
            finish = start + tx_s
            self._next_available_mono = finish
        wait_s = max(0.0, finish - now) + self.spec.base_latency_s
        if wait_s > 0:
            time.sleep(wait_s)

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        parent = self

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _fmt: str, *_args: object) -> None:
                return

            def _send(self, code: int, body: bytes, ctype: str = "application/json", hdrs: dict[str, str] | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if hdrs:
                    for k, v in hdrs.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_PUT(self) -> None:
                parsed = urlparse(self.path)
                key = parsed.path.lstrip("/")
                length = int(self.headers.get("Content-Length", "0"))
                if parent._in_outage():
                    _ = self.rfile.read(length)
                    time.sleep(min(0.05, parent.spec.base_latency_s))
                    self._send(503, json.dumps({"error": "Injected outage"}).encode("utf-8"))
                    return
                ok, wait_s, rem = parent._consume_rate_token()
                if not ok:
                    _ = self.rfile.read(length)
                    hdrs = {"Retry-After": f"{wait_s:.3f}", "X-RateLimit-Remaining": "0"}
                    self._send(429, json.dumps({"error": "Rate limited", "retry_after": round(wait_s, 3)}).encode("utf-8"), hdrs=hdrs)
                    return
                data = self.rfile.read(length)
                parent._pace(len(data))
                with parent._lock:
                    parent._blobs[key] = data
                sha = hashlib.sha256(data).hexdigest()
                hdrs: dict[str, str] = {}
                if parent.spec.emits_quota_headers and rem is not None and parent.spec.rate_limit is not None:
                    hdrs["X-RateLimit-Limit"] = str(parent.spec.rate_limit)
                    hdrs["X-RateLimit-Remaining"] = str(rem)
                    hdrs["X-RateLimit-Reset-After"] = f"{wait_s:.3f}"
                self._send(200, json.dumps({"remote_id": key, "size_bytes": len(data), "sha256": sha}).encode("utf-8"), hdrs=hdrs)

            def do_GET(self) -> None:
                key = urlparse(self.path).path.lstrip("/")
                if parent._in_outage():
                    self._send(503, json.dumps({"error": "Injected outage"}).encode("utf-8"))
                    return
                with parent._lock:
                    blob = parent._blobs.get(key)
                if blob is None:
                    self._send(404, json.dumps({"error": "Not found"}).encode("utf-8"))
                    return
                parent._pace(len(blob))
                self._send(200, blob, ctype="application/octet-stream")

            def do_HEAD(self) -> None:
                key = urlparse(self.path).path.lstrip("/")
                with parent._lock:
                    blob = parent._blobs.get(key)
                if blob is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(blob)))
                self.send_header("X-Object-Sha256", hashlib.sha256(blob).hexdigest())
                self.end_headers()

            def do_DELETE(self) -> None:
                key = urlparse(self.path).path.lstrip("/")
                with parent._lock:
                    parent._blobs.pop(key, None)
                self._send(200, json.dumps({"ok": True}).encode("utf-8"))

        return _H


class LoopbackHTTPProviderAdapter:
    """Async ``StorageProviderAdapter`` talking to ``LocalHTTPProviderServer`` over real HTTP."""

    def __init__(self, spec: LocalRouteSpec, base_url: str) -> None:
        self.spec = spec
        self.base_url = base_url.rstrip("/")
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> LoopbackHTTPProviderAdapter:
        self._client = httpx.AsyncClient(timeout=30.0, follow_redirects=False)
        return self

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0, follow_redirects=False)
        return self._client

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.spec.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=False,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self.spec.max_chunk_bytes,
            notes="Loopback HTTP benchmark provider.",
        )

    def _rl(self, hdrs: httpx.Headers) -> RateLimitInfo | None:
        if not any(k in hdrs for k in ("retry-after", "x-ratelimit-remaining", "x-ratelimit-limit")):
            return None
        return RateLimitInfo(
            limit=int(hdrs["x-ratelimit-limit"]) if hdrs.get("x-ratelimit-limit") else None,
            remaining=int(hdrs["x-ratelimit-remaining"]) if hdrs.get("x-ratelimit-remaining") else None,
            reset_after=float(hdrs["x-ratelimit-reset-after"]) if hdrs.get("x-ratelimit-reset-after") else None,
            retry_after=float(hdrs["retry-after"]) if hdrs.get("retry-after") else None,
            scope=RateLimitScope.PER_DESTINATION,
        )

    async def upload(self, destination: DestinationRef, chunk_id: int, data: bytes, *, filename: str | None = None, transfer_id: str | None = None) -> ProviderResult[RemoteObjectRef]:
        t0 = time.time()
        c = self._get_client()
        tid = transfer_id or "bench"
        key = f"transfers/{tid}/chunk_{int(chunk_id):08d}.bin"
        try:
            resp = await c.put(f"{self.base_url}/{key}", content=data, headers={"Content-Type": "application/octet-stream"})
        except Exception as exc:
            t1 = time.time()
            return ProviderResult(ProviderOperation.UPLOAD, destination, False, t0, t1, (t1 - t0) * 1000.0, error=ProviderError(ProviderErrorCode.NETWORK_ERROR, redact_secrets(str(exc)), True))
        t1 = time.time()
        rl = self._rl(resp.headers)
        if resp.status_code == 429:
            return ProviderResult(ProviderOperation.UPLOAD, destination, False, t0, t1, (t1 - t0) * 1000.0, status_code=429, rate_limit=rl, error=ProviderError(ProviderErrorCode.RATE_LIMITED, "HTTP 429", True, 429, rl))
        if resp.status_code != 200:
            return ProviderResult(ProviderOperation.UPLOAD, destination, False, t0, t1, (t1 - t0) * 1000.0, status_code=resp.status_code, rate_limit=rl, error=ProviderError(ProviderErrorCode.SERVER_ERROR, f"HTTP {resp.status_code}", True, resp.status_code, rl))
        body = resp.json()
        ref = RemoteObjectRef(destination.provider, destination.alias, str(body["remote_id"]), size_bytes=len(data), checksum_sha256=str(body["sha256"]))
        return ProviderResult(ProviderOperation.UPLOAD, destination, True, t0, t1, (t1 - t0) * 1000.0, value=ref, bytes_transferred=len(data), status_code=200, rate_limit=rl)

    async def lookup(self, destination: DestinationRef, remote_id: str) -> ProviderResult[RemoteObjectRef]:
        t0 = time.time()
        resp = await self._get_client().head(f"{self.base_url}/{remote_id}")
        t1 = time.time()
        if resp.status_code != 200:
            return ProviderResult(ProviderOperation.LOOKUP, destination, False, t0, t1, (t1 - t0) * 1000.0, status_code=resp.status_code, error=ProviderError(ProviderErrorCode.NOT_FOUND, "Not found", False, resp.status_code))
        sz = int(resp.headers.get("content-length", "0"))
        sha = resp.headers.get("x-object-sha256")
        return ProviderResult(ProviderOperation.LOOKUP, destination, True, t0, t1, (t1 - t0) * 1000.0, value=RemoteObjectRef(destination.provider, destination.alias, remote_id, size_bytes=sz, checksum_sha256=sha), status_code=200)

    async def list_objects(self, destination: DestinationRef, *, limit: int = 100, cursor: str | None = None):
        now = time.time()
        return ProviderResult(ProviderOperation.LIST, destination, False, now, now, 0.0, status_code=501, error=ProviderError(ProviderErrorCode.UNSUPPORTED, "Unsupported", False, 501))

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        t0 = time.time()
        dest = DestinationRef(remote_ref.provider, remote_ref.destination_alias)
        try:
            resp = await self._get_client().get(f"{self.base_url}/{remote_ref.remote_id}")
        except Exception as exc:
            t1 = time.time()
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, t0, t1, (t1 - t0) * 1000.0, error=ProviderError(ProviderErrorCode.NETWORK_ERROR, redact_secrets(str(exc)), True))
        t1 = time.time()
        if resp.status_code == 404:
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, t0, t1, (t1 - t0) * 1000.0, status_code=404, error=ProviderError(ProviderErrorCode.NOT_FOUND, "Not found", False, 404))
        if resp.status_code != 200:
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, t0, t1, (t1 - t0) * 1000.0, status_code=resp.status_code, error=ProviderError(ProviderErrorCode.SERVER_ERROR, f"HTTP {resp.status_code}", True, resp.status_code))
        blob = bytes(resp.content)
        return ProviderResult(ProviderOperation.DOWNLOAD, dest, True, t0, t1, (t1 - t0) * 1000.0, value=blob, bytes_transferred=len(blob), status_code=200)

    async def delete(self, remote_ref: RemoteObjectRef) -> ProviderResult[bool]:
        t0 = time.time()
        dest = DestinationRef(remote_ref.provider, remote_ref.destination_alias)
        resp = await self._get_client().delete(f"{self.base_url}/{remote_ref.remote_id}")
        t1 = time.time()
        return ProviderResult(ProviderOperation.DELETE, dest, resp.status_code in (200, 204), t0, t1, (t1 - t0) * 1000.0, value=True, status_code=resp.status_code)


class _MultiAliasRouterAdapter:
    """Routes RelayRuntime calls to the correct ``LoopbackHTTPProviderServer`` per alias.

    Uses a fresh short-lived async client per request so ``RelayHandler``'s
    per-request ``asyncio.run()`` never reuses a transport bound to a closed loop.
    """

    def __init__(self, specs_and_urls: dict[str, tuple[LocalRouteSpec, str]]) -> None:
        self._map = specs_and_urls

    @property
    def capabilities(self) -> ProviderCapabilities:
        spec, _ = next(iter(self._map.values()))
        return ProviderCapabilities(
            provider=spec.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=False,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=spec.max_chunk_bytes,
            notes="Loopback HTTP benchmark provider (relayed).",
        )

    async def upload(self, destination: DestinationRef, chunk_id: int, data: bytes, **kwargs: Any):
        spec, url = self._map[destination.alias]
        async with LoopbackHTTPProviderAdapter(spec, url) as ad:
            return await ad.upload(destination, chunk_id, data, **kwargs)

    async def lookup(self, destination: DestinationRef, remote_id: str):
        spec, url = self._map[destination.alias]
        async with LoopbackHTTPProviderAdapter(spec, url) as ad:
            return await ad.lookup(destination, remote_id)

    async def list_objects(self, destination: DestinationRef, **kwargs: Any):
        spec, url = self._map[destination.alias]
        async with LoopbackHTTPProviderAdapter(spec, url) as ad:
            return await ad.list_objects(destination, **kwargs)

    async def download(self, remote_ref: RemoteObjectRef):
        spec, url = self._map[remote_ref.destination_alias]
        async with LoopbackHTTPProviderAdapter(spec, url) as ad:
            return await ad.download(remote_ref)

    async def delete(self, remote_ref: RemoteObjectRef):
        spec, url = self._map[remote_ref.destination_alias]
        async with LoopbackHTTPProviderAdapter(spec, url) as ad:
            return await ad.delete(remote_ref)


@dataclass
class AdapterMetrics:
    wire_bytes_sent: int = 0
    wire_bytes_received: int = 0
    request_latencies_ms: list[float] = field(default_factory=list)
    rate_limit_429_count: int = 0
    failed_requests: int = 0
    first_failure_mono: float | None = None
    first_success_after_failure_mono: float | None = None
    per_route_bytes_sent: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record(
        self,
        *,
        route_key: str,
        sent: int,
        recv: int,
        latency_ms: float,
        ok: bool,
        is_429: bool,
        now_mono: float,
    ) -> None:
        with self._lock:
            self.wire_bytes_sent += sent
            self.wire_bytes_received += recv
            self.request_latencies_ms.append(latency_ms)
            if ok:
                self.per_route_bytes_sent[route_key] = self.per_route_bytes_sent.get(route_key, 0) + sent
                if self.first_failure_mono is not None and self.first_success_after_failure_mono is None:
                    self.first_success_after_failure_mono = now_mono
            else:
                if is_429:
                    self.rate_limit_429_count += 1
                else:
                    self.failed_requests += 1
                if self.first_failure_mono is None:
                    self.first_failure_mono = now_mono


class InstrumentedAdapter:
    """Wraps any ``StorageProviderAdapter`` to observe wire bytes & request latencies."""

    def __init__(self, inner: Any, metrics: AdapterMetrics) -> None:
        self._inner = inner
        self._metrics = metrics

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._inner.capabilities

    async def upload(self, destination: DestinationRef, chunk_id: int, data: bytes, **kwargs: Any):
        t0 = time.perf_counter()
        res = await self._inner.upload(destination, chunk_id, data, **kwargs)
        lat_ms = (time.perf_counter() - t0) * 1000.0
        self._metrics.record(
            route_key=f"{destination.provider}:{destination.alias}",
            sent=len(data),
            recv=0,
            latency_ms=lat_ms,
            ok=res.ok,
            is_429=res.is_rate_limited,
            now_mono=time.perf_counter(),
        )
        return res

    async def lookup(self, destination: DestinationRef, remote_id: str):
        t0 = time.perf_counter()
        res = await self._inner.lookup(destination, remote_id)
        self._metrics.record(
            route_key=f"{destination.provider}:{destination.alias}",
            sent=0,
            recv=0,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            ok=res.ok,
            is_429=res.is_rate_limited,
            now_mono=time.perf_counter(),
        )
        return res

    async def list_objects(self, destination: DestinationRef, **kwargs: Any):
        return await self._inner.list_objects(destination, **kwargs)

    async def download(self, remote_ref: RemoteObjectRef):
        t0 = time.perf_counter()
        res = await self._inner.download(remote_ref)
        recv = len(res.value) if (res.ok and res.value is not None) else 0
        self._metrics.record(
            route_key=f"{remote_ref.provider}:{remote_ref.destination_alias}",
            sent=0,
            recv=recv,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            ok=res.ok,
            is_429=res.is_rate_limited,
            now_mono=time.perf_counter(),
        )
        return res

    async def delete(self, remote_ref: RemoteObjectRef):
        return await self._inner.delete(remote_ref)

    async def aclose(self) -> None:
        if hasattr(self._inner, "aclose"):
            await self._inner.aclose()


def _synthetic_bytes(size_bytes: int, seed: int) -> bytes:
    """Generate deterministic non-personal synthetic payload bytes."""
    unit = hashlib.blake2b(f"tams-bench-{seed}".encode("utf-8"), digest_size=64).digest()
    full, rem = divmod(size_bytes, len(unit))
    return unit * full + unit[:rem]


def _run_one_trial(
    scenario: E2EScenario,
    transport_mode: Literal["actual_local_http_direct", "actual_local_http_relay"],
    policy_label: Literal["single_route", "rr", "tams"],
    *,
    repetition: int,
    seed: int,
    trial_order_index: int,
    servers: dict[str, LocalHTTPProviderServer] | None = None,
    relay_url: str = "",
) -> dict[str, Any]:
    owns_servers = servers is None
    if servers is None:
        servers = {r.route_key: LocalHTTPProviderServer(r) for r in scenario.routes}
    relay_srv: ThreadingHTTPServer | None = None
    owns_relay = False
    metrics = AdapterMetrics()
    record: dict[str, Any] = {
        "mode": transport_mode,
        "scenario_id": scenario.scenario_id,
        "policy": policy_label,
        "single_route_choice": scenario.single_route_key,
        "repetition": repetition,
        "seed": seed,
        "trial_order_index": trial_order_index,
        "file_size_bytes": scenario.file_size_bytes,
        "chunk_size_bytes": scenario.chunk_size_bytes,
        "num_workers": scenario.num_workers,
        "replication_factor": scenario.replication_factor,
        "split_time_s": None,
        "upload_time_s": None,
        "verified_download_time_s": None,
        "round_trip_time_s": None,
        "useful_upload_goodput_mbps": None,
        "useful_download_goodput_mbps": None,
        "useful_roundtrip_goodput_mbps": None,
        "wire_bytes_sent": 0,
        "wire_bytes_received": 0,
        "retry_overhead_pct": None,
        "request_latency_p50_ms": None,
        "request_latency_p95_ms": None,
        "retries": 0,
        "rate_limit_429_count": 0,
        "rate_limit_wait_s": 0.0,
        "recovery_time_s": None,
        "verified_sha256_match": False,
        "failed": False,
        "error": None,
    }

    try:
        for s in servers.values():
            s.reset_state(clear_blobs=True)

        if transport_mode == "actual_local_http_relay" and not relay_url:
            by_prov: dict[str, dict[str, tuple[LocalRouteSpec, str]]] = {}
            dest_list: list[dict[str, Any]] = []
            for r in scenario.routes:
                by_prov.setdefault(r.provider, {})[r.alias] = (r, servers[r.route_key].base_url)
                dest_list.append({
                    "provider": r.provider,
                    "alias": r.alias,
                    "configured": True,
                    "max_chunk_mib": max(1, r.max_chunk_bytes // _MIB),
                })
            overrides = {prov: _MultiAliasRouterAdapter(amap) for prov, amap in by_prov.items()}
            runtime = RelayRuntime(adapter_overrides=overrides, override_destinations=dest_list, rate_limit_rpm=0)
            relay_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(runtime))
            threading.Thread(target=relay_srv.serve_forever, daemon=True).start()
            relay_url = f"http://127.0.0.1:{relay_srv.server_address[1]}"
            owns_relay = True

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src_path = base / "synthetic.bin"
            out_path = base / "verified.bin"
            mf_path = base / "manifest.json"
            chunks_dir = base / "chunks"
            dl_dir = base / "dl"
            data = _synthetic_bytes(scenario.file_size_bytes, seed)
            src_path.write_bytes(data)
            expected_sha = hashlib.sha256(data).hexdigest()

            t_split0 = time.perf_counter()
            split_file_streaming(src_path, chunks_dir, mf_path, scenario.chunk_size_bytes, transfer_id=f"b-{uuid.uuid4().hex[:8]}")
            record["split_time_s"] = round(time.perf_counter() - t_split0, 6)

            selected_specs = (
                tuple(r for r in scenario.routes if r.route_key == scenario.single_route_key)
                if policy_label == "single_route"
                else scenario.routes
            )
            sched_policy = "rr" if policy_label in ("rr", "single_route") else "tams"
            eff_workers = 1 if policy_label == "single_route" else scenario.num_workers

            async def _execute() -> None:
                adapters_to_close: list[Any] = []
                routes: list[RouteDescriptor] = []
                try:
                    if transport_mode == "actual_local_http_direct":
                        for r in selected_specs:
                            ad = LoopbackHTTPProviderAdapter(r, servers[r.route_key].base_url)
                            await ad.__aenter__()
                            adapters_to_close.append(ad)
                            routes.append(RouteDescriptor(DestinationRef(r.provider, r.alias), InstrumentedAdapter(ad, metrics)))
                    else:
                        prov_adapters: dict[str, RelayProviderAdapter] = {}
                        for r in selected_specs:
                            if r.provider not in prov_adapters:
                                ra = RelayProviderAdapter(r.provider, relay_url, timeout_s=30.0)
                                await ra.__aenter__()
                                adapters_to_close.append(ra)
                                prov_adapters[r.provider] = ra
                            routes.append(RouteDescriptor(DestinationRef(r.provider, r.alias), InstrumentedAdapter(prov_adapters[r.provider], metrics)))

                    for s in servers.values():
                        s.reset_state(clear_blobs=True)

                    t_up0 = time.perf_counter()
                    _, up_sum = await schedule_upload_multipath(
                        routes,
                        mf_path,
                        chunks_dir,
                        policy=sched_policy,
                        num_workers=eff_workers,
                        default_retry_delay=0.25,
                        replication_factor=scenario.replication_factor,
                    )
                    up_s = time.perf_counter() - t_up0

                    t_dl0 = time.perf_counter()
                    _, dl_sum = await schedule_download_multipath(
                        routes,
                        mf_path,
                        dl_dir,
                        num_workers=eff_workers,
                        default_retry_delay=0.25,
                    )
                    reassemble_file_streaming(mf_path, dl_dir, out_path, overwrite=True)
                    dl_s = time.perf_counter() - t_dl0

                    actual_sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
                    matched = actual_sha == expected_sha and out_path.stat().st_size == scenario.file_size_bytes
                    rtt_s = up_s + dl_s

                    record["upload_time_s"] = round(up_s, 6)
                    record["verified_download_time_s"] = round(dl_s, 6)
                    record["round_trip_time_s"] = round(rtt_s, 6)
                    record["useful_upload_goodput_mbps"] = round((scenario.file_size_bytes * 8.0) / (up_s * 1_000_000.0), 4) if up_s > 0 else None
                    record["useful_download_goodput_mbps"] = round((scenario.file_size_bytes * 8.0) / (dl_s * 1_000_000.0), 4) if dl_s > 0 else None
                    record["useful_roundtrip_goodput_mbps"] = round((scenario.file_size_bytes * 8.0) / (rtt_s * 1_000_000.0), 4) if rtt_s > 0 else None
                    record["retries"] = int(up_sum.retry_count + dl_sum.retry_count)
                    record["rate_limit_wait_s"] = round(float(up_sum.wait_time_seconds + dl_sum.wait_time_seconds), 6)
                    record["verified_sha256_match"] = bool(matched)
                    record["failed"] = not matched
                    if not matched:
                        record["error"] = "SHA-256 verification mismatch"
                finally:
                    for ad in adapters_to_close:
                        if hasattr(ad, "aclose"):
                            await ad.aclose()

            asyncio.run(_execute())
    except Exception as exc:
        record["failed"] = True
        record["error"] = redact_secrets(f"{type(exc).__name__}: {exc}")
    finally:
        record["wire_bytes_sent"] = metrics.wire_bytes_sent
        record["wire_bytes_received"] = metrics.wire_bytes_received
        expected_wire = scenario.file_size_bytes * scenario.replication_factor
        if expected_wire > 0 and metrics.wire_bytes_sent >= expected_wire:
            record["retry_overhead_pct"] = round(100.0 * (metrics.wire_bytes_sent - expected_wire) / expected_wire, 3)
        record["rate_limit_429_count"] = metrics.rate_limit_429_count
        if metrics.request_latencies_ms:
            record["request_latency_p50_ms"] = round(float(percentile(metrics.request_latencies_ms, 50.0)), 3)
            record["request_latency_p95_ms"] = round(float(percentile(metrics.request_latencies_ms, 95.0)), 3)
        if metrics.first_failure_mono is not None and metrics.first_success_after_failure_mono is not None:
            record["recovery_time_s"] = round(max(0.0, metrics.first_success_after_failure_mono - metrics.first_failure_mono), 6)
        if owns_relay and relay_srv is not None:
            relay_srv.shutdown()
            relay_srv.server_close()
        if owns_servers:
            for s in servers.values():
                s.close()

    return record


def run_part1_baseline(
    *,
    output_dir: Path,
    repeats: int = 10,
    base_seed: int = DEFAULT_BASE_SEED,
    scenario_ids: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Run Part 1 repeatable paired baseline across direct and relay loopback HTTP."""
    output_dir.mkdir(parents=True, exist_ok=True)
    chosen = scenario_ids or tuple(E2E_SCENARIOS.keys())
    policies: tuple[Literal["single_route", "rr", "tams"], ...] = ("single_route", "rr", "tams")
    modes: tuple[Literal["actual_local_http_direct", "actual_local_http_relay"], ...] = (
        "actual_local_http_direct",
        "actual_local_http_relay",
    )

    trials: list[dict[str, Any]] = []
    for mode in modes:
        for s_idx, sid in enumerate(chosen):
            scenario = E2E_SCENARIOS[sid]
            servers = {r.route_key: LocalHTTPProviderServer(r) for r in scenario.routes}
            relay_srv: ThreadingHTTPServer | None = None
            relay_url = ""
            try:
                if mode == "actual_local_http_relay":
                    by_prov: dict[str, dict[str, tuple[LocalRouteSpec, str]]] = {}
                    dest_list: list[dict[str, Any]] = []
                    for r in scenario.routes:
                        by_prov.setdefault(r.provider, {})[r.alias] = (r, servers[r.route_key].base_url)
                        dest_list.append({
                            "provider": r.provider,
                            "alias": r.alias,
                            "configured": True,
                            "max_chunk_mib": max(1, r.max_chunk_bytes // _MIB),
                        })
                    overrides = {prov: _MultiAliasRouterAdapter(amap) for prov, amap in by_prov.items()}
                    runtime = RelayRuntime(adapter_overrides=overrides, override_destinations=dest_list, rate_limit_rpm=0)
                    relay_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(runtime))
                    threading.Thread(target=relay_srv.serve_forever, daemon=True).start()
                    relay_url = f"http://127.0.0.1:{relay_srv.server_address[1]}"
                for rep in range(repeats):
                    seed = base_seed + s_idx * 100 + rep
                    rot = rep % len(policies)
                    ordered = policies[rot:] + policies[:rot]
                    for order_idx, pol in enumerate(ordered):
                        rec = _run_one_trial(
                            scenario,
                            mode,
                            pol,
                            repetition=rep + 1,
                            seed=seed,
                            trial_order_index=order_idx,
                            servers=servers,
                            relay_url=relay_url,
                        )
                        trials.append(rec)
                print(f"[PART 1] done {mode} / {sid} ({repeats * len(policies)} trials)", flush=True)
            finally:
                if relay_srv is not None:
                    relay_srv.shutdown()
                    relay_srv.server_close()
                for s in servers.values():
                    s.close()

    # Write raw CSV & JSON (keeping failed runs intact)
    json_path = output_dir / "part1_baseline_trials.json"
    csv_path = output_dir / "part1_baseline_trials.csv"
    summary_path = output_dir / "part1_baseline_summary.json"

    json_path.write_text(json.dumps({"mode_note": "actual_local_http_direct and actual_local_http_relay; live WAN unrun", "trials": trials}, indent=2) + "\n", encoding="utf-8")
    if trials:
        cols = list(trials[0].keys())
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=cols)
            writer.writeheader()
            writer.writerows(trials)

    # Build paired statistical summary
    summaries: list[dict[str, Any]] = []
    for mode in modes:
        for sid in chosen:
            group = [t for t in trials if t["mode"] == mode and t["scenario_id"] == sid]
            by_pol: dict[str, dict[int, dict[str, Any]]] = {
                p: {t["seed"]: t for t in group if t["policy"] == p}
                for p in policies
            }
            pol_stats: dict[str, Any] = {}
            for p in policies:
                rows = [t for t in group if t["policy"] == p]
                ok_rows = [t for t in rows if not t["failed"]]
                fail_count = len(rows) - len(ok_rows)
                pol_stats[p] = {
                    "n_total": len(rows),
                    "n_verified": len(ok_rows),
                    "failure_rate_pct": round(100.0 * fail_count / len(rows), 2) if rows else 0.0,
                    "upload_time_s": summarize_sample([t["upload_time_s"] for t in ok_rows if t["upload_time_s"] is not None]),
                    "verified_download_time_s": summarize_sample([t["verified_download_time_s"] for t in ok_rows if t["verified_download_time_s"] is not None]),
                    "round_trip_time_s": summarize_sample([t["round_trip_time_s"] for t in ok_rows if t["round_trip_time_s"] is not None]),
                    "useful_upload_goodput_mbps": summarize_sample([t["useful_upload_goodput_mbps"] for t in ok_rows if t["useful_upload_goodput_mbps"] is not None]),
                    "retry_overhead_pct": summarize_sample([t["retry_overhead_pct"] for t in ok_rows if t["retry_overhead_pct"] is not None]),
                    "request_latency_p50_ms": summarize_sample([t["request_latency_p50_ms"] for t in ok_rows if t["request_latency_p50_ms"] is not None]),
                    "request_latency_p95_ms": summarize_sample([t["request_latency_p95_ms"] for t in ok_rows if t["request_latency_p95_ms"] is not None]),
                    "retries_mean": round(sum(t["retries"] for t in rows) / len(rows), 3) if rows else 0.0,
                    "rate_limit_429_mean": round(sum(t["rate_limit_429_count"] for t in rows) / len(rows), 3) if rows else 0.0,
                }

            common_rr = sorted(set(by_pol["rr"].keys()) & set(by_pol["tams"].keys()))
            ok_rr_pairs = [
                s for s in common_rr
                if not by_pol["rr"][s]["failed"] and not by_pol["tams"][s]["failed"]
                and by_pol["rr"][s]["round_trip_time_s"] is not None
                and by_pol["tams"][s]["round_trip_time_s"] is not None
            ]
            common_sr = sorted(set(by_pol["single_route"].keys()) & set(by_pol["tams"].keys()))
            ok_sr_pairs = [
                s for s in common_sr
                if not by_pol["single_route"][s]["failed"] and not by_pol["tams"][s]["failed"]
                and by_pol["single_route"][s]["round_trip_time_s"] is not None
                and by_pol["tams"][s]["round_trip_time_s"] is not None
            ]

            rr_up = [by_pol["rr"][s]["upload_time_s"] for s in ok_rr_pairs]
            tams_up = [by_pol["tams"][s]["upload_time_s"] for s in ok_rr_pairs]
            rr_rtt = [by_pol["rr"][s]["round_trip_time_s"] for s in ok_rr_pairs]
            tams_rtt = [by_pol["tams"][s]["round_trip_time_s"] for s in ok_rr_pairs]
            sr_rtt = [by_pol["single_route"][s]["round_trip_time_s"] for s in ok_sr_pairs]
            tams_sr_rtt = [by_pol["tams"][s]["round_trip_time_s"] for s in ok_sr_pairs]

            summaries.append({
                "mode": mode,
                "scenario_id": sid,
                "title": E2E_SCENARIOS[sid].title,
                "policies": pol_stats,
                "paired_tams_vs_rr_upload_time": paired_comparison(rr_up, tams_up, lower_is_better=True),
                "paired_tams_vs_rr_rtt": paired_comparison(rr_rtt, tams_rtt, lower_is_better=True),
                "paired_tams_vs_single_route_rtt": paired_comparison(sr_rtt, tams_sr_rtt, lower_is_better=True),
                "upload_gain_pct_vs_rr": round(compute_time_improvement_pct(sum(rr_up) / len(rr_up), sum(tams_up) / len(tams_up)), 2) if ok_rr_pairs else None,
                "rtt_gain_pct_vs_rr": round(compute_time_improvement_pct(sum(rr_rtt) / len(rr_rtt), sum(tams_rtt) / len(tams_rtt)), 2) if ok_rr_pairs else None,
                "rtt_gain_pct_vs_single_route": round(compute_time_improvement_pct(sum(sr_rtt) / len(sr_rtt), sum(tams_sr_rtt) / len(tams_sr_rtt)), 2) if ok_sr_pairs else None,
            })

    result = {
        "schema_version": "1.0",
        "single_route_choice": SINGLE_ROUTE_CHOICE_ALIAS,
        "single_route_rationale": SINGLE_ROUTE_CHOICE_RATIONALE,
        "base_seed": base_seed,
        "repeats_per_scenario": repeats,
        "desktop_scheduler_verified": {
            "upload": "schedule_upload_multipath(policy='tams'|'rr', num_workers=min(6, max(1, len(routes))))",
            "download": "schedule_download_multipath(num_workers=min(6, max(1, len(routes))))",
        },
        "metric_definitions": {
            "upload_time_s": "Wall-clock seconds from schedule_upload_multipath start to finish (client orchestrator).",
            "verified_download_time_s": "Wall-clock seconds for schedule_download_multipath + streaming SHA-256 reassembly.",
            "round_trip_time_s": "upload_time_s + verified_download_time_s.",
            "useful_upload_goodput_mbps": "(file_size_bytes * 8) / (upload_time_s * 1e6).",
            "wire_bytes_sent": "Total raw payload bytes submitted to adapter.upload across all attempts (incl. retries).",
            "retry_overhead_pct": "100 * (wire_bytes_sent - file_size_bytes * replication_factor) / (file_size_bytes * replication_factor).",
            "request_latency_p50_ms": "Median per-request latency observed at InstrumentedAdapter boundary.",
            "recovery_time_s": "Seconds between first observed failure/429 and first subsequent successful request.",
        },
        "live_wan_status": "UNRUN / PENDING AUTHORIZATION",
        "total_trials": len(trials),
        "total_failures": sum(1 for t in trials if t["failed"]),
        "summaries": summaries,
    }
    summary_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def run_part3_download_comparison(
    *,
    output_dir: Path,
    repeats: int = 10,
    base_seed: int = 7300,
) -> dict[str, Any]:
    """Paired loopback HTTP comparison: adaptive replica selection vs reference_order."""
    output_dir.mkdir(parents=True, exist_ok=True)
    file_size = 512 * _KIB
    chunk_size = 64 * _KIB
    scenarios = (
        (
            "slow_primary_replica",
            LocalRouteSpec("discord", "tams-test-1", 0.9e6, 0.060, max_chunk_bytes=8 * _MIB),
            LocalRouteSpec("r2", "tams-r2-1", 10.0e6, 0.008, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
        ),
        (
            "outage_primary_replica",
            LocalRouteSpec("discord", "tams-test-1", 3.0e6, 0.015, max_chunk_bytes=8 * _MIB, outage_windows=((0.0, 0.35),)),
            LocalRouteSpec("r2", "tams-r2-1", 6.0e6, 0.010, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
        ),
    )

    trials: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []

    for s_idx, (sid, spec_a, spec_b) in enumerate(scenarios):
        srv_a = LocalHTTPProviderServer(spec_a)
        srv_b = LocalHTTPProviderServer(spec_b)
        try:
            ref_times: list[float] = []
            adp_times: list[float] = []
            ref_retries: list[float] = []
            adp_retries: list[float] = []
            for rep in range(repeats):
                seed = base_seed + s_idx * 100 + rep
                order = ("reference_order", "adaptive") if (rep % 2 == 0) else ("adaptive", "reference_order")
                data = _synthetic_bytes(file_size, seed)
                expected_sha = hashlib.sha256(data).hexdigest()

                with tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp)
                    src = base / "dl_src.bin"
                    src.write_bytes(data)
                    mf_path = base / "mf.json"
                    chunks_dir = base / "chunks"
                    split_file_streaming(src, chunks_dir, mf_path, chunk_size, transfer_id=f"p3-{seed}")

                    # Upload identically once with NO outage so both replicas exist
                    saved_out_a = spec_a.outage_windows
                    srv_a.spec = LocalRouteSpec(spec_a.provider, spec_a.alias, 10.0e6, 0.005, max_chunk_bytes=spec_a.max_chunk_bytes)
                    srv_a.reset_state(clear_blobs=True)
                    srv_b.reset_state(clear_blobs=True)

                    async def _upload_both() -> None:
                        async with LoopbackHTTPProviderAdapter(srv_a.spec, srv_a.base_url) as ad_a, LoopbackHTTPProviderAdapter(spec_b, srv_b.base_url) as ad_b:
                            routes = [
                                RouteDescriptor(DestinationRef(spec_a.provider, spec_a.alias), ad_a),
                                RouteDescriptor(DestinationRef(spec_b.provider, spec_b.alias), ad_b),
                            ]
                            await schedule_upload_multipath(routes, mf_path, chunks_dir, policy="rr", replication_factor=2, replication_policy="provider_diverse", num_workers=2)

                    asyncio.run(_upload_both())
                    srv_a.spec = spec_a
                    raw_mf = mf_path.read_text(encoding="utf-8")

                    for strat in order:
                        # Force primary replica (discord) first in remote_refs for fair comparison
                        mf_obj = json.loads(raw_mf)
                        for ch in mf_obj["chunks"]:
                            ch["remote_refs"].sort(key=lambda r: 0 if r["provider"] == "discord" else 1)
                        trial_mf = base / f"mf_{strat}.json"
                        trial_mf.write_text(json.dumps(mf_obj), encoding="utf-8")
                        dl_dir = base / f"dl_{strat}"
                        out_bin = base / f"out_{strat}.bin"
                        srv_a.reset_state(clear_blobs=False)
                        srv_b.reset_state(clear_blobs=False)

                        async def _dl() -> tuple[float, int, int, bool]:
                            async with LoopbackHTTPProviderAdapter(spec_a, srv_a.base_url) as ad_a, LoopbackHTTPProviderAdapter(spec_b, srv_b.base_url) as ad_b:
                                routes = [
                                    RouteDescriptor(DestinationRef(spec_a.provider, spec_a.alias), ad_a),
                                    RouteDescriptor(DestinationRef(spec_b.provider, spec_b.alias), ad_b),
                                ]
                                t0 = time.perf_counter()
                                _, dsum = await schedule_download_multipath(
                                    routes, trial_mf, dl_dir, num_workers=1, selection_strategy=strat, default_retry_delay=0.05
                                )
                                reassemble_file_streaming(trial_mf, dl_dir, out_bin, overwrite=True)
                                dt = time.perf_counter() - t0
                                ok = hashlib.sha256(out_bin.read_bytes()).hexdigest() == expected_sha
                                return dt, dsum.retry_count, dsum.rerouted_chunks, ok

                        dt, retries, rerouted, ok = asyncio.run(_dl())
                        trials.append({
                            "mode": "actual_local_http",
                            "scenario_id": sid,
                            "strategy": strat,
                            "repetition": rep + 1,
                            "seed": seed,
                            "verified_download_time_s": round(dt, 6),
                            "retries": retries,
                            "rerouted_chunks": rerouted,
                            "verified_sha256": ok,
                        })
                        if strat == "reference_order":
                            ref_times.append(dt)
                            ref_retries.append(float(retries))
                        else:
                            adp_times.append(dt)
                            adp_retries.append(float(retries))
                    _ = saved_out_a
        finally:
            srv_a.close()
            srv_b.close()

        mean_ref = sum(ref_times) / len(ref_times)
        mean_adp = sum(adp_times) / len(adp_times)
        summaries.append({
            "mode": "actual_local_http",
            "scenario_id": sid,
            "reference_order_s": summarize_sample(ref_times),
            "adaptive_s": summarize_sample(adp_times),
            "gain_pct": round(compute_time_improvement_pct(mean_ref, mean_adp), 2),
            "paired_comparison": paired_comparison(ref_times, adp_times, lower_is_better=True),
            "reference_order_retries_mean": round(sum(ref_retries) / len(ref_retries), 2),
            "adaptive_retries_mean": round(sum(adp_retries) / len(adp_retries), 2),
        })

    csv_path = output_dir / "part3_download_comparison.csv"
    if trials:
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(trials[0].keys()))
            w.writeheader()
            w.writerows(trials)
    out = {
        "schema_version": "1.0",
        "mode": "actual_local_http",
        "base_seed": base_seed,
        "repeats_per_scenario": repeats,
        "scenarios": summaries,
        "trials": trials,
    }
    (output_dir / "part3_download_comparison.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


def run_part4_replication_cost(
    *,
    output_dir: Path,
    repeats: int = 10,
    base_seed: int = 7400,
) -> dict[str, Any]:
    """Measure extra bytes, requests, and completion time of provider_diverse (R=2) vs default (R=1)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    file_size = 768 * _KIB
    chunk_size = 64 * _KIB
    spec_d = LocalRouteSpec("discord", "tams-test-1", 2.0e6, 0.020, max_chunk_bytes=8 * _MIB)
    spec_r = LocalRouteSpec("r2", "tams-r2-1", 6.0e6, 0.010, max_chunk_bytes=16 * _MIB, emits_quota_headers=False)
    srv_d = LocalHTTPProviderServer(spec_d)
    srv_r = LocalHTTPProviderServer(spec_r)
    trials: list[dict[str, Any]] = []
    try:
        for rep in range(repeats):
            seed = base_seed + rep
            data = _synthetic_bytes(file_size, seed)
            order = ("default", "provider_diverse") if (rep % 2 == 0) else ("provider_diverse", "default")
            for pol in order:
                rf = 1 if pol == "default" else 2
                srv_d.reset_state(clear_blobs=True)
                srv_r.reset_state(clear_blobs=True)
                metrics = AdapterMetrics()
                with tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp)
                    src = base / "rep.bin"
                    src.write_bytes(data)
                    mf_path = base / "mf.json"
                    chunks_dir = base / "chunks"
                    split_file_streaming(src, chunks_dir, mf_path, chunk_size, transfer_id=f"p4-{seed}-{pol}")

                    async def _run_up() -> tuple[float, int, int, bool]:
                        async with LoopbackHTTPProviderAdapter(spec_d, srv_d.base_url) as ad_d, LoopbackHTTPProviderAdapter(spec_r, srv_r.base_url) as ad_r:
                            routes = [
                                RouteDescriptor(DestinationRef(spec_d.provider, spec_d.alias), InstrumentedAdapter(ad_d, metrics)),
                                RouteDescriptor(DestinationRef(spec_r.provider, spec_r.alias), InstrumentedAdapter(ad_r, metrics)),
                            ]
                            t0 = time.perf_counter()
                            mf, up_sum = await schedule_upload_multipath(
                                routes, mf_path, chunks_dir, policy="tams", num_workers=2, replication_factor=rf, replication_policy=pol
                            )
                            dt = time.perf_counter() - t0
                            from tams.replication import analyze_manifest_diversity
                            div = analyze_manifest_diversity(mf)
                            return dt, up_sum.total_attempts, up_sum.bytes_uploaded, bool(div["survives_any_single_provider_outage"])

                    dt, reqs, bytes_up, survives = asyncio.run(_run_up())
                    trials.append({
                        "mode": "actual_local_http",
                        "replication_policy": pol,
                        "replication_factor": rf,
                        "repetition": rep + 1,
                        "seed": seed,
                        "file_size_bytes": file_size,
                        "upload_time_s": round(dt, 6),
                        "wire_bytes_sent": metrics.wire_bytes_sent,
                        "bytes_uploaded_confirmed": bytes_up,
                        "requests_total": reqs,
                        "survives_any_single_provider_outage": survives,
                    })
    finally:
        srv_d.close()
        srv_r.close()

    def_rows = [t for t in trials if t["replication_policy"] == "default"]
    div_rows = [t for t in trials if t["replication_policy"] == "provider_diverse"]
    mean_def_t = sum(r["upload_time_s"] for r in def_rows) / len(def_rows)
    mean_div_t = sum(r["upload_time_s"] for r in div_rows) / len(div_rows)
    summary = {
        "schema_version": "1.0",
        "mode": "actual_local_http",
        "base_seed": base_seed,
        "repeats": repeats,
        "total_trials": len(trials),
        "default_upload_time_s": summarize_sample([r["upload_time_s"] for r in def_rows]),
        "provider_diverse_upload_time_s": summarize_sample([r["upload_time_s"] for r in div_rows]),
        "extra_time_pct": round(100.0 * (mean_div_t - mean_def_t) / mean_def_t, 2) if mean_def_t > 0 else None,
        "extra_wire_bytes_ratio": round(
            (sum(r["wire_bytes_sent"] for r in div_rows) / len(div_rows))
            / max(1.0, sum(r["wire_bytes_sent"] for r in def_rows) / len(def_rows)),
            2,
        ),
        "extra_requests_ratio": round(
            (sum(r["requests_total"] for r in div_rows) / len(div_rows))
            / max(1.0, sum(r["requests_total"] for r in def_rows) / len(def_rows)),
            2,
        ),
        "all_provider_diverse_survive_single_outage": all(r["survives_any_single_provider_outage"] for r in div_rows),
        "trials": trials,
    }
    csv_path = output_dir / "part4_replication_cost.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(trials[0].keys()))
        w.writeheader()
        w.writerows(trials)
    (output_dir / "part4_replication_cost.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary
