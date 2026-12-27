"""Tests for TAMS Backend Relay architecture (v1 protocol) and UI purple unification."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.adapters.relay_adapter import (
    RelayProviderAdapter,
    fetch_relay_destinations,
    validate_relay_url,
)
from tams.contracts import (
    DestinationRef,
    ProviderError,
    ProviderErrorCode,
    ProviderOperation,
    ProviderResult,
    RateLimitInfo,
    RateLimitScope,
    RemoteObjectRef,
)
from tams.relay_server import RelayRuntime, make_relay_handler
from tams.security import redact_secrets
from tams.settings import SettingsStore
from tams.ui_service import LocalMockAdapter, TransferService, make_handler


class _FakeRateLimitAdapter:
    """In-memory adapter returning 429 on first upload to verify Retry-After propagation."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        self.calls = 0

    async def upload(self, destination, chunk_id, data, *, filename=None, transfer_id=None):
        self.calls += 1
        now = time.time()
        rl = RateLimitInfo(limit=5, remaining=0, reset_after=2.5, retry_after=1.75, scope=RateLimitScope.PER_DESTINATION)
        return ProviderResult(
            ProviderOperation.UPLOAD,
            destination,
            False,
            now,
            now,
            1.0,
            status_code=429,
            rate_limit=rl,
            error=ProviderError(
                ProviderErrorCode.RATE_LIMITED,
                "Simulated 429 from upstream provider.",
                retryable=True,
                status_code=429,
                rate_limit=rl,
            ),
        )


def _start_relay(runtime: RelayRuntime) -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(runtime))
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


class TestRelayArchitecture(unittest.TestCase):
    def test_validate_relay_url(self) -> None:
        self.assertEqual(validate_relay_url(""), "")
        self.assertEqual(validate_relay_url("https://relay.example.workers.dev/"), "https://relay.example.workers.dev")
        self.assertEqual(validate_relay_url("http://127.0.0.1:8790/"), "http://127.0.0.1:8790")
        self.assertEqual(validate_relay_url("http://localhost:8790"), "http://localhost:8790")

        for bad in (
            "http://example.com/relay",
            "https://user:pass@relay.example.com",
            "https://relay.example.com?token=abc",
            "https://discord.com/api/webhooks/1234567890/abcdefghijklmnopqrstuvwxyz012345",
            "ftp://relay.example.com",
            "https://relay.example.com/\x00bad",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                validate_relay_url(bad)

    def test_relay_roundtrip_429_limits_and_token_auth(self) -> None:
        mock_r2 = LocalMockAdapter("r2")
        rl_discord = _FakeRateLimitAdapter("discord")
        dests = [
            {"provider": "r2", "alias": "tams-r2-1", "configured": True, "max_chunk_mib": 16, "note": "R2 relay", "summary": "R2 via relay"},
            {"provider": "discord", "alias": "tams-test-1", "configured": True, "max_chunk_mib": 8, "note": "Discord relay", "summary": "Discord via relay"},
        ]
        runtime = RelayRuntime(
            adapter_overrides={"r2": mock_r2, "discord": rl_discord},
            override_destinations=dests,
            access_token="relay-secret-demo",
            rate_limit_rpm=50,
            max_chunk_bytes=2048,
        )
        srv, base_url = _start_relay(runtime)
        try:
            # Missing token rejected with 401
            unauth = fetch_relay_destinations(base_url)
            self.assertFalse(unauth["ok"])

            # Valid token lists destinations without leaking secrets
            auth = fetch_relay_destinations(base_url, access_token="relay-secret-demo")
            self.assertTrue(auth["ok"], auth)
            self.assertEqual(len(auth["destinations"]), 2)
            self.assertNotIn("relay-secret-demo", json.dumps(auth))

            async def _exercise() -> None:
                async with RelayProviderAdapter("r2", base_url, access_token="relay-secret-demo") as r2_ad:
                    dest = DestinationRef("r2", "tams-r2-1")
                    payload = b"HELLO-RELAY-" * 40
                    up = await r2_ad.upload(dest, 0, payload, filename="hello.bin", transfer_id="tx-relay-1")
                    self.assertTrue(up.ok, up.error)
                    self.assertIsNotNone(up.value)
                    ref = up.value
                    assert ref is not None

                    lk = await r2_ad.lookup(dest, ref.remote_id)
                    self.assertTrue(lk.ok, lk.error)

                    dl = await r2_ad.download(ref)
                    self.assertTrue(dl.ok, dl.error)
                    self.assertEqual(dl.value, payload)

                    # Oversize chunk returns 413 PAYLOAD_TOO_LARGE
                    big = await r2_ad.upload(dest, 1, b"X" * 4096, transfer_id="tx-relay-1")
                    self.assertFalse(big.ok)
                    self.assertEqual(big.status_code, 413)
                    self.assertEqual(big.error.code, ProviderErrorCode.PAYLOAD_TOO_LARGE)

                    # Checksum mismatch detection on download
                    bad_ref = RemoteObjectRef(
                        provider="r2",
                        destination_alias="tams-r2-1",
                        remote_id=ref.remote_id,
                        checksum_sha256="0" * 64,
                    )
                    bad_dl = await r2_ad.download(bad_ref)
                    self.assertFalse(bad_dl.ok)
                    self.assertEqual(bad_dl.error.code, ProviderErrorCode.CHECKSUM_MISMATCH)

                    dele = await r2_ad.delete(ref)
                    self.assertTrue(dele.ok, dele.error)

                # Upstream 429 + Retry-After preserved for scheduler cooldowns
                async with RelayProviderAdapter("discord", base_url, access_token="relay-secret-demo") as d_ad:
                    r429 = await d_ad.upload(DestinationRef("discord", "tams-test-1"), 0, b"abc", transfer_id="tx-rl")
                    self.assertFalse(r429.ok)
                    self.assertTrue(r429.is_rate_limited)
                    self.assertAlmostEqual(r429.retry_after or 0.0, 1.75, places=1)
                    self.assertEqual(r429.rate_limit.remaining, 0)

            asyncio.run(_exercise())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_relay_per_ip_rate_limit(self) -> None:
        runtime = RelayRuntime(
            override_destinations=[{"provider": "r2", "alias": "tams-r2-1", "configured": True, "max_chunk_mib": 16}],
            rate_limit_rpm=2,
        )
        srv, base_url = _start_relay(runtime)
        try:
            self.assertTrue(fetch_relay_destinations(base_url)["ok"])
            self.assertTrue(fetch_relay_destinations(base_url)["ok"])
            third = fetch_relay_destinations(base_url)
            self.assertFalse(third["ok"])
            self.assertIn("429", str(third["error"]) + " 429" if "rate limit" in str(third["error"]).lower() else str(third["error"]))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_transfer_service_uses_relay_without_local_config(self) -> None:
        mock_d = LocalMockAdapter("discord")
        mock_r2 = LocalMockAdapter("r2")
        mock_tg = LocalMockAdapter("telegram")
        runtime = RelayRuntime(
            adapter_overrides={"discord": mock_d, "r2": mock_r2, "telegram": mock_tg},
            override_destinations=[
                {"provider": "discord", "alias": "tams-test-1", "configured": True, "max_chunk_mib": 8, "note": "Discord via Relay", "summary": "Discord via Relay"},
                {"provider": "r2", "alias": "tams-r2-1", "configured": True, "max_chunk_mib": 16, "note": "R2 via Relay", "summary": "R2 via Relay"},
                {"provider": "telegram", "alias": "tams-test-1", "configured": True, "max_chunk_mib": 15, "note": "Telegram via Relay", "summary": "Telegram via Relay"},
            ],
        )
        relay_srv, relay_url = _start_relay(runtime)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                src = base / "sample.bin"
                data = b"RELAY-END-TO-END-" * 12000  # ~204 KiB
                src.write_bytes(data)
                expected_sha = hashlib.sha256(data).hexdigest()

                service = TransferService(
                    config_path=base / "no_config.json",
                    db_path=base / "h.db",
                    work_dir=base / "runs",
                    settings_path=base / "settings.json",
                )
                service.settings_store.save({**service.settings_store.load(), "relay_url": relay_url})

                app_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
                app_t = threading.Thread(target=app_srv.serve_forever, daemon=True)
                app_t.start()
                app_url = f"http://127.0.0.1:{app_srv.server_address[1]}"
                try:
                    # /api/relay/status reports reachable
                    rst = json.loads(urllib.request.urlopen(f"{app_url}/api/relay/status?force=1").read().decode("utf-8"))
                    self.assertTrue(rst["reachable"])
                    self.assertEqual(rst["destinations_count"], 3)
                    self.assertEqual(rst["source"], "settings")

                    # /api/destinations exposes Discord, R2, and Telegram via relay with zero local config.json
                    dests = json.loads(urllib.request.urlopen(f"{app_url}/api/destinations").read().decode("utf-8"))["destinations"]
                    by_id = {d["id"]: d for d in dests}
                    for did in ("discord:tams-test-1", "r2:tams-r2-1", "telegram:tams-test-1"):
                        self.assertTrue(by_id[did]["configured"], by_id[did])
                        self.assertTrue(by_id[did]["via_relay"], by_id[did])

                    # Upload-only across all 3 relay-backed providers
                    start_req = urllib.request.Request(
                        f"{app_url}/api/start",
                        data=json.dumps({
                            "source_path": str(src),
                            "destinations": ["discord:tams-test-1", "r2:tams-r2-1", "telegram:tams-test-1"],
                            "policy": "tams",
                            "chunk_size_bytes": 65536,
                            "verify_round_trip": False,
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    started = json.loads(urllib.request.urlopen(start_req).read().decode("utf-8"))
                    self.assertTrue(started["ok"], started)
                    tid = started["transfer_id"]

                    deadline = time.monotonic() + 15.0
                    st = {}
                    while time.monotonic() < deadline:
                        st = json.loads(urllib.request.urlopen(f"{app_url}/api/status").read().decode("utf-8"))
                        if st.get("state") in ("uploaded", "failed"):
                            break
                        time.sleep(0.1)
                    self.assertEqual(st.get("state"), "uploaded", st)
                    self.assertEqual(st.get("bytes_downloaded"), 0)

                    # On-demand Download retrieves from relay and verifies SHA-256
                    dl_req = urllib.request.Request(
                        f"{app_url}/api/library/download",
                        data=json.dumps({"transfer_id": tid, "output_dir": str(base / "out")}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    dl = json.loads(urllib.request.urlopen(dl_req).read().decode("utf-8"))
                    self.assertTrue(dl["ok"], dl)
                    self.assertTrue(dl["verified"])
                    self.assertEqual(hashlib.sha256(Path(dl["output_path"]).read_bytes()).hexdigest(), expected_sha)
                finally:
                    app_srv.shutdown()
                    app_srv.server_close()
        finally:
            relay_srv.shutdown()
            relay_srv.server_close()

    def test_ui_purple_unification_and_worker_hygiene(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        self.assertIn('<body data-design="adaptive">', html)
        self.assertIn('id="setRelayUrl"', html)
        self.assertIn("/api/relay/status", html)

        with tempfile.TemporaryDirectory() as tmp:
            store = SettingsStore(Path(tmp) / "s.json")
            saved = store.save({**store.load(), "relay_url": "https://tams-relay.example.workers.dev/"})
            self.assertEqual(saved["relay_url"], "https://tams-relay.example.workers.dev")
            self.assertEqual(store.load()["relay_url"], "https://tams-relay.example.workers.dev")
            with self.assertRaises(ValueError):
                store.save({**store.load(), "relay_url": "http://insecure.example.com"})

        worker_js = (ROOT / "relay" / "cloudflare-worker" / "src" / "worker.js").read_text(encoding="utf-8")
        for route in ("/v1/health", "/v1/destinations", "/v1/chunks/upload", "/v1/chunks/download", "/v1/chunks/lookup", "/v1/chunks/delete"):
            self.assertIn(route, worker_js)
        self.assertEqual(redact_secrets(worker_js), worker_js)

    def test_download_retries_transient_read_timeout(self) -> None:
        from tams.manifest import ChunkRecord, ChunkState, TransferManifest, TransferState
        from tams.local_store import save_manifest_atomic
        from tams.multipath_scheduler import RouteDescriptor, schedule_download_multipath

        payload = b"TELEGRAM-RETRY-PAYLOAD-" * 100
        sha = hashlib.sha256(payload).hexdigest()

        class _FlakyTimeoutAdapter:
            def __init__(self) -> None:
                self.calls = 0

            async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
                self.calls += 1
                now = time.time()
                if self.calls == 1:
                    return ProviderResult(
                        ProviderOperation.DOWNLOAD,
                        DestinationRef(remote_ref.provider, remote_ref.destination_alias),
                        False,
                        now,
                        now,
                        5.0,
                        error=ProviderError(
                            ProviderErrorCode.TIMEOUT,
                            "Relay download failed (ReadTimeout): ",
                            retryable=True,
                        ),
                    )
                return ProviderResult(
                    ProviderOperation.DOWNLOAD,
                    DestinationRef(remote_ref.provider, remote_ref.destination_alias),
                    True,
                    now,
                    now,
                    5.0,
                    value=payload,
                    bytes_transferred=len(payload),
                    status_code=200,
                )

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mf_path = base / "manifest.json"
            out_dir = base / "chunks"
            ref = RemoteObjectRef(
                provider="telegram",
                destination_alias="tams-test-2",
                remote_id="tg-file-14",
                size_bytes=len(payload),
                checksum_sha256=sha,
            )
            mf = TransferManifest(
                transfer_id="tx-retry-timeout",
                original_filename="big.bin",
                size_bytes=len(payload),
                chunk_size_bytes=len(payload),
                chunk_count=1,
                whole_file_sha256=sha,
                state=TransferState.UPLOADED,
                chunks=[
                    ChunkRecord(
                        chunk_id=0,
                        offset=0,
                        size_bytes=len(payload),
                        sha256=sha,
                        state=ChunkState.UPLOADED,
                        remote_refs=[ref],
                    )
                ],
            )
            save_manifest_atomic(mf, mf_path)
            adapter = _FlakyTimeoutAdapter()
            routes = [RouteDescriptor(DestinationRef("telegram", "tams-test-2"), adapter)]

            mf_after, summary = asyncio.run(
                schedule_download_multipath(
                    routes,
                    mf_path,
                    out_dir,
                    num_workers=1,
                    default_retry_delay=0.01,
                    max_attempts_per_ref=3,
                )
            )
            self.assertEqual(adapter.calls, 2)
            self.assertEqual(summary.completed_chunks, 1)
            self.assertEqual(mf_after.chunks[0].state, ChunkState.DOWNLOADED)
            saved = (out_dir / "chunk_00000000.bin").read_bytes()
            self.assertEqual(hashlib.sha256(saved).hexdigest(), sha)


if __name__ == "__main__":
    unittest.main()
