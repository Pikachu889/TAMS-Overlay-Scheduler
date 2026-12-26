"""Phase 60 tests: custom completion-time scheduling E_i = L_i + C / max(B_i, eps) + Q_i + W_i."""

from __future__ import annotations

import asyncio
import hashlib
import math
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.completion_scheduler import (
    CompletionTimeConfig,
    CompletionTimePool,
    compute_completion_time,
    decompose_transfer_observation,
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
    verify_reassembled_file,
)
from tams.manifest import TransferState
from tams.multipath_scheduler import (
    RouteDescriptor,
    schedule_download_multipath,
    schedule_upload_multipath,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, delta: float) -> None:
        self.t += delta


class _LatencyAdapter:
    def __init__(
        self,
        provider: str,
        *,
        delay_by_alias: dict[str, float] | None = None,
        emits_quota_headers: bool = True,
        max_chunk_bytes: int = 8 * 1024 * 1024,
        rate_limit_once_aliases: set[str] | None = None,
        retry_after_s: float = 0.2,
    ) -> None:
        self.provider = provider
        self._delay_by_alias = dict(delay_by_alias or {})
        self._emits_quota_headers = emits_quota_headers
        self._max_chunk_bytes = max_chunk_bytes
        self._rl_once = set(rate_limit_once_aliases or ())
        self._rl_seen: set[str] = set()
        self._retry_after_s = retry_after_s
        self.store: dict[str, bytes] = {}

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=False,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self._max_chunk_bytes,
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
        t0 = time.time()
        alias = destination.alias
        if alias in self._rl_once and alias not in self._rl_seen:
            self._rl_seen.add(alias)
            rl = RateLimitInfo(limit=5, remaining=0, retry_after=self._retry_after_s, scope=RateLimitScope.PER_DESTINATION)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, t0, time.time(), 1.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "429", True, 429, rl),
            )
        delay = self._delay_by_alias.get(alias, 0.01)
        await asyncio.sleep(delay)
        rid = f"{self.provider}-{alias}-c{chunk_id}"
        self.store[rid] = data
        t1 = time.time()
        rl_ok = (
            RateLimitInfo(limit=10, remaining=9, reset_after=1.0, scope=RateLimitScope.PER_DESTINATION)
            if self._emits_quota_headers
            else None
        )
        ref = RemoteObjectRef(
            provider=self.provider,
            destination_alias=alias,
            remote_id=rid,
            size_bytes=len(data),
            checksum_sha256=hashlib.sha256(data).hexdigest(),
        )
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, t0, t1, delay * 1000.0,
            value=ref, bytes_transferred=len(data), status_code=200, rate_limit=rl_ok,
        )

    async def lookup(self, destination: DestinationRef, remote_id: str):
        raise NotImplementedError

    async def list_objects(self, destination: DestinationRef, *, limit: int = 100, cursor: str | None = None):
        raise NotImplementedError

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        t0 = time.time()
        dest = DestinationRef(self.provider, remote_ref.destination_alias)
        blob = self.store.get(remote_ref.remote_id)
        if blob is None:
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, t0, time.time(), 1.0, status_code=404)
        return ProviderResult(
            ProviderOperation.DOWNLOAD, dest, True, t0, time.time(), 1.0,
            value=blob, bytes_transferred=len(blob), status_code=200,
        )

    async def delete(self, remote_ref: RemoteObjectRef):
        self.store.pop(remote_ref.remote_id, None)
        now = time.time()
        return ProviderResult(
            ProviderOperation.DELETE,
            DestinationRef(self.provider, remote_ref.destination_alias),
            True, now, now, 0.1, value=True, status_code=204,
        )


def _ok_res(dest: DestinationRef, size_bytes: int, latency_ms: float) -> ProviderResult[object]:
    now = time.time()
    return ProviderResult(
        ProviderOperation.UPLOAD, dest, True, now, now, latency_ms,
        value=object(), bytes_transferred=size_bytes, status_code=200,
    )


class TestPhase60CompletionScheduler(unittest.IsolatedAsyncioTestCase):
    def test_formula_epsilon_and_config_validation(self) -> None:
        e = compute_completion_time(
            latency_s=0.02,
            chunk_size_bytes=1_000_000,
            throughput_bps=5_000_000.0,
            queued_work_s=0.10,
            wait_s=0.30,
            epsilon_bps=1.0,
        )
        self.assertAlmostEqual(e, 0.02 + 0.20 + 0.10 + 0.30, places=9)

        # Zero throughput guarded by epsilon (no ZeroDivisionError)
        e_zero_bw = compute_completion_time(0.01, 100, 0.0, 0.0, 0.0, epsilon_bps=2.0)
        self.assertAlmostEqual(e_zero_bw, 0.01 + 50.0, places=9)

        with self.assertRaises(ValueError):
            compute_completion_time(0.0, 100, 10.0, 0.0, 0.0, epsilon_bps=0.0)
        with self.assertRaises(ValueError):
            CompletionTimeConfig(stale_decay_weight=1.5)
        with self.assertRaises(ValueError):
            CompletionTimeConfig(latency_overhead_fraction=0.8)

    def test_decompose_zero_double_counting_and_linear_recovery(self) -> None:
        # Single-size observation preserves L_obs + C / B_obs == duration_s
        lat1, bw1 = decompose_transfer_observation(0.200, 1_000_000)
        assert bw1 is not None
        self.assertAlmostEqual(lat1 + (1_000_000 / bw1), 0.200, places=9)

        # Two distinct chunk sizes from true L=0.05s, B=10_000_000 B/s
        t1 = 0.05 + 1_000_000 / 10_000_000.0  # 0.15s
        t2 = 0.05 + 3_000_000 / 10_000_000.0  # 0.35s
        lat2, bw2 = decompose_transfer_observation(
            t2, 3_000_000, prev_size_bytes=1_000_000, prev_duration_s=t1
        )
        assert bw2 is not None
        self.assertAlmostEqual(lat2, 0.05, places=9)
        self.assertAlmostEqual(bw2, 10_000_000.0, places=3)

        # Zero-byte observation updates latency without inventing throughput
        lat0, bw0 = decompose_transfer_observation(0.04, 0)
        self.assertAlmostEqual(lat0, 0.04, places=9)
        self.assertIsNone(bw0)

    async def test_cold_start_stale_decay_inflight_and_wait_dedup(self) -> None:
        clock = _FakeClock(100.0)
        adapter = _LatencyAdapter("mock")
        r_fast = RouteDescriptor(DestinationRef("mock", "fast"), adapter)
        r_slow = RouteDescriptor(DestinationRef("mock", "slow"), adapter)
        cfg = CompletionTimeConfig(
            default_latency_s=0.05,
            default_throughput_bps=2_000_000.0,
            stale_after_s=10.0,
            stale_decay_weight=0.5,
        )
        pool = CompletionTimePool([r_fast, r_slow], config=cfg, clock=clock)

        # Cold-start probes both routes once before concentrating traffic
        s1, w1, ok1 = await pool.acquire_route(1_000_000)
        s2, w2, ok2 = await pool.acquire_route(1_000_000)
        self.assertTrue(ok1 and ok2 and w1 == 0.0 and w2 == 0.0)
        assert s1 is not None and s2 is not None
        self.assertNotEqual(s1.route.route_key, s2.route.route_key)

        # Record fast = 0.1s for 1 MB (~10 MB/s), slow = 1.0s for 1 MB (~1 MB/s)
        await pool.record_outcome(s1, _ok_res(s1.route.destination, 1_000_000, 100.0), chunk_bytes=1_000_000)
        await pool.record_outcome(s2, _ok_res(s2.route.destination, 1_000_000, 1000.0), chunk_bytes=1_000_000)

        # Idle: picks fast route
        pick1, _, _ = await pool.acquire_route(1_000_000)
        assert pick1 is not None
        self.assertEqual(pick1.route.route_key, "mock:fast")

        # Put huge in-flight load on fast so Q_fast exceeds E_slow -> concurrent pick routes to slow
        pick1.in_flight_bytes = 20_000_000  # ~2.0s queued work on fast
        pick2, _, _ = await pool.acquire_route(1_000_000)
        assert pick2 is not None
        self.assertEqual(pick2.route.route_key, "mock:slow")
        # Return borrowed state cleanly
        pick1.in_flight_bytes = 1_000_000
        await pool.record_outcome(pick1, _ok_res(pick1.route.destination, 1_000_000, 100.0), chunk_bytes=1_000_000)
        await pool.record_outcome(pick2, _ok_res(pick2.route.destination, 1_000_000, 1000.0), chunk_bytes=1_000_000)

        # No double-counting between Q_i and W_i: Q_i + W_i == max(raw_queue_s, W_i)
        s_fast = pool.states[0]
        s_fast.in_flight = 1
        s_fast.in_flight_bytes = 5_000_000
        s_fast.busy_since_mono = clock()
        sc_no_wait = pool.score_route(s_fast, 1_000_000)
        raw_q = sc_no_wait.queued_work_s
        self.assertGreater(raw_q, 0.2)

        s_fast.dormant_until_mono = clock() + 0.10  # W_i < raw_Q
        sc_partial_wait = pool.score_route(s_fast, 1_000_000)
        self.assertAlmostEqual(
            sc_partial_wait.queued_work_s + sc_partial_wait.wait_s,
            max(raw_q, 0.10),
            places=6,
        )

        # Advancing clock reduces remaining Q_i linearly
        s_fast.dormant_until_mono = 0.0
        clock.advance(0.10)
        sc_later = pool.score_route(s_fast, 1_000_000)
        self.assertAlmostEqual(sc_later.queued_work_s, max(0.0, raw_q - 0.10), places=6)

        # After stale_after_s, observations become stale and decay toward peer/default prior
        s_fast.in_flight = 0
        s_fast.in_flight_bytes = 0
        s_fast.busy_since_mono = None
        fresh_score = pool.score_route(s_fast, 1_000_000)
        self.assertFalse(fresh_score.is_stale)
        clock.advance(15.0)
        stale_score = pool.score_route(s_fast, 1_000_000)
        self.assertTrue(stale_score.is_stale)
        self.assertGreater(stale_score.predicted_completion_s, fresh_score.predicted_completion_s)
        self.assertTrue(math.isfinite(stale_score.predicted_completion_s))

    async def test_headerless_fast_r2_beats_slow_discord_and_verifies_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "asym.bin"
            payload = bytes((i * 23) % 256 for i in range(12 * 32 * 1024))
            src.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()

            def build_routes():
                d = _LatencyAdapter(
                    "discord",
                    delay_by_alias={"tams-test-1": 0.075, "tams-test-2": 0.075},
                    emits_quota_headers=True,
                )
                r2 = _LatencyAdapter(
                    "r2",
                    delay_by_alias={"tams-r2-1": 0.008},
                    emits_quota_headers=False,
                )
                return [
                    RouteDescriptor(DestinationRef("discord", "tams-test-1"), d),
                    RouteDescriptor(DestinationRef("discord", "tams-test-2"), d),
                    RouteDescriptor(DestinationRef("r2", "tams-r2-1"), r2),
                ]

            cdir = base / "chunks"
            mf_orig = base / "mf_orig.json"
            mf_comp = base / "mf_comp.json"
            dldir = base / "dl"
            out = base / "verified.bin"

            split_file_streaming(src, cdir, mf_orig, 32 * 1024)
            split_file_streaming(src, cdir, mf_comp, 32 * 1024)

            _, sum_orig = await schedule_upload_multipath(
                build_routes(), mf_orig, cdir, policy="tams_original", num_workers=3
            )
            routes_comp = build_routes()
            _, sum_comp = await schedule_upload_multipath(
                routes_comp, mf_comp, cdir, policy="tams_completion", num_workers=3
            )

            self.assertEqual(sum_orig.policy, "tams_original")
            self.assertEqual(sum_comp.policy, "tams_completion")
            # Completion-time routes majority to fast headerless R2 and finishes faster than original
            self.assertGreater(
                sum_comp.per_destination_chunks.get("r2:tams-r2-1", 0),
                sum_orig.per_destination_chunks.get("r2:tams-r2-1", 0),
            )
            self.assertGreaterEqual(sum_comp.per_destination_chunks.get("r2:tams-r2-1", 0), 7)
            self.assertLess(sum_comp.elapsed_seconds, sum_orig.elapsed_seconds)

            # Byte-for-byte SHA-256 verification
            await schedule_download_multipath(routes_comp, mf_comp, dldir, num_workers=3)
            done = reassemble_file_streaming(mf_comp, dldir, out)
            self.assertTrue(verify_reassembled_file(done, out))
            self.assertEqual(done.state, TransferState.VERIFIED)
            self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), expected_sha)


if __name__ == "__main__":
    unittest.main()
