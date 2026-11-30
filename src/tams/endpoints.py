"""Asynchronous HTTP overlay endpoint adapter and rate-limit header parser."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx


@dataclass(frozen=True, slots=True)
class EndpointConfig:
    """Safe endpoint descriptor that hides the secret webhook URL from repr/logs."""

    endpoint_id: str
    url: str

    def __repr__(self) -> str:
        return f"EndpointConfig(endpoint_id={self.endpoint_id!r})"

    def __str__(self) -> str:
        return self.endpoint_id


@dataclass(frozen=True, slots=True)
class UploadResult:
    """Structured telemetry returned for each chunk upload attempt."""

    endpoint_id: str
    chunk_id: int
    dispatch_ts: float
    complete_ts: float
    status_code: int
    bytes_sent: int
    latency_ms: float
    ratelimit_limit: int | None
    ratelimit_remaining: int | None
    ratelimit_reset_after: float | None
    retry_after: float | None
    error: str | None = None

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    @property
    def is_rate_limited(self) -> bool:
        return self.status_code == 429


def load_endpoints(
    config_path: str | Path = "config.json",
    *,
    expected_count: int | None = None,
    min_count: int = 1,
) -> list[EndpointConfig]:
    """Load and validate webhook URLs from a local JSON config file.

    Args:
        config_path: Path to ``config.json`` containing ``{"webhooks": [...]}``.
        expected_count: If provided, require an exact number of webhook URLs.
        min_count: Minimum number of webhook URLs required (default: 1).

    Returns:
        List of ``EndpointConfig`` objects with safe labels (``endpoint-1``, ...).
    """
    path = Path(config_path)
    if not path.is_file():
        raise FileNotFoundError(
            f"Config file not found at {path}. Copy config.example.json to config.json."
        )

    try:
        raw_data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc.msg}") from exc

    if not isinstance(raw_data, dict) or "webhooks" not in raw_data:
        raise ValueError(f"Config {path} must be a JSON object with a 'webhooks' list.")

    webhooks = raw_data["webhooks"]
    if not isinstance(webhooks, list):
        raise ValueError(f"'webhooks' in {path} must be a list of URL strings.")

    if expected_count is not None and len(webhooks) != expected_count:
        raise ValueError(
            f"Expected {expected_count} webhook URLs in {path}, found {len(webhooks)}."
        )
    if len(webhooks) < min_count:
        raise ValueError(
            f"Expected at least {min_count} webhook URL(s) in {path}, found {len(webhooks)}."
        )

    endpoints: list[EndpointConfig] = []
    for idx, url in enumerate(webhooks, start=1):
        if not isinstance(url, str) or not url.strip():
            raise ValueError(f"Webhook entry #{idx} in {path} is empty or not a string.")
        cleaned = url.strip()
        if cleaned.startswith("PASTE_WEBHOOK_"):
            raise ValueError(
                f"Webhook entry #{idx} in {path} still contains a placeholder value."
            )
        endpoints.append(EndpointConfig(endpoint_id=f"endpoint-{idx}", url=cleaned))

    return endpoints


def _parse_int_header(headers: httpx.Headers, name: str) -> int | None:
    value = headers.get(name)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _parse_float_header(headers: httpx.Headers, name: str) -> float | None:
    value = headers.get(name)
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _extract_retry_after(response: httpx.Response, reset_after: float | None) -> float | None:
    """Extract retry delay in seconds from 429 JSON body, Retry-After, or Reset-After."""
    if response.status_code == 429:
        try:
            body: Any = response.json()
            if isinstance(body, dict) and body.get("retry_after") is not None:
                return float(body["retry_after"])
        except (ValueError, TypeError):
            pass

    header_retry = _parse_float_header(response.headers, "Retry-After")
    if header_retry is not None:
        return header_retry

    if response.status_code == 429:
        return reset_after
    return None


class OverlayEndpointAdapter:
    """Reusable async HTTP client for uploading binary chunks to webhook endpoints."""

    def __init__(
        self,
        endpoints: list[EndpointConfig],
        *,
        timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not endpoints:
            raise ValueError("OverlayEndpointAdapter requires at least one endpoint.")
        self.endpoints = endpoints
        self._timeout = timeout
        self._external_client = client is not None
        self._client = client

    async def __aenter__(self) -> OverlayEndpointAdapter:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._client is not None and not self._external_client:
            await self._client.aclose()
            self._client = None

    async def upload_chunk(
        self,
        endpoint: EndpointConfig,
        chunk_id: int,
        data: bytes,
    ) -> UploadResult:
        """Upload a single chunk via multipart/form-data and return structured telemetry."""
        if self._client is None:
            raise RuntimeError(
                "OverlayEndpointAdapter must be used as an async context manager."
            )

        files = {
            "file": (f"chunk_{chunk_id}.bin", data, "application/octet-stream"),
        }

        dispatch_ts = time.time()
        start_mono = time.perf_counter()

        try:
            response = await self._client.post(endpoint.url, files=files)
        except httpx.HTTPError as exc:
            complete_ts = time.time()
            latency_ms = (time.perf_counter() - start_mono) * 1000.0
            return UploadResult(
                endpoint_id=endpoint.endpoint_id,
                chunk_id=chunk_id,
                dispatch_ts=dispatch_ts,
                complete_ts=complete_ts,
                status_code=0,
                bytes_sent=len(data),
                latency_ms=latency_ms,
                ratelimit_limit=None,
                ratelimit_remaining=None,
                ratelimit_reset_after=None,
                retry_after=None,
                error=type(exc).__name__,
            )

        complete_ts = time.time()
        latency_ms = (time.perf_counter() - start_mono) * 1000.0

        limit = _parse_int_header(response.headers, "X-RateLimit-Limit")
        remaining = _parse_int_header(response.headers, "X-RateLimit-Remaining")
        reset_after = _parse_float_header(response.headers, "X-RateLimit-Reset-After")
        retry_after = _extract_retry_after(response, reset_after)

        return UploadResult(
            endpoint_id=endpoint.endpoint_id,
            chunk_id=chunk_id,
            dispatch_ts=dispatch_ts,
            complete_ts=complete_ts,
            status_code=response.status_code,
            bytes_sent=len(data),
            latency_ms=latency_ms,
            ratelimit_limit=limit,
            ratelimit_remaining=remaining,
            ratelimit_reset_after=reset_after,
            retry_after=retry_after,
            error=None,
        )


async def _run_local_verification() -> None:
    """Verify config loading, header/429 parsing, and URL redaction with mocked HTTP."""
    import tempfile

    # 1. Verify config loading and validation
    with tempfile.TemporaryDirectory() as tmp_dir:
        cfg_path = Path(tmp_dir) / "config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "webhooks": [
                        "https://example.invalid/webhooks/1/secret-a",
                        "https://example.invalid/webhooks/2/secret-b",
                        "https://example.invalid/webhooks/3/secret-c",
                    ]
                }
            ),
            encoding="utf-8",
        )
        loaded = load_endpoints(cfg_path, expected_count=3)
        assert [ep.endpoint_id for ep in loaded] == [
            "endpoint-1",
            "endpoint-2",
            "endpoint-3",
        ]
        assert "secret-a" not in repr(loaded[0])

    # 2. Verify mocked 204 success, 429 rate-limit, and transport error handling
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/secret-a"):
            return httpx.Response(
                204,
                headers={
                    "X-RateLimit-Limit": "5",
                    "X-RateLimit-Remaining": "4",
                    "X-RateLimit-Reset-After": "1.750",
                },
            )
        if request.url.path.endswith("/secret-b"):
            return httpx.Response(
                429,
                headers={
                    "X-RateLimit-Limit": "5",
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset-After": "2.100",
                    "Retry-After": "2.100",
                },
                json={"message": "You are being rate limited.", "retry_after": 2.125},
            )
        raise httpx.ConnectTimeout("simulated timeout")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        async with OverlayEndpointAdapter(loaded, client=client) as adapter:
            res_ok = await adapter.upload_chunk(loaded[0], chunk_id=0, data=b"abc")
            assert res_ok.is_success
            assert res_ok.endpoint_id == "endpoint-1"
            assert res_ok.bytes_sent == 3
            assert res_ok.ratelimit_limit == 5
            assert res_ok.ratelimit_remaining == 4
            assert res_ok.ratelimit_reset_after == 1.75
            assert res_ok.retry_after is None

            res_429 = await adapter.upload_chunk(loaded[1], chunk_id=1, data=b"defg")
            assert res_429.is_rate_limited
            assert res_429.endpoint_id == "endpoint-2"
            assert res_429.ratelimit_remaining == 0
            assert res_429.retry_after == 2.125

            res_err = await adapter.upload_chunk(loaded[2], chunk_id=2, data=b"hi")
            assert res_err.status_code == 0
            assert res_err.error == "ConnectTimeout"
            assert "secret-c" not in repr(res_err)

    print("[PASS] endpoints.py config validation, mocked 204/429 parsing, and URL redaction")


if __name__ == "__main__":
    asyncio.run(_run_local_verification())
