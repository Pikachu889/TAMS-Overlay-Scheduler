"""Targeted regression tests for Item 8 (Fair scheduling between concurrent files)."""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import threading
import time
import unittest
from pathlib import Path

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
from tams.fair_scheduler import FairFileTask, FairMultiFileScheduler
from tams.local_store import reassemble_file_streaming, split_file_streaming
from tams.multipath_scheduler import RouteDescriptor, schedule_download_multipath
from tams.ui_service import TransferService


class _ConstrainedMockAdapter:
    def __init__(self, *, delay_s: float = 0.025, cooldown_dest: str | None = None, cooldown_once: bool = False) -> None:
        self.delay_s = delay_s
        self.cooldown_dest = cooldown_dest
        self.cooldown_once = cooldown_once
        self.objects: dict[str, bytes] = {}
        self.capabilities = ProviderCapabilities("mock", True, True, False, True, True, 8 * 1024 * 1024)
        self._lock = threading.Lock()
        self.upload_count = 0

    async def upload(self, destination, chunk_id, data, *, filename=None, transfer_id=None, operation_id=None, trace_id=None, attempt_id=None):
        await asyncio.sleep(self.delay_s)
        now = time.time()
        if self.cooldown_once and destination.alias == self.cooldown_dest:
            self.cooldown_once = False
            rl = RateLimitInfo(limit=1, remaining=0, retry_after=0.15, scope=RateLimitScope.PER_DESTINATION)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, now, now, self.delay_s * 1000.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "429", True, 429, rl),
            )
        with self._lock:
            self.upload_count += 1
            rid = f"{transfer_id}-{chunk_id}-{self.upload_count}"
            self.objects[rid] = bytes(data)
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, now, now, self.delay_s * 1000.0,
            value=RemoteObjectRef(destination.provider, destination.alias, rid, len(data), hashlib.sha256(data).hexdigest()),
            bytes_transferred=len(data), status_code=200,
        )

    async def download(self, remote_ref):
        now = time.time()
        blob = self.objects[remote_ref.remote_id]
        return ProviderResult(
            ProviderOperation.DOWNLOAD, DestinationRef(remote_ref.provider, remote_ref.destination_alias),
            True, now, now, 1.0, value=blob, bytes_transferred=len(blob), status_code=200,
        )


def _prep(base: Path, name: str, size: int, chunk_size: int) -> tuple[Path, Path, Path, str]:
    src = base / name
    cdir = base / f"{name}.chunks"
    mf = base / f"{name}.mf.json"
    data = bytes((i * 37 + len(name)) % 251 for i in range(size))
    src.write_bytes(data)
    split_file_streaming(src, cdir, mf, chunk_size, transfer_id=f"tx-{name}")
    return src, cdir, mf, hashlib.sha256(data).hexdigest()


class TestFairConcurrentScheduling(unittest.TestCase):
    def test_small_makes_progress_while_large_runs_and_worker_limits_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _, c_l, mf_l, sha_l = _prep(base, "large", 16 * 32 * 1024, 32 * 1024)
            _, c_s, mf_s, sha_s = _prep(base, "small", 2 * 32 * 1024, 32 * 1024)
            ad = _ConstrainedMockAdapter(delay_s=0.02)
            routes = [RouteDescriptor(DestinationRef("mock", "m1"), ad), RouteDescriptor(DestinationRef("mock", "m2"), ad)]

            sched = FairMultiFileScheduler(max_global_workers=2, quantum_bytes=64 * 1024)
            t_large = FairFileTask("large", "tx-large", mf_l, c_l, routes)
            t_small = FairFileTask("small", "tx-small", mf_s, c_s, routes)

            async def _go():
                async def _add_small():
                    await asyncio.sleep(0.03)
                    sched.add_file(t_small)
                inj = asyncio.create_task(_add_small())
                res = await sched.run([t_large])
                await inj
                for name, mf_p, sha in (("large", mf_l, sha_l), ("small", mf_s, sha_s)):
                    dd = base / f"{name}.dl"
                    out = base / f"{name}.out"
                    await schedule_download_multipath(routes, mf_p, dd, num_workers=2)
                    reassemble_file_streaming(mf_p, dd, out, overwrite=True)
                    self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), sha)
                return res

            res = asyncio.run(_go())
            self.assertLessEqual(sched.max_observed_in_flight, 2)
            self.assertLess(res["small"]["completion_s"], res["large"]["completion_s"])
            self.assertEqual(ad.upload_count, 18)  # 16 + 2, zero duplicate commits

    def test_mixed_chunks_pause_resume_cancel_and_single_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _, c1, mf1, sha1 = _prep(base, "f1", 3 * 128 * 1024, 128 * 1024)
            _, c2, mf2, sha2 = _prep(base, "f2", 4 * 16 * 1024, 16 * 1024)
            _, c3, mf3, _sha3 = _prep(base, "f3", 4 * 32 * 1024, 32 * 1024)
            ad = _ConstrainedMockAdapter(delay_s=0.02, cooldown_dest="m1", cooldown_once=True)
            routes = [RouteDescriptor(DestinationRef("mock", "m1"), ad), RouteDescriptor(DestinationRef("mock", "m2"), ad)]

            pause_ev = threading.Event()
            cancel_ev = threading.Event()
            pause_ev.set()
            cancel_ev.set()  # cancel f3 immediately

            sched = FairMultiFileScheduler(max_global_workers=2, quantum_bytes=64 * 1024)
            res = asyncio.run(
                sched.run([
                    FairFileTask("f1", "tx-f1", mf1, c1, routes),
                    FairFileTask("f2", "tx-f2", mf2, c2, routes, pause_event=pause_ev, cancel_event=pause_ev),
                    FairFileTask("f3", "tx-f3", mf3, c3, routes, cancel_event=cancel_ev),
                ])
            )
            self.assertEqual(res["f1"]["status"], "uploaded")
            self.assertEqual(res["f2"]["status"], "paused")
            self.assertEqual(res["f3"]["status"], "cancelled")

            # Resume paused f2 to completion
            pause_ev.clear()
            sched2 = FairMultiFileScheduler(max_global_workers=2, quantum_bytes=64 * 1024)
            res2 = asyncio.run(sched2.run([FairFileTask("f2", "tx-f2", mf2, c2, routes)]))
            self.assertEqual(res2["f2"]["status"], "uploaded")

            # Single-file case & byte-exact download verification
            async def _verify():
                for name, mf_p, sha in (("f1", mf1, sha1), ("f2", mf2, sha2)):
                    dd = base / f"{name}.dl"
                    out = base / f"{name}.out"
                    await schedule_download_multipath(routes, mf_p, dd, num_workers=2)
                    reassemble_file_streaming(mf_p, dd, out, overwrite=True)
                    self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), sha)
            asyncio.run(_verify())

    def test_transfer_service_batch_queue_fair_completion_and_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            s1 = base / "big.bin"
            s2 = base / "tiny.bin"
            s1.write_bytes(b"A" * 200_000)
            s2.write_bytes(b"B" * 16_000)
            svc = TransferService(db_path=base / "h.db", work_dir=base / "w", settings_path=base / "s.json", persist_mock=True)
            enq = svc.enqueue_batch(
                source_paths=[str(s1), str(s2)],
                destinations=["mock:m1", "mock:m2"],
                chunk_size_bytes=32 * 1024,
                policy="tams",
            )
            self.assertTrue(enq["ok"])
            deadline = time.time() + 10.0
            while time.time() < deadline:
                jobs = svc.batch_queue.list_jobs()
                if all(j["state"] == "uploaded" for j in jobs) and not svc._batch_worker_running:
                    break
                time.sleep(0.05)
            jobs = svc.batch_queue.list_jobs()
            self.assertEqual({j["state"] for j in jobs}, {"uploaded"})
            self.assertEqual(sum(j["bytes_uploaded"] for j in jobs), 216_000)
            svc.prepare_shutdown()


if __name__ == "__main__":
    unittest.main()
