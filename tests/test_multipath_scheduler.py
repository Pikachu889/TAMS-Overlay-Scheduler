"""Deterministic mock tests for Phase 5 multi-provider TAMS & RR scheduling."""

from __future__ import annotations

import asyncio
import hashlib
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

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
    verify_reassembled_file,
)
from tams.manifest import TransferState
from tams.multipath_scheduler import (
    RouteDescriptor,
    schedule_download_multipath,
    schedule_upload_multipath,
)


class FakeProviderAdapter:
    """In-memory programmable adapter for deterministic scheduling tests."""

    def __init__(
        self,
        provider: str,
        *,
        max_chunk_bytes: int | None = None,
        behavior: dict[str, str] | None = None,
        retry_after_s: float = 0.25,
    ) -> None:
        self.provider = provider
        self.max_chunk_bytes = max_chunk_bytes
        self.behavior = dict(behavior or {})
        self.retry_after_s = retry_after_s
        self.store: dict[str, bytes] = {}
        self.upload_calls: list[tuple[str, int]] = []
        self.hit_counts: dict[str, int] = {}

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=False,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self.max_chunk_bytes,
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
        now = time.time()
        alias = destination.alias
        self.upload_calls.append((alias, chunk_id))
        hits = self.hit_counts.get(alias, 0) + 1
        self.hit_counts[alias] = hits

        mode = self.behavior.get(alias, "ok")
        if mode == "auth_error":
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, now, now, 1.0,
                status_code=403,
                error=ProviderError(ProviderErrorCode.AUTH_ERROR, "Forbidden", retryable=False, status_code=403),
            )
        if mode == "429_per_dest" and hits <= 2:
            rl = RateLimitInfo(limit=5, remaining=0, retry_after=self.retry_after_s, scope=RateLimitScope.PER_DESTINATION)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, now, now, 1.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "429 dest", retryable=True, status_code=429, rate_limit=rl),
            )
        if mode == "429_global" and hits == 1:
            rl = RateLimitInfo(limit=5, remaining=0, retry_after=self.retry_after_s, scope=RateLimitScope.GLOBAL)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, now, now, 1.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "429 global", retryable=True, status_code=429, rate_limit=rl),
            )
        if mode == "timeout_once" and hits == 1:
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, now, now, 1.0,
                error=ProviderError(ProviderErrorCode.TIMEOUT, "timeout", retryable=True),
            )
        if mode == "bad_response_once" and hits == 1:
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, now, now, 1.0,
                error=ProviderError(ProviderErrorCode.BAD_RESPONSE, "malformed", retryable=False),
            )

        rid = f"{self.provider}-{alias}-c{chunk_id}"
        self.store[rid] = data
        rl_ok = RateLimitInfo(limit=10, remaining=9, scope=RateLimitScope.PER_DESTINATION)
        ref = RemoteObjectRef(
            provider=self.provider,
            destination_alias=alias,
            remote_id=rid,
            size_bytes=len(data),
            checksum_sha256=hashlib.sha256(data).hexdigest(),
        )
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, now, now, 1.0,
            value=ref, bytes_transferred=len(data), status_code=200, rate_limit=rl_ok,
        )

    async def lookup(self, destination: DestinationRef, remote_id: str) -> ProviderResult[RemoteObjectRef]:
        raise NotImplementedError

    async def list_objects(self, destination: DestinationRef, *, limit: int = 100, cursor: str | None = None):
        raise NotImplementedError

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        now = time.time()
        dest = DestinationRef(self.provider, remote_ref.destination_alias)
        if self.behavior.get(remote_ref.destination_alias) == "down":
            return ProviderResult(
                ProviderOperation.DOWNLOAD, dest, False, now, now, 1.0,
                error=ProviderError(ProviderErrorCode.NETWORK_ERROR, "destination outage", retryable=True),
            )
        blob = self.store.get(remote_ref.remote_id)
        if blob is None:
            return ProviderResult(
                ProviderOperation.DOWNLOAD, dest, False, now, now, 1.0,
                status_code=404,
                error=ProviderError(ProviderErrorCode.NOT_FOUND, "missing", retryable=False, status_code=404),
            )
        return ProviderResult(
            ProviderOperation.DOWNLOAD, dest, True, now, now, 1.0,
            value=blob, bytes_transferred=len(blob), status_code=200,
        )

    async def delete(self, remote_ref: RemoteObjectRef) -> ProviderResult[bool]:
        self.store.pop(remote_ref.remote_id, None)
        now = time.time()
        dest = DestinationRef(self.provider, remote_ref.destination_alias)
        return ProviderResult(ProviderOperation.DELETE, dest, True, now, now, 1.0, value=True, status_code=204)


def _make_six_routes(discord: FakeProviderAdapter, telegram: FakeProviderAdapter) -> list[RouteDescriptor]:
    return [
        RouteDescriptor(DestinationRef("discord", f"tams-test-{i}"), discord) for i in (1, 2, 3)
    ] + [
        RouteDescriptor(DestinationRef("telegram", f"tams-test-{i}"), telegram) for i in (1, 2, 3)
    ]


class TestMultipathScheduler(unittest.IsolatedAsyncioTestCase):
    async def test_multi_provider_striping_and_verified_roundtrip(self) -> None:
        discord = FakeProviderAdapter("discord", max_chunk_bytes=8 * 1024 * 1024)
        telegram = FakeProviderAdapter("telegram", max_chunk_bytes=15 * 1024 * 1024)
        routes = _make_six_routes(discord, telegram)
        payload = bytes((i * 23) % 256 for i in range(60_000))

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "big.bin"
            chunks_dir = base / "chunks"
            dl_dir = base / "dl"
            mf = base / "manifest.json"
            out = base / "restored.bin"
            src.write_bytes(payload)

            split_file_streaming(src, chunks_dir, mf, 5000)  # 12 chunks
            _, up_sum = await schedule_upload_multipath(routes, mf, chunks_dir, policy="tams", num_workers=6)
            self.assertEqual(up_sum.completed_chunks, 12)
            self.assertEqual(up_sum.bytes_uploaded, len(payload))
            self.assertEqual(set(up_sum.per_provider_chunks.keys()), {"discord", "telegram"})
            self.assertEqual(len(up_sum.per_destination_chunks), 6)

            _, dl_sum = await schedule_download_multipath(routes, mf, dl_dir, num_workers=6)
            self.assertEqual(dl_sum.bytes_downloaded, len(payload))
            self.assertEqual(dl_sum.bytes_verified, len(payload))

            done = reassemble_file_streaming(mf, dl_dir, out)
            self.assertEqual(done.state, TransferState.VERIFIED)
            self.assertTrue(verify_reassembled_file(done, out))

    async def test_tams_reroutes_faster_than_rr_under_429(self) -> None:
        payload = bytes((i * 7) % 256 for i in range(30_000))

        async def run_one(policy: str):
            d = FakeProviderAdapter("discord", behavior={"tams-test-1": "429_per_dest"}, retry_after_s=0.18)
            t = FakeProviderAdapter("telegram")
            routes = [
                RouteDescriptor(DestinationRef("discord", "tams-test-1"), d),
                RouteDescriptor(DestinationRef("telegram", "tams-test-1"), t),
            ]
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                src = base / "s.bin"
                cdir = base / "c"
                mf = base / "m.json"
                src.write_bytes(payload)
                split_file_streaming(src, cdir, mf, 5000)
                _, summary = await schedule_upload_multipath(routes, mf, cdir, policy=policy, num_workers=2)
                return summary

        rr_sum = await run_one("rr")
        tams_sum = await run_one("tams")
        self.assertEqual(rr_sum.completed_chunks, 6)
        self.assertEqual(tams_sum.completed_chunks, 6)
        self.assertGreaterEqual(tams_sum.rerouted_chunks, 1)
        self.assertLess(tams_sum.elapsed_seconds, rr_sum.elapsed_seconds)

    async def test_global_429_and_error_recovery_scenarios(self) -> None:
        discord = FakeProviderAdapter(
            "discord",
            behavior={
                "tams-test-1": "auth_error",
                "tams-test-2": "timeout_once",
                "tams-test-3": "bad_response_once",
            },
        )
        telegram = FakeProviderAdapter(
            "telegram",
            behavior={"tams-test-1": "429_global"},
            retry_after_s=0.05,
        )
        routes = _make_six_routes(discord, telegram)
        payload = bytes((i * 11) % 256 for i in range(40_000))

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "s.bin"
            cdir = base / "c"
            mf = base / "m.json"
            src.write_bytes(payload)
            split_file_streaming(src, cdir, mf, 5000)

            _, up_sum = await schedule_upload_multipath(routes, mf, cdir, policy="tams", num_workers=4)
            self.assertEqual(up_sum.completed_chunks, 8)
            self.assertNotIn("discord:tams-test-1", up_sum.per_destination_chunks)
            self.assertGreaterEqual(up_sum.rate_limited_attempts, 1)

    async def test_resume_mid_stream_and_outage_failover(self) -> None:
        discord = FakeProviderAdapter("discord")
        telegram = FakeProviderAdapter("telegram")
        routes = [
            RouteDescriptor(DestinationRef("discord", "tams-test-1"), discord),
            RouteDescriptor(DestinationRef("telegram", "tams-test-1"), telegram),
        ]
        payload = bytes((i * 41) % 256 for i in range(20_000))

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "s.bin"
            cdir = base / "c"
            dldir = base / "dl"
            mf = base / "m.json"
            out = base / "out.bin"
            src.write_bytes(payload)
            split_file_streaming(src, cdir, mf, 5000)  # 4 chunks

            # Replication factor 2 -> 8 remote writes; interrupt after 3 writes
            m_part, _ = await schedule_upload_multipath(
                routes, mf, cdir, replication_factor=2, max_chunks=3, num_workers=1
            )
            self.assertEqual(m_part.state, TransferState.INTERRUPTED)
            calls_before = len(discord.upload_calls) + len(telegram.upload_calls)
            self.assertEqual(calls_before, 3)

            # Resume -> completes only the remaining 5 writes
            m_full, _ = await schedule_upload_multipath(
                routes, mf, cdir, replication_factor=2, num_workers=2
            )
            self.assertEqual(m_full.state, TransferState.UPLOADED)
            self.assertEqual(len(discord.upload_calls) + len(telegram.upload_calls), 8)

            # Simulate complete outage on Discord tams-test-1 during retrieval!
            discord.behavior["tams-test-1"] = "down"
            _, dl_sum = await schedule_download_multipath(routes, mf, dldir, num_workers=2)
            self.assertEqual(dl_sum.completed_chunks, 4)
            self.assertEqual(dl_sum.bytes_verified, len(payload))
            self.assertGreaterEqual(dl_sum.rerouted_chunks, 1)

            done = reassemble_file_streaming(mf, dldir, out)
            self.assertEqual(done.state, TransferState.VERIFIED)
            self.assertTrue(verify_reassembled_file(done, out))

    async def test_capability_filtering_respects_max_chunk_bytes(self) -> None:
        small_cap = FakeProviderAdapter("discord", max_chunk_bytes=1000)
        large_cap = FakeProviderAdapter("telegram", max_chunk_bytes=10_000)
        routes = [
            RouteDescriptor(DestinationRef("discord", "tams-test-1"), small_cap),
            RouteDescriptor(DestinationRef("telegram", "tams-test-1"), large_cap),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "s.bin"
            cdir = base / "c"
            mf = base / "m.json"
            src.write_bytes(b"Z" * 4000)
            split_file_streaming(src, cdir, mf, 2000)

            _, up_sum = await schedule_upload_multipath(routes, mf, cdir, policy="tams", num_workers=2)
            self.assertEqual(up_sum.per_provider_chunks, {"telegram": 2})
            self.assertEqual(small_cap.upload_calls, [])


if __name__ == "__main__":
    unittest.main()
