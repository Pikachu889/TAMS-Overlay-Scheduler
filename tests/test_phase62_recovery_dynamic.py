"""Phase 62 tests: recovery ramp, failure classification, reassignment, and telemetry."""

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

from tams.completion_scheduler import (
    CompletionTimeConfig,
    CompletionTimePool,
    classify_failure,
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
    def __init__(self, start: float = 50.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, delta: float) -> None:
        self.t += delta


class _ProgrammableAdapter:
    def __init__(
        self,
        provider: str,
        *,
        alias_actions: dict[str, list[str]] | None = None,
        duplicate_ref_once: bool = False,
        retry_after_s: float = 0.05,
        scope: RateLimitScope = RateLimitScope.PER_DESTINATION,
        emits_headers: bool = True,
    ) -> None:
        self.provider = provider
        self._actions = {k: list(v) for k, v in (alias_actions or {}).items()}
        self._duplicate_ref_once = duplicate_ref_once
        self._dup_used = False
        self._last_ref: RemoteObjectRef | None = None
        self._retry_after_s = retry_after_s
        self._scope = scope
        self._emits_headers = emits_headers
        self.store: dict[str, bytes] = {}
        self.calls: list[tuple[str, int]] = []

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=(self.provider in ("r2", "seaweedfs")),
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=8 * 1024 * 1024,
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
        self.calls.append((alias, chunk_id))
        queue = self._actions.get(alias)
        action = queue.pop(0) if queue else "ok"

        if action == "raise":
            raise RuntimeError("simulated transport crash")
        if action == "auth":
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, t0, time.time(), 1.0,
                status_code=403,
                error=ProviderError(ProviderErrorCode.AUTH_ERROR, "Forbidden", False, 403),
            )
        if action == "timeout":
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, t0, time.time(), 2.0,
                error=ProviderError(ProviderErrorCode.TIMEOUT, "Timed out", True),
            )
        if action == "429":
            rl = RateLimitInfo(limit=5, remaining=0, retry_after=self._retry_after_s, scope=self._scope)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, t0, time.time(), 1.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "Rate limited", True, 429, rl),
            )

        await asyncio.sleep(0.005)
        if self._duplicate_ref_once and not self._dup_used and self._last_ref is not None:
            self._dup_used = True
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, True, t0, time.time(), 5.0,
                value=self._last_ref, bytes_transferred=len(data), status_code=200,
            )

        rid = f"{self.provider}-{alias}-c{chunk_id}"
        self.store[rid] = data
        rl_ok = (
            RateLimitInfo(limit=10, remaining=9, reset_after=1.0, scope=RateLimitScope.PER_DESTINATION)
            if self._emits_headers
            else None
        )
        ref = RemoteObjectRef(
            provider=self.provider,
            destination_alias=alias,
            remote_id=rid,
            size_bytes=len(data),
            checksum_sha256=hashlib.sha256(data).hexdigest(),
        )
        self._last_ref = ref
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, t0, time.time(), 5.0,
            value=ref, bytes_transferred=len(data), status_code=200, rate_limit=rl_ok,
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


def _err(dest: DestinationRef, code: ProviderErrorCode, retry_after: float | None = None) -> ProviderResult[object]:
    now = time.time()
    rl = RateLimitInfo(retry_after=retry_after, scope=RateLimitScope.PER_DESTINATION) if retry_after else None
    return ProviderResult(
        ProviderOperation.UPLOAD, dest, False, now, now, 1.0,
        status_code=(429 if code == ProviderErrorCode.RATE_LIMITED else 500),
        rate_limit=rl,
        error=ProviderError(code, code.value, retryable=(code not in (ProviderErrorCode.AUTH_ERROR, ProviderErrorCode.PAYLOAD_TOO_LARGE)), rate_limit=rl),
    )


def _ok(dest: DestinationRef, size_bytes: int = 1024) -> ProviderResult[object]:
    now = time.time()
    return ProviderResult(
        ProviderOperation.UPLOAD, dest, True, now, now, 10.0,
        value=object(), bytes_transferred=size_bytes, status_code=200,
    )


class TestPhase62RecoveryDynamic(unittest.IsolatedAsyncioTestCase):
    def test_classify_failure_temporary_vs_permanent(self) -> None:
        dest = DestinationRef("mock", "m1")
        self.assertEqual(classify_failure(_ok(dest)), "none")
        for code in (
            ProviderErrorCode.RATE_LIMITED,
            ProviderErrorCode.TIMEOUT,
            ProviderErrorCode.NETWORK_ERROR,
            ProviderErrorCode.SERVER_ERROR,
            ProviderErrorCode.BAD_RESPONSE,
            ProviderErrorCode.CHECKSUM_MISMATCH,
        ):
            self.assertEqual(classify_failure(_err(dest, code)), "temporary")
        for code in (ProviderErrorCode.AUTH_ERROR, ProviderErrorCode.UNSUPPORTED, ProviderErrorCode.NOT_FOUND):
            self.assertEqual(classify_failure(_err(dest, code)), "permanent_route")
        self.assertEqual(classify_failure(_err(dest, ProviderErrorCode.PAYLOAD_TOO_LARGE)), "permanent_payload")

    async def test_exponential_backoff_and_gradual_restoration_ramp(self) -> None:
        clock = _FakeClock(50.0)
        adapter = _ProgrammableAdapter("mock")
        route = RouteDescriptor(DestinationRef("mock", "m1"), adapter)
        cfg = CompletionTimeConfig(
            transient_backoff_s=0.10,
            backoff_factor=2.0,
            max_backoff_s=0.35,
            recovery_max_in_flight=1,
            recovery_ramp_successes=2,
        )
        pool = CompletionTimePool([route], config=cfg, clock=clock)
        st = pool.states[0]

        # Exponential backoff: 0.10 -> 0.20 -> 0.35 (capped)
        await pool.record_outcome(st, _err(route.destination, ProviderErrorCode.TIMEOUT))
        self.assertAlmostEqual(st.dormant_until_mono - clock(), 0.10, places=6)
        await pool.record_outcome(st, _err(route.destination, ProviderErrorCode.TIMEOUT))
        self.assertAlmostEqual(st.dormant_until_mono - clock(), 0.20, places=6)
        await pool.record_outcome(st, _err(route.destination, ProviderErrorCode.TIMEOUT))
        self.assertAlmostEqual(st.dormant_until_mono - clock(), 0.35, places=6)
        self.assertTrue(st.recovering)
        self.assertEqual(pool.temporary_failures, 3)

        # While dormant, acquire waits
        p_wait, wait_s, cap = await pool.acquire_route(1024)
        self.assertIsNone(p_wait)
        self.assertTrue(cap)
        self.assertGreater(wait_s, 0.30)

        # Cooldown expires -> only 1 probe allowed concurrently (gradual ramp)
        clock.advance(0.40)
        p1, w1, _ = await pool.acquire_route(1024)
        self.assertIsNotNone(p1)
        self.assertEqual(w1, 0.0)
        p2, w2, cap2 = await pool.acquire_route(1024)
        self.assertIsNone(p2)
        self.assertTrue(cap2)
        self.assertGreater(w2, 0.0)

        # Two consecutive successes restore full concurrency and record recovery time
        assert p1 is not None
        await pool.record_outcome(p1, _ok(route.destination), chunk_bytes=1024)
        self.assertTrue(st.recovering)
        clock.advance(0.10)
        p3, _, _ = await pool.acquire_route(1024)
        assert p3 is not None
        await pool.record_outcome(p3, _ok(route.destination), chunk_bytes=1024)
        self.assertFalse(st.recovering)
        self.assertEqual(pool.recovery_events, 1)
        self.assertAlmostEqual(pool.total_recovery_time_s, 0.50, places=6)

    async def test_exception_releases_inflight_and_all_permanent_fails_fast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "ex.bin"
            payload = b"phase62-exception-check-" * 800
            src.write_bytes(payload)
            cdir = base / "chunks"
            mf = base / "mf.json"
            split_file_streaming(src, cdir, mf, 4096)

            a1 = _ProgrammableAdapter("mock", alias_actions={"a": ["raise", "ok"]})
            a2 = _ProgrammableAdapter("mock", alias_actions={"b": ["ok"]})
            routes = [
                RouteDescriptor(DestinationRef("mock", "a"), a1),
                RouteDescriptor(DestinationRef("mock", "b"), a2),
            ]
            _, up = await schedule_upload_multipath(routes, mf, cdir, policy="tams_adaptive", num_workers=2)
            self.assertEqual(up.bytes_uploaded, len(payload))
            self.assertGreaterEqual(up.retry_count, 1)
            self.assertGreaterEqual(up.temporary_failures, 1)

            # All routes failing permanently must fail fast instead of looping max_attempts_per_chunk
            mf_perm = base / "mf_perm.json"
            split_file_streaming(src, cdir, mf_perm, 4096)
            pa = _ProgrammableAdapter("mock", alias_actions={"a": ["auth"]})
            pb = _ProgrammableAdapter("mock", alias_actions={"b": ["auth"]})
            with self.assertRaises(RuntimeError):
                await schedule_upload_multipath(
                    [
                        RouteDescriptor(DestinationRef("mock", "a"), pa),
                        RouteDescriptor(DestinationRef("mock", "b"), pb),
                    ],
                    mf_perm,
                    cdir,
                    policy="tams_adaptive",
                    num_workers=2,
                    max_attempts_per_chunk=20,
                )
            self.assertLessEqual(len(pa.calls) + len(pb.calls), 4)

    async def test_four_provider_compatibility_and_recovery_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "multi4.bin"
            payload = bytes((i * 17) % 256 for i in range(10 * 4096))
            src.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()
            cdir = base / "chunks"
            dldir = base / "dl"
            mf = base / "mf.json"
            out = base / "out.bin"
            split_file_streaming(src, cdir, mf, 4096)

            d = _ProgrammableAdapter("discord", alias_actions={"tams-test-1": ["429", "ok"]}, retry_after_s=0.04)
            t = _ProgrammableAdapter(
                "telegram",
                alias_actions={"tams-test-1": ["429", "ok"]},
                retry_after_s=0.04,
                scope=RateLimitScope.GLOBAL,
                emits_headers=False,
            )
            r2 = _ProgrammableAdapter("r2", emits_headers=False)
            sw = _ProgrammableAdapter("seaweedfs", alias_actions={"sw-1": ["timeout", "ok"]}, emits_headers=False)
            routes = [
                RouteDescriptor(DestinationRef("discord", "tams-test-1"), d),
                RouteDescriptor(DestinationRef("telegram", "tams-test-1"), t),
                RouteDescriptor(DestinationRef("r2", "tams-r2-1"), r2),
                RouteDescriptor(DestinationRef("seaweedfs", "sw-1"), sw),
            ]
            cfg = CompletionTimeConfig.for_policy("tams_adaptive", default_retry_delay=0.04)
            cfg = CompletionTimeConfig(
                use_ema=cfg.use_ema,
                ema_alpha=cfg.ema_alpha,
                use_reliability=cfg.use_reliability,
                reliability_lambda=cfg.reliability_lambda,
                exploration_prob=cfg.exploration_prob,
                default_retry_delay=0.04,
                transient_backoff_s=0.03,
                recovery_ramp_successes=1,
            )
            _, up = await schedule_upload_multipath(
                routes, mf, cdir, policy="tams_adaptive", num_workers=4, completion_config=cfg
            )
            self.assertEqual(up.completed_chunks, 10)
            self.assertEqual(up.bytes_uploaded, len(payload))
            self.assertGreaterEqual(up.retry_count, 2)
            self.assertGreaterEqual(up.route_changes, 1)
            self.assertGreaterEqual(up.temporary_failures, 2)
            self.assertEqual(sum(up.per_destination_bytes.values()), len(payload))
            self.assertGreaterEqual(up.scheduling_overhead_seconds, 0.0)

            await schedule_download_multipath(routes, mf, dldir, num_workers=4)
            done = reassemble_file_streaming(mf, dldir, out)
            self.assertTrue(verify_reassembled_file(done, out))
            self.assertEqual(done.state, TransferState.VERIFIED)
            self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), expected_sha)


if __name__ == "__main__":
    unittest.main()
