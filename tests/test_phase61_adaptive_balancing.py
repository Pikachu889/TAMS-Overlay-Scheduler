"""Phase 61 tests: EMA smoothing, reliability scoring, stale exploration, and balancing."""

from __future__ import annotations

import asyncio
import hashlib
import math
import random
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
    compute_reliability_score,
    update_ema,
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


class _SimAdapter:
    def __init__(
        self,
        provider: str,
        *,
        delay_by_alias: dict[str, float] | None = None,
        max_chunk_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self.provider = provider
        self._delay_by_alias = dict(delay_by_alias or {})
        self._max_chunk_bytes = max_chunk_bytes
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
        delay = self._delay_by_alias.get(destination.alias, 0.004)
        await asyncio.sleep(delay)
        rid = f"{self.provider}-{destination.alias}-c{chunk_id}"
        self.store[rid] = data
        t1 = time.time()
        rl = RateLimitInfo(limit=10, remaining=9, reset_after=1.0, scope=RateLimitScope.PER_DESTINATION)
        ref = RemoteObjectRef(
            provider=self.provider,
            destination_alias=destination.alias,
            remote_id=rid,
            size_bytes=len(data),
            checksum_sha256=hashlib.sha256(data).hexdigest(),
        )
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, t0, t1, delay * 1000.0,
            value=ref, bytes_transferred=len(data), status_code=200, rate_limit=rl,
        )

    async def lookup(self, destination: DestinationRef, remote_id: str):
        raise NotImplementedError

    async def list_objects(self, destination: DestinationRef, *, limit: int = 100, cursor: str | None = None):
        raise NotImplementedError

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        t0 = time.time()
        dest = DestinationRef(self.provider, remote_ref.destination_alias)
        data = self.store.get(remote_ref.remote_id)
        if data is None:
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, t0, time.time(), 1.0, status_code=404)
        return ProviderResult(
            ProviderOperation.DOWNLOAD, dest, True, t0, time.time(), 1.0,
            value=data, bytes_transferred=len(data), status_code=200,
        )

    async def delete(self, remote_ref: RemoteObjectRef):
        self.store.pop(remote_ref.remote_id, None)
        now = time.time()
        return ProviderResult(
            ProviderOperation.DELETE,
            DestinationRef(self.provider, remote_ref.destination_alias),
            True, now, now, 0.1, value=True, status_code=204,
        )


def _ok(dest: DestinationRef, size_bytes: int, latency_ms: float) -> ProviderResult[object]:
    now = time.time()
    return ProviderResult(
        ProviderOperation.UPLOAD, dest, True, now, now, latency_ms,
        value=object(), bytes_transferred=size_bytes, status_code=200,
    )


def _fail_429(dest: DestinationRef, retry_after: float = 0.2) -> ProviderResult[object]:
    now = time.time()
    rl = RateLimitInfo(limit=5, remaining=0, retry_after=retry_after, scope=RateLimitScope.PER_DESTINATION)
    return ProviderResult(
        ProviderOperation.UPLOAD, dest, False, now, now, 5.0,
        status_code=429, rate_limit=rl,
        error=ProviderError(ProviderErrorCode.RATE_LIMITED, "429", True, 429, rl),
    )


class TestPhase61AdaptiveBalancing(unittest.IsolatedAsyncioTestCase):
    def test_ema_and_reliability_math_and_validation(self) -> None:
        self.assertAlmostEqual(update_ema(None, 10.0, 0.25), 10.0, places=9)
        self.assertAlmostEqual(update_ema(10.0, 20.0, 0.25), 12.5, places=9)
        self.assertAlmostEqual(compute_reliability_score(2.0, 0.5, reliability_lambda=1.5), 3.5, places=9)
        # F_i bounded strictly to [0, 1]
        self.assertAlmostEqual(compute_reliability_score(2.0, -5.0, reliability_lambda=1.5), 2.0, places=9)
        self.assertAlmostEqual(compute_reliability_score(2.0, 9.0, reliability_lambda=1.5), 5.0, places=9)

        with self.assertRaises(ValueError):
            update_ema(1.0, 2.0, 0.0)
        with self.assertRaises(ValueError):
            CompletionTimeConfig(ema_alpha=0.0)
        with self.assertRaises(ValueError):
            CompletionTimeConfig(reliability_lambda=-0.1)
        with self.assertRaises(ValueError):
            CompletionTimeConfig(exploration_prob=1.2)

    async def test_ema_smoothing_and_reliability_deprioritizes_flaky_route(self) -> None:
        clock = _FakeClock(100.0)
        adapter = _SimAdapter("mock")
        routes = [
            RouteDescriptor(DestinationRef("mock", "flaky"), adapter),
            RouteDescriptor(DestinationRef("mock", "steady"), adapter),
        ]
        cfg = CompletionTimeConfig.for_policy("tams_reliability")
        pool = CompletionTimePool(routes, config=cfg, clock=clock)

        s_flaky, s_steady = pool.states
        # Warm both routes identically (100 ms for 1 MB)
        await pool.record_outcome(s_flaky, _ok(s_flaky.route.destination, 1_000_000, 100.0), chunk_bytes=1_000_000)
        await pool.record_outcome(s_steady, _ok(s_steady.route.destination, 1_000_000, 100.0), chunk_bytes=1_000_000)
        bw_before = s_flaky.observed_throughput_bps
        assert bw_before is not None

        # Single noisy spike (1000 ms) is smoothed rather than dropping throughput 10x immediately
        await pool.record_outcome(s_flaky, _ok(s_flaky.route.destination, 1_000_000, 1000.0), chunk_bytes=1_000_000)
        assert s_flaky.observed_throughput_bps is not None
        self.assertGreater(s_flaky.observed_throughput_bps, bw_before * 0.5)
        self.assertLess(s_flaky.observed_throughput_bps, bw_before)

        # Repeated failures push F_i upward (strictly <= 1.0) and R_flaky > R_steady
        for _ in range(50):
            await pool.record_outcome(s_flaky, _fail_429(s_flaky.route.destination, 0.1), chunk_bytes=1_000_000)
            self.assertGreaterEqual(s_flaky.failure_rate_ema, 0.0)
            self.assertLessEqual(s_flaky.failure_rate_ema, 1.0)

        clock.advance(1.0)  # cooldown expired so both eligible
        sc_flaky = pool.score_route(s_flaky, 1_000_000)
        sc_steady = pool.score_route(s_steady, 1_000_000)
        self.assertGreater(sc_flaky.reliability_score, sc_steady.reliability_score)

        picked, _, _ = await pool.acquire_route(1_000_000)
        assert picked is not None
        self.assertEqual(picked.route.route_key, "mock:steady")
        await pool.record_outcome(picked, _ok(picked.route.destination, 1_000_000, 100.0), chunk_bytes=1_000_000)

        # Zero-byte observation updates latency without corrupting throughput EMA
        bw_pre_zero = s_steady.observed_throughput_bps
        await pool.record_outcome(s_steady, _ok(s_steady.route.destination, 0, 50.0), chunk_bytes=0)
        self.assertEqual(s_steady.observed_throughput_bps, bw_pre_zero)
        self.assertTrue(math.isfinite(s_steady.observed_latency_s or 0.0))

        # Healing: consecutive successes bring F_i smoothly back down
        f_peak = s_flaky.failure_rate_ema
        for _ in range(10):
            await pool.record_outcome(s_flaky, _ok(s_flaky.route.destination, 1_000_000, 100.0), chunk_bytes=1_000_000)
        self.assertLess(s_flaky.failure_rate_ema, f_peak * 0.15)

    async def test_stale_route_exploration_respects_cooldowns_and_probability(self) -> None:
        clock = _FakeClock(100.0)
        adapter = _SimAdapter("mock")
        routes = [
            RouteDescriptor(DestinationRef("mock", "fast"), adapter),
            RouteDescriptor(DestinationRef("mock", "stale_slow"), adapter),
        ]
        cfg = CompletionTimeConfig(
            use_ema=True,
            ema_alpha=0.25,
            use_reliability=True,
            reliability_lambda=1.5,
            stale_after_s=10.0,
            exploration_prob=0.05,
        )
        pool = CompletionTimePool(routes, config=cfg, clock=clock, rng=random.Random(6101))
        s_fast, s_slow = pool.states

        await pool.record_outcome(s_fast, _ok(s_fast.route.destination, 1_000_000, 50.0), chunk_bytes=1_000_000)
        await pool.record_outcome(s_slow, _ok(s_slow.route.destination, 1_000_000, 500.0), chunk_bytes=1_000_000)

        # Advance time so s_slow becomes stale while s_fast stays fresh
        clock.advance(12.0)
        await pool.record_outcome(s_fast, _ok(s_fast.route.destination, 1_000_000, 50.0), chunk_bytes=1_000_000)

        # Dormant stale route (W_i > 0) must NEVER be explored
        s_slow.dormant_until_mono = clock() + 5.0
        for _ in range(50):
            p, _, _ = await pool.acquire_route(1_000_000)
            assert p is not None
            self.assertEqual(p.route.route_key, "mock:fast")
            p.in_flight = 0
            p.in_flight_bytes = 0
            p.busy_since_mono = None
        self.assertEqual(pool.exploration_dispatches, 0)

        # Once eligible, stale route is explored ~5% of the time
        s_slow.dormant_until_mono = 0.0
        for _ in range(400):
            p, _, _ = await pool.acquire_route(1_000_000)
            assert p is not None
            p.in_flight = 0
            p.in_flight_bytes = 0
            p.busy_since_mono = None
        self.assertGreater(pool.exploration_dispatches, 5)
        self.assertLess(pool.exploration_dispatches, 60)

    async def test_heterogeneous_balancing_and_all_ablation_policies_verify_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "ablation.bin"
            payload = bytes((i * 31) % 256 for i in range(10 * 32 * 1024))
            src.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()
            cdir = base / "chunks"

            for policy in (
                "rr",
                "tams_original",
                "tams_completion",
                "tams_ema",
                "tams_reliability",
                "tams_adaptive",
                "tams",
            ):
                mf = base / f"mf_{policy}.json"
                dldir = base / f"dl_{policy}"
                out = base / f"out_{policy}.bin"
                split_file_streaming(src, cdir, mf, 32 * 1024)
                adapter = _SimAdapter("mock", delay_by_alias={"fast": 0.004, "slow": 0.045})
                routes = [
                    RouteDescriptor(DestinationRef("mock", "fast"), adapter),
                    RouteDescriptor(DestinationRef("mock", "slow"), adapter),
                ]
                _, up_sum = await schedule_upload_multipath(routes, mf, cdir, policy=policy, num_workers=2)
                self.assertEqual(up_sum.policy, policy)
                if policy == "tams_adaptive":
                    # Must NOT force equal 50/50 split on heterogeneous routes
                    self.assertGreater(
                        up_sum.per_destination_chunks.get("mock:fast", 0),
                        up_sum.per_destination_chunks.get("mock:slow", 0),
                    )
                await schedule_download_multipath(routes, mf, dldir, num_workers=2)
                done = reassemble_file_streaming(mf, dldir, out)
                self.assertTrue(verify_reassembled_file(done, out), msg=f"failed for {policy}")
                self.assertEqual(done.state, TransferState.VERIFIED)
                self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), expected_sha)


if __name__ == "__main__":
    unittest.main()
