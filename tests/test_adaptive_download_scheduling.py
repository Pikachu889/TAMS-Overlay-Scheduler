"""Part 3 regression tests: adaptive download scheduling across existing replicas."""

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
from tams.local_store import load_manifest, reassemble_file_streaming, save_manifest_atomic
from tams.manifest import ChunkRecord, ChunkState, TransferManifest, TransferState
from tams.multipath_scheduler import RouteDescriptor, schedule_download_multipath


class _StubDLAdapter:
    def __init__(
        self,
        provider: str,
        *,
        blobs: dict[str, bytes] | None = None,
        delay_s: float = 0.0,
        fail_first_n: int = 0,
        fail_code: ProviderErrorCode = ProviderErrorCode.TIMEOUT,
        fail_status: int | None = None,
        retry_after: float | None = None,
        corrupt_ids: set[str] | None = None,
        max_chunk_bytes: int = 16 * 1024 * 1024,
    ) -> None:
        self.provider = provider
        self.blobs = dict(blobs or {})
        self.delay_s = delay_s
        self.fail_first_n = fail_first_n
        self.fail_code = fail_code
        self.fail_status = fail_status
        self.retry_after = retry_after
        self.corrupt_ids = set(corrupt_ids or ())
        self.calls: list[str] = []
        self._max_chunk_bytes = max_chunk_bytes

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

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        t0 = time.time()
        self.calls.append(remote_ref.remote_id)
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        dest = DestinationRef(remote_ref.provider, remote_ref.destination_alias)
        if len(self.calls) <= self.fail_first_n:
            t1 = time.time()
            rl = (
                RateLimitInfo(limit=1, remaining=0, reset_after=self.retry_after, retry_after=self.retry_after, scope=RateLimitScope.PER_DESTINATION)
                if self.fail_code == ProviderErrorCode.RATE_LIMITED and self.retry_after
                else None
            )
            return ProviderResult(
                ProviderOperation.DOWNLOAD,
                dest,
                False,
                t0,
                t1,
                (t1 - t0) * 1000.0,
                status_code=self.fail_status or (429 if self.fail_code == ProviderErrorCode.RATE_LIMITED else 504),
                rate_limit=rl,
                error=ProviderError(
                    self.fail_code,
                    f"Simulated {self.fail_code.value}",
                    retryable=self.fail_code not in (ProviderErrorCode.NOT_FOUND, ProviderErrorCode.AUTH_ERROR),
                    status_code=self.fail_status,
                    rate_limit=rl,
                ),
            )
        blob = self.blobs.get(remote_ref.remote_id)
        t1 = time.time()
        if blob is None:
            return ProviderResult(
                ProviderOperation.DOWNLOAD,
                dest,
                False,
                t0,
                t1,
                (t1 - t0) * 1000.0,
                status_code=404,
                error=ProviderError(ProviderErrorCode.NOT_FOUND, "Missing object", False, 404),
            )
        if remote_ref.remote_id in self.corrupt_ids:
            ba = bytearray(blob)
            ba[0] ^= 0xFF
            blob = bytes(ba)
        return ProviderResult(
            ProviderOperation.DOWNLOAD,
            dest,
            True,
            t0,
            t1,
            (t1 - t0) * 1000.0,
            value=blob,
            bytes_transferred=len(blob),
            status_code=200,
        )


def _make_manifest(base: Path, chunks_data: list[tuple[bytes, list[RemoteObjectRef]]]) -> tuple[Path, str]:
    all_bytes = b"".join(b for b, _ in chunks_data)
    whole_sha = hashlib.sha256(all_bytes).hexdigest()
    chunk_size = len(chunks_data[0][0]) if chunks_data else 65536
    recs: list[ChunkRecord] = []
    offset = 0
    for idx, (blob, refs) in enumerate(chunks_data):
        sha = hashlib.sha256(blob).hexdigest()
        recs.append(ChunkRecord(chunk_id=idx, offset=offset, size_bytes=len(blob), sha256=sha, state=ChunkState.UPLOADED, remote_refs=refs))
        offset += len(blob)
    mf = TransferManifest(
        transfer_id="tx-dl-test",
        original_filename="test.bin",
        size_bytes=len(all_bytes),
        chunk_size_bytes=chunk_size,
        chunk_count=len(recs),
        whole_file_sha256=whole_sha,
        state=TransferState.UPLOADED,
        chunks=recs,
    )
    mf_path = base / "manifest.json"
    save_manifest_atomic(mf, mf_path)
    return mf_path, whole_sha


class TestAdaptiveDownloadScheduling(unittest.TestCase):
    def test_slow_first_replica_adaptive_beats_reference_order(self) -> None:
        chunks = [f"CHUNK-{i:03d}-".encode() * 2048 for i in range(6)]
        blobs_a = {f"a-{i}": b for i, b in enumerate(chunks)}
        blobs_b = {f"b-{i}": b for i, b in enumerate(chunks)}

        def _run(strategy: str) -> tuple[float, int, int]:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                items = [
                    (b, [
                        RemoteObjectRef("discord", "slow-1", f"a-{i}", size_bytes=len(b)),
                        RemoteObjectRef("r2", "fast-1", f"b-{i}", size_bytes=len(b)),
                    ])
                    for i, b in enumerate(chunks)
                ]
                mf_path, whole_sha = _make_manifest(base, items)
                ad_slow = _StubDLAdapter("discord", blobs=blobs_a, delay_s=0.10)
                ad_fast = _StubDLAdapter("r2", blobs=blobs_b, delay_s=0.005)
                routes = [
                    RouteDescriptor(DestinationRef("discord", "slow-1"), ad_slow),
                    RouteDescriptor(DestinationRef("r2", "fast-1"), ad_fast),
                ]
                t0 = time.perf_counter()
                asyncio.run(
                    schedule_download_multipath(routes, mf_path, base / "dl", num_workers=1, selection_strategy=strategy, default_retry_delay=0.02)
                )
                elapsed = time.perf_counter() - t0
                out = base / "out.bin"
                reassemble_file_streaming(mf_path, base / "dl", out, overwrite=True)
                self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), whole_sha)
                return elapsed, len(ad_slow.calls), len(ad_fast.calls)

        t_ref, ref_slow, ref_fast = _run("reference_order")
        t_adp, adp_slow, adp_fast = _run("adaptive")
        self.assertEqual(ref_slow, 6)
        self.assertEqual(ref_fast, 0)
        self.assertGreater(adp_fast, 0)
        self.assertLess(t_adp, t_ref)

    def test_429_prefers_healthy_alternate_without_sleeping(self) -> None:
        blob = b"RATE-LIMIT-DL-" * 500
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mf_path, whole_sha = _make_manifest(base, [(blob, [
                RemoteObjectRef("discord", "d1", "m1", size_bytes=len(blob)),
                RemoteObjectRef("r2", "r1", "k1", size_bytes=len(blob)),
            ])])
            ad_d = _StubDLAdapter("discord", blobs={"m1": blob}, fail_first_n=3, fail_code=ProviderErrorCode.RATE_LIMITED, fail_status=429, retry_after=5.0)
            ad_r = _StubDLAdapter("r2", blobs={"k1": blob}, delay_s=0.005)
            routes = [
                RouteDescriptor(DestinationRef("discord", "d1"), ad_d),
                RouteDescriptor(DestinationRef("r2", "r1"), ad_r),
            ]
            t0 = time.perf_counter()
            _, summary = asyncio.run(schedule_download_multipath(routes, mf_path, base / "dl", num_workers=1, selection_strategy="adaptive"))
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 1.5, "Should fail over to r2 instead of sleeping 5s Retry-After")
            self.assertEqual(len(ad_r.calls), 1)
            self.assertGreaterEqual(summary.rerouted_chunks, 1)
            reassemble_file_streaming(mf_path, base / "dl", base / "out.bin", overwrite=True)
            self.assertEqual(hashlib.sha256((base / "out.bin").read_bytes()).hexdigest(), whole_sha)

    def test_timeout_missing_and_corrupt_replica_failover(self) -> None:
        blob = b"FAILOVER-DATA-" * 600
        for label, ad_primary_kwargs in (
            ("timeout", {"fail_first_n": 3, "fail_code": ProviderErrorCode.TIMEOUT}),
            ("missing", {"blobs": {}, "fail_status": 404}),
            ("corrupt", {"corrupt_ids": {"p1"}}),
        ):
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp)
                    mf_path, whole_sha = _make_manifest(base, [(blob, [
                        RemoteObjectRef("discord", "d1", "p1", size_bytes=len(blob)),
                        RemoteObjectRef("r2", "r1", "p2", size_bytes=len(blob)),
                    ])])
                    kwargs = {"blobs": {"p1": blob}}
                    kwargs.update(ad_primary_kwargs)
                    ad1 = _StubDLAdapter("discord", **kwargs)
                    ad2 = _StubDLAdapter("r2", blobs={"p2": blob})
                    routes = [
                        RouteDescriptor(DestinationRef("discord", "d1"), ad1),
                        RouteDescriptor(DestinationRef("r2", "r1"), ad2),
                    ]
                    asyncio.run(schedule_download_multipath(routes, mf_path, base / "dl", num_workers=1, selection_strategy="adaptive", default_retry_delay=0.01))
                    reassemble_file_streaming(mf_path, base / "dl", base / "out.bin", overwrite=True)
                    self.assertEqual(hashlib.sha256((base / "out.bin").read_bytes()).hexdigest(), whole_sha)
                    self.assertEqual(len(ad2.calls), 1)

    def test_no_eligible_alternate_fails_clearly_and_bounded(self) -> None:
        blob = b"ONLY-ONE-" * 100
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mf_path, _ = _make_manifest(base, [(blob, [RemoteObjectRef("discord", "d1", "p1", size_bytes=len(blob))])])
            ad1 = _StubDLAdapter("discord", blobs={}, fail_first_n=10, fail_code=ProviderErrorCode.TIMEOUT)
            routes = [RouteDescriptor(DestinationRef("discord", "d1"), ad1)]
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(schedule_download_multipath(routes, mf_path, base / "dl", num_workers=1, selection_strategy="adaptive", default_retry_delay=0.01, max_total_attempts_per_chunk=3))
            msg = str(ctx.exception)
            self.assertIn("Chunk 0", msg)
            self.assertIn("discord:d1", msg)
            self.assertLessEqual(len(ad1.calls), 3)

    def test_mixed_single_and_replicated_and_resume_skips_valid(self) -> None:
        b0 = b"SINGLE-" * 400
        b1 = b"REPLIC-" * 400
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mf_path, whole_sha = _make_manifest(base, [
                (b0, [RemoteObjectRef("discord", "d1", "s0", size_bytes=len(b0))]),
                (b1, [
                    RemoteObjectRef("discord", "d1", "r1a", size_bytes=len(b1)),
                    RemoteObjectRef("r2", "r1", "r1b", size_bytes=len(b1)),
                ]),
            ])
            dl_dir = base / "dl"
            dl_dir.mkdir()
            # Pre-populate chunk 0 as already verified local copy to test resume
            (dl_dir / "chunk_00000000.bin").write_bytes(b0)
            mf = load_manifest(mf_path)
            mf.chunks[0].state = ChunkState.DOWNLOADED
            save_manifest_atomic(mf, mf_path)

            ad1 = _StubDLAdapter("discord", blobs={"s0": b0, "r1a": b1})
            ad2 = _StubDLAdapter("r2", blobs={"r1b": b1})
            routes = [
                RouteDescriptor(DestinationRef("discord", "d1"), ad1),
                RouteDescriptor(DestinationRef("r2", "r1"), ad2),
            ]
            asyncio.run(schedule_download_multipath(routes, mf_path, dl_dir, num_workers=2, selection_strategy="adaptive"))
            # Chunk 0 was skipped on resume
            self.assertNotIn("s0", ad1.calls)
            reassemble_file_streaming(mf_path, dl_dir, base / "out.bin", overwrite=True)
            self.assertEqual(hashlib.sha256((base / "out.bin").read_bytes()).hexdigest(), whole_sha)


if __name__ == "__main__":
    unittest.main()
