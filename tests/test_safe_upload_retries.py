"""Targeted regression tests for Item 5 (Safe retries & lost-ack recovery)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx

from tams.adapters.relay_adapter import RelayProviderAdapter
from tams.contracts import (
    DestinationRef,
    ProviderCapabilities,
    ProviderError,
    ProviderErrorCode,
    ProviderOperation,
    ProviderResult,
    RemoteObjectRef,
)
from tams.idempotency import compute_upload_operation_id
from tams.local_store import load_manifest, reassemble_file_streaming, split_file_streaming
from tams.manifest import ChunkState
from tams.multipath_scheduler import (
    RouteDescriptor,
    schedule_download_multipath,
    schedule_upload_multipath,
)
from tams.relay_server import RelayRuntime, make_relay_handler
from tams.tracing import TraceStore


class _CountingCommitAdapter:
    """Thread-safe mock provider recording every upstream upload call."""

    def __init__(self, *, provider: str = "r2", delay_s: float = 0.0, supports_reconcile: bool = False) -> None:
        self.provider = provider
        self.delay_s = delay_s
        self.supports_reconcile = supports_reconcile
        self._lock = threading.Lock()
        self.upload_calls = 0
        self.objects: dict[str, bytes] = {}
        self.meta: dict[str, dict[str, str]] = {}
        self.capabilities = ProviderCapabilities(provider, True, True, False, True, True, 16 * 1024 * 1024)

    async def upload(self, destination, chunk_id, data, *, filename=None, transfer_id=None, operation_id=None, trace_id=None, attempt_id=None):
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        sha = hashlib.sha256(data).hexdigest()
        rid = f"transfers/{transfer_id or 'u'}/chunk_{chunk_id:08d}.bin" if self.provider == "r2" else f"msg-{chunk_id}-{int(time.time()*1e6)}"
        with self._lock:
            self.upload_calls += 1
            if self.provider != "r2":
                rid = f"msg-{chunk_id}-{self.upload_calls}"
            self.objects[rid] = bytes(data)
            self.meta[rid] = {"sha256": sha, "operation_id": operation_id or ""}
        now = time.time()
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, now, now, 5.0,
            value=RemoteObjectRef(destination.provider, destination.alias, rid, len(data), sha, metadata={"operation_id": operation_id} if operation_id else {}),
            bytes_transferred=len(data), status_code=200,
        )

    async def download(self, remote_ref):
        now = time.time()
        blob = self.objects.get(remote_ref.remote_id)
        if blob is None:
            return ProviderResult(
                ProviderOperation.DOWNLOAD, DestinationRef(remote_ref.provider, remote_ref.destination_alias),
                False, now, now, 1.0, status_code=404,
                error=ProviderError(ProviderErrorCode.NOT_FOUND, "missing", False, 404),
            )
        return ProviderResult(
            ProviderOperation.DOWNLOAD, DestinationRef(remote_ref.provider, remote_ref.destination_alias),
            True, now, now, 1.0, value=blob, bytes_transferred=len(blob), status_code=200,
        )

    async def lookup(self, destination, remote_id):
        now = time.time()
        if remote_id not in self.objects:
            return ProviderResult(ProviderOperation.LOOKUP, destination, False, now, now, 1.0, status_code=404)
        blob = self.objects[remote_id]
        return ProviderResult(
            ProviderOperation.LOOKUP, destination, True, now, now, 1.0,
            value=RemoteObjectRef(destination.provider, destination.alias, remote_id, len(blob), self.meta[remote_id]["sha256"], metadata={"operation_id": self.meta[remote_id]["operation_id"]}),
            status_code=200,
        )

    async def delete(self, remote_ref):
        now = time.time()
        return ProviderResult(ProviderOperation.DELETE, DestinationRef(remote_ref.provider, remote_ref.destination_alias), True, now, now, 1.0, value=True, status_code=200)


class _DropAckAfterCommitRelayAdapter(RelayProviderAdapter):
    """Wraps RelayProviderAdapter and drops the FIRST HTTP response AFTER relay commits."""

    def __init__(self, provider: str, relay_url: str, *, drop_count: int = 1) -> None:
        super().__init__(provider, relay_url)
        self._remaining_drops = drop_count

    async def upload(
        self,
        destination,
        chunk_id,
        data,
        *,
        filename=None,
        transfer_id=None,
        operation_id=None,
        trace_id=None,
        attempt_id=None,
        replica_index=0,
        content_sha256=None,
    ):
        real_res = await super().upload(
            destination,
            chunk_id,
            data,
            filename=filename,
            transfer_id=transfer_id,
            operation_id=operation_id,
            trace_id=trace_id,
            attempt_id=attempt_id,
            replica_index=replica_index,
            content_sha256=content_sha256,
        )
        if real_res.ok and self._remaining_drops > 0:
            self._remaining_drops -= 1
            now = time.time()
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, now, now, real_res.latency_ms,
                error=ProviderError(ProviderErrorCode.TIMEOUT, "Simulated dropped ack after relay commit", True),
                operation_id=operation_id,
                uncertain=True,
                trace_id=trace_id,
                attempt_id=attempt_id,
            )
        return real_res


class _IrreconcilableDirectAdapter:
    """Direct provider that commits or drops ack with NO reconciliation endpoint."""

    def __init__(self, *, fail_before_dispatch: bool = False, drop_after_accept: bool = False) -> None:
        self.fail_before_dispatch = fail_before_dispatch
        self.drop_after_accept = drop_after_accept
        self.calls = 0
        self.capabilities = ProviderCapabilities("discord", True, False, False, True, False, 8 * 1024 * 1024)

    async def upload(self, destination, chunk_id, data, *, filename=None, transfer_id=None, operation_id=None, trace_id=None, attempt_id=None):
        self.calls += 1
        now = time.time()
        if self.fail_before_dispatch:
            self.fail_before_dispatch = False
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, now, now, 1.0,
                error=ProviderError(ProviderErrorCode.NETWORK_ERROR, "ConnectError before dispatch", True),
                uncertain=False, operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
            )
        if self.drop_after_accept:
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, now, now, 5.0,
                error=ProviderError(ProviderErrorCode.TIMEOUT, "ReadTimeout after upstream accept", True),
                uncertain=True, operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
            )
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, now, now, 2.0,
            value=RemoteObjectRef(destination.provider, destination.alias, f"d-{chunk_id}-{self.calls}", len(data), hashlib.sha256(data).hexdigest()),
            bytes_transferred=len(data), status_code=200, operation_id=operation_id, trace_id=trace_id, attempt_id=attempt_id,
        )

    async def download(self, remote_ref):
        now = time.time()
        return ProviderResult(ProviderOperation.DOWNLOAD, DestinationRef(remote_ref.provider, remote_ref.destination_alias), False, now, now, 0.0, status_code=404)


class TestSafeUploadRetries(unittest.TestCase):
    def test_dropped_ack_replays_single_placement_and_verifies_download(self) -> None:
        upstream = _CountingCommitAdapter(provider="discord")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            receipt_db = base / "receipts.db"
            runtime = RelayRuntime(
                adapter_overrides={"discord": upstream},
                override_destinations=[{"provider": "discord", "alias": "tams-test-1", "configured": True, "max_chunk_mib": 8}],
                rate_limit_rpm=0,
                receipt_db_path=receipt_db,
            )
            srv = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(runtime))
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            relay_url = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                payload = b"IDEMPOTENT_PAYLOAD_" * 500
                src = base / "src.bin"
                out = base / "out.bin"
                mf = base / "manifest.json"
                cdir = base / "chunks"
                ddir = base / "dl"
                src.write_bytes(payload)
                split_file_streaming(src, cdir, mf, len(payload), transfer_id="tx-lost-ack")
                traces = TraceStore(max_entries=50)

                async def _go():
                    async with _DropAckAfterCommitRelayAdapter("discord", relay_url, drop_count=1) as ra:
                        routes = [RouteDescriptor(DestinationRef("discord", "tams-test-1"), ra)]
                        mf_up, up_sum = await schedule_upload_multipath(
                            routes, mf, cdir, num_workers=1, default_retry_delay=0.02, trace_store=traces,
                        )
                        await schedule_download_multipath(routes, mf, ddir, num_workers=1, trace_store=traces)
                        reassemble_file_streaming(mf, ddir, out, overwrite=True)
                        return mf_up, up_sum

                mf_up, up_sum = asyncio.run(_go())
                # Upstream provider saw EXACTLY ONE write despite the lost ack + retry!
                self.assertEqual(upstream.upload_calls, 1)
                self.assertEqual(len(mf_up.chunks[0].remote_refs), 1)
                self.assertEqual(mf_up.chunks[0].uncertain_uploads, [])
                self.assertEqual(up_sum.replayed_chunks, 1)
                self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), hashlib.sha256(payload).hexdigest())

                up_tr = [t for t in traces.query(transfer_id="tx-lost-ack") if t["operation"] == "upload"]
                self.assertEqual(len(up_tr), 2)
                self.assertEqual(up_tr[0]["trace_id"], up_tr[1]["trace_id"])
                self.assertNotEqual(up_tr[0]["attempt_id"], up_tr[1]["attempt_id"])
                self.assertEqual(up_tr[0]["outcome"], "uncertain")
                self.assertEqual(up_tr[1]["outcome"], "replayed")
                self.assertEqual(up_tr[0]["operation_id"], up_tr[1]["operation_id"])
            finally:
                srv.shutdown()
                srv.server_close()
                runtime.receipts.close()

    def test_concurrent_identical_requests_restart_replay_and_conflict_409(self) -> None:
        upstream = _CountingCommitAdapter(provider="discord", delay_s=0.08)
        with tempfile.TemporaryDirectory() as tmp:
            receipt_db = Path(tmp) / "receipts.db"
            rt1 = RelayRuntime(
                adapter_overrides={"discord": upstream},
                override_destinations=[{"provider": "discord", "alias": "tams-test-1", "configured": True, "max_chunk_mib": 8}],
                rate_limit_rpm=0,
                receipt_db_path=receipt_db,
            )
            srv1 = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(rt1))
            threading.Thread(target=srv1.serve_forever, daemon=True).start()
            url1 = f"http://127.0.0.1:{srv1.server_address[1]}"
            data = b"CONCURRENT_DATA" * 100
            sha = hashlib.sha256(data).hexdigest()
            op_id = compute_upload_operation_id(
                transfer_id="tx-conc", chunk_id=0, replica_index=0,
                destination_key="discord:tams-test-1", sha256=sha, size_bytes=len(data),
            )
            try:
                async def _send_concurrent():
                    async with RelayProviderAdapter("discord", url1) as ra:
                        d = DestinationRef("discord", "tams-test-1")
                        return await asyncio.gather(
                            ra.upload(d, 0, data, transfer_id="tx-conc", operation_id=op_id, content_sha256=sha),
                            ra.upload(d, 0, data, transfer_id="tx-conc", operation_id=op_id, content_sha256=sha),
                            ra.upload(d, 0, data, transfer_id="tx-conc", operation_id=op_id, content_sha256=sha),
                        )

                results = asyncio.run(_send_concurrent())
                self.assertTrue(all(r.ok for r in results))
                self.assertEqual(upstream.upload_calls, 1)
                self.assertEqual(len({r.value.remote_id for r in results}), 1)
                self.assertGreaterEqual(sum(1 for r in results if r.replayed), 2)
            finally:
                srv1.shutdown()
                srv1.server_close()
                rt1.receipts.close()

            # Restart relay with SAME SQLite receipt DB and verify durable replay + 409 conflict
            rt2 = RelayRuntime(
                adapter_overrides={"discord": upstream},
                override_destinations=[{"provider": "discord", "alias": "tams-test-1", "configured": True, "max_chunk_mib": 8}],
                rate_limit_rpm=0,
                receipt_db_path=receipt_db,
            )
            srv2 = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(rt2))
            threading.Thread(target=srv2.serve_forever, daemon=True).start()
            url2 = f"http://127.0.0.1:{srv2.server_address[1]}"
            try:
                async def _after_restart():
                    async with RelayProviderAdapter("discord", url2) as ra:
                        d = DestinationRef("discord", "tams-test-1")
                        replay = await ra.upload(d, 0, data, transfer_id="tx-conc", operation_id=op_id, content_sha256=sha)
                        bad_data = b"DIFFERENT_PAYLOAD" * 100
                        conflict = await ra.upload(d, 0, bad_data, transfer_id="tx-conc", operation_id=op_id, content_sha256=hashlib.sha256(bad_data).hexdigest())
                        return replay, conflict

                replay, conflict = asyncio.run(_after_restart())
                self.assertTrue(replay.ok and replay.replayed)
                self.assertEqual(upstream.upload_calls, 1)
                self.assertFalse(conflict.ok)
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(conflict.error.code, ProviderErrorCode.CONFLICT)
            finally:
                srv2.shutdown()
                srv2.server_close()
                rt2.receipts.close()

    def test_pre_dispatch_vs_irreconcilable_uncertain_manifest_and_distinct_replicas(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "a.bin"
            src.write_bytes(b"Z" * 2048)
            mf = base / "manifest.json"
            cdir = base / "chunks"
            split_file_streaming(src, cdir, mf, 2048, transfer_id="tx-unc")

            # Pre-dispatch failure retries cleanly with NO uncertain record
            pre_ad = _IrreconcilableDirectAdapter(fail_before_dispatch=True)
            mf_pre, _ = asyncio.run(schedule_upload_multipath([RouteDescriptor(DestinationRef("discord", "d1"), pre_ad)], mf, cdir, num_workers=1))
            self.assertEqual(mf_pre.chunks[0].state, ChunkState.UPLOADED)
            self.assertEqual(mf_pre.chunks[0].uncertain_uploads, [])
            self.assertEqual(len(mf_pre.chunks[0].remote_refs), 1)

            # Distinct replica check: upload R=2 across two destinations
            mf2 = base / "mf2.json"
            cdir2 = base / "c2"
            split_file_streaming(src, cdir2, mf2, 2048, transfer_id="tx-rep")
            ad1 = _CountingCommitAdapter(provider="discord")
            ad2 = _CountingCommitAdapter(provider="r2")
            mf_r2, _ = asyncio.run(
                schedule_upload_multipath(
                    [RouteDescriptor(DestinationRef("discord", "d1"), ad1), RouteDescriptor(DestinationRef("r2", "r1"), ad2)],
                    mf2, cdir2, replication_factor=2, num_workers=2,
                )
            )
            self.assertEqual(len(mf_r2.chunks[0].remote_refs), 2)
            op_ids = {r.metadata.get("operation_id") for r in mf_r2.chunks[0].remote_refs}
            self.assertEqual(len(op_ids), 2)

            # Irreconcilable dropped ack records uncertain_uploads honestly in manifest
            mf3 = base / "mf3.json"
            cdir3 = base / "c3"
            split_file_streaming(src, cdir3, mf3, 2048, transfer_id="tx-irrec")
            irrec = _IrreconcilableDirectAdapter(drop_after_accept=True)
            with self.assertRaises(RuntimeError):
                asyncio.run(
                    schedule_upload_multipath(
                        [RouteDescriptor(DestinationRef("discord", "d1"), irrec)],
                        mf3, cdir3, num_workers=1, max_attempts_per_chunk=2,
                    )
                )
            loaded = load_manifest(mf3)
            self.assertEqual(loaded.chunks[0].remote_refs, [])
            self.assertEqual(len(loaded.chunks[0].uncertain_uploads), 1)
            self.assertEqual(loaded.chunks[0].state, ChunkState.FAILED)

    def test_cloudflare_worker_r2_reconciliation_conflict_and_timing(self) -> None:
        worker_path = Path(__file__).resolve().parents[1] / "relay" / "cloudflare-worker" / "src" / "worker.js"
        script = f"""
import worker from {json.dumps(worker_path.as_uri())};
const store = new Map();
let puts = 0;
const env = {{
  TAMS_BUCKET: {{
    async head(k) {{
      const v = store.get(k);
      return v ? {{ size: v.data.byteLength, customMetadata: v.meta }} : null;
    }},
    async put(k, data, opts) {{
      puts += 1;
      store.set(k, {{ data: new Uint8Array(data), meta: opts.customMetadata }});
    }},
    async get(k) {{
      const v = store.get(k);
      return v ? {{ body: v.data }} : null;
    }},
  }},
}};
const body1 = new TextEncoder().encode("worker-r2-test-payload");
const r1 = await worker.fetch(new Request("https://relay.example/v1/chunks/upload", {{
  method: "POST",
  headers: {{
    "X-TAMS-Provider": "r2",
    "X-TAMS-Alias": "tams-r2-1",
    "X-TAMS-Chunk-Id": "0",
    "X-TAMS-Transfer-Id": "tx-w1",
    "X-TAMS-Operation-Id": "op-worker-1",
    "X-TAMS-Trace-Id": "tr-w1",
    "X-TAMS-Attempt-Id": "att-w1",
  }},
  body: body1,
}}), env);
const j1 = await r1.json();
// Re-import fresh module (simulating Worker isolate restart!)
const r2 = await worker.fetch(new Request("https://relay.example/v1/chunks/upload", {{
  method: "POST",
  headers: {{
    "X-TAMS-Provider": "r2",
    "X-TAMS-Alias": "tams-r2-1",
    "X-TAMS-Chunk-Id": "0",
    "X-TAMS-Transfer-Id": "tx-w1",
    "X-TAMS-Operation-Id": "op-worker-1",
    "X-TAMS-Trace-Id": "tr-w1",
    "X-TAMS-Attempt-Id": "att-w2",
  }},
  body: body1,
}}), env);
const j2 = await r2.json();
const bad = new TextEncoder().encode("different-payload-bytes");
const r3 = await worker.fetch(new Request("https://relay.example/v1/chunks/upload", {{
  method: "POST",
  headers: {{
    "X-TAMS-Provider": "r2",
    "X-TAMS-Alias": "tams-r2-1",
    "X-TAMS-Chunk-Id": "0",
    "X-TAMS-Transfer-Id": "tx-w1",
    "X-TAMS-Operation-Id": "op-worker-1",
  }},
  body: bad,
}}), env);
console.log(JSON.stringify({{
  puts,
  s1: r1.status, ok1: j1.ok, rep1: j1.replayed,
  t1: r1.headers.get("X-TAMS-Trace-Id"),
  rd1: r1.headers.get("X-TAMS-Relay-Duration-Ms") !== null,
  s2: r2.status, rep2: j2.replayed, a2: r2.headers.get("X-TAMS-Attempt-Id"),
  s3: r3.status,
}}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True, timeout=15)
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["puts"], 1)
        self.assertEqual(out["s1"], 200)
        self.assertFalse(out["rep1"])
        self.assertEqual(out["t1"], "tr-w1")
        self.assertTrue(out["rd1"])
        self.assertEqual(out["s2"], 200)
        self.assertTrue(out["rep2"])
        self.assertEqual(out["a2"], "att-w2")
        self.assertEqual(out["s3"], 409)


if __name__ == "__main__":
    unittest.main()
