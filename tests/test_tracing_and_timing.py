"""Targeted regression tests for Item 7 (Request tracing and useful timing)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from tams.adapters.relay_adapter import RelayProviderAdapter
from tams.admin_auth import hash_admin_password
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
from tams.local_store import split_file_streaming
from tams.multipath_scheduler import (
    RouteDescriptor,
    schedule_download_multipath,
    schedule_upload_multipath,
)
from tams.relay_server import RelayRuntime, make_relay_handler
from tams.tracing import (
    AttemptTraceRecord,
    TraceStore,
    assert_trace_export_clean,
    sanitize_trace_text,
)
from tams.ui_service import TransferService, make_handler


class _DelayedFlakyAdapter:
    """Direct mock adapter injecting upstream delay, a 429 Retry-After, and trace recording."""

    def __init__(self, *, delay_s: float = 0.03, fail_429_once: bool = False) -> None:
        self.delay_s = delay_s
        self.fail_429_once = fail_429_once
        self.calls: list[dict] = []
        self.objects: dict[str, bytes] = {}
        self.capabilities = ProviderCapabilities("mock", True, True, False, True, True, 8 * 1024 * 1024)

    async def upload(self, destination, chunk_id, data, *, filename=None, transfer_id=None, operation_id=None, trace_id=None, attempt_id=None):
        self.calls.append({"op": "upload", "trace_id": trace_id, "attempt_id": attempt_id, "operation_id": operation_id})
        await asyncio.sleep(self.delay_s)
        now = time.time()
        if self.fail_429_once:
            self.fail_429_once = False
            rl = RateLimitInfo(limit=2, remaining=0, retry_after=0.05, scope=RateLimitScope.PER_DESTINATION)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, now, now, self.delay_s * 1000.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "429 throttle", True, 429, rl),
            )
        rid = f"m-{chunk_id}-{len(self.calls)}"
        self.objects[rid] = bytes(data)
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, now, now, self.delay_s * 1000.0,
            value=RemoteObjectRef(destination.provider, destination.alias, rid, len(data), hashlib.sha256(data).hexdigest()),
            bytes_transferred=len(data), status_code=200,
        )

    async def download(self, remote_ref, *, trace_id=None, attempt_id=None):
        self.calls.append({"op": "download", "trace_id": trace_id, "attempt_id": attempt_id})
        await asyncio.sleep(self.delay_s)
        now = time.time()
        blob = self.objects[remote_ref.remote_id]
        return ProviderResult(
            ProviderOperation.DOWNLOAD, DestinationRef(remote_ref.provider, remote_ref.destination_alias),
            True, now, now, self.delay_s * 1000.0, value=blob, bytes_transferred=len(blob), status_code=200,
        )

    async def lookup(self, destination, remote_id):
        now = time.time()
        return ProviderResult(ProviderOperation.LOOKUP, destination, False, now, now, 0.0, status_code=404)

    async def delete(self, remote_ref):
        now = time.time()
        return ProviderResult(ProviderOperation.DELETE, DestinationRef(remote_ref.provider, remote_ref.destination_alias), True, now, now, 0.0, value=True, status_code=200)


class _NoTimingRelayHandlerServer:
    """Minimal HTTP relay that intentionally omits X-TAMS-Relay-Duration-Ms headers."""

    def __init__(self) -> None:
        from http.server import BaseHTTPRequestHandler

        class _H(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                return

            def do_POST(self):
                ln = int(self.headers.get("Content-Length", "0"))
                data = self.rfile.read(ln)
                sha = hashlib.sha256(data).hexdigest()
                body = json.dumps({
                    "ok": True,
                    "remote_ref": {
                        "provider": "r2",
                        "destination_alias": "tams-r2-1",
                        "remote_id": "transfers/x/chunk_00000000.bin",
                        "size_bytes": len(data),
                        "checksum_sha256": sha,
                    },
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


class TestTracingAndTiming(unittest.TestCase):
    def test_parent_trace_distinct_attempts_direct_and_429_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "f.bin"
            src.write_bytes(b"T" * 4096)
            mf = base / "manifest.json"
            cdir = base / "chunks"
            ddir = base / "dl"
            split_file_streaming(src, cdir, mf, 4096, transfer_id="tx-trace-direct")

            adapter = _DelayedFlakyAdapter(delay_s=0.02, fail_429_once=True)
            routes = [RouteDescriptor(DestinationRef("mock", "m1"), adapter)]
            store = TraceStore(max_entries=50)

            asyncio.run(schedule_upload_multipath(routes, mf, cdir, policy="rr", num_workers=1, default_retry_delay=0.03, trace_store=store))
            asyncio.run(schedule_download_multipath(routes, mf, ddir, num_workers=1, trace_store=store))

            up_traces = [t for t in store.query(transfer_id="tx-trace-direct") if t["operation"] == "upload"]
            self.assertEqual(len(up_traces), 2)
            self.assertEqual(up_traces[0]["trace_id"], up_traces[1]["trace_id"])
            self.assertNotEqual(up_traces[0]["attempt_id"], up_traces[1]["attempt_id"])
            # trace_id must remain distinct from operation_id
            self.assertNotEqual(up_traces[0]["trace_id"], up_traces[0]["operation_id"])
            self.assertEqual(up_traces[0]["transport_path"], "direct")
            self.assertEqual(up_traces[0]["outcome"], "rate_limited")
            self.assertAlmostEqual(up_traces[0]["retry_after_s"], 0.05, places=2)
            self.assertEqual(up_traces[1]["retry_reason"], "rate_limited_429")
            self.assertGreaterEqual(up_traces[1]["client_duration_ms"], 15.0)
            self.assertEqual(up_traces[1]["outcome"], "ok")

            dl_traces = [t for t in store.query(transfer_id="tx-trace-direct") if t["operation"] == "download"]
            self.assertEqual(len(dl_traces), 1)
            self.assertEqual(dl_traces[0]["outcome"], "ok")

    def test_relay_trace_correlation_timing_and_missing_headers(self) -> None:
        adapter = _DelayedFlakyAdapter(delay_s=0.03)
        runtime = RelayRuntime(
            adapter_overrides={"r2": adapter},
            override_destinations=[{"provider": "r2", "alias": "tams-r2-1", "configured": True, "max_chunk_mib": 16}],
            rate_limit_rpm=0,
        )
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(runtime))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        relay_url = f"http://127.0.0.1:{srv.server_address[1]}"
        bare = _NoTimingRelayHandlerServer()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                src = base / "r.bin"
                src.write_bytes(b"R" * 2048)
                mf = base / "mf.json"
                cdir = base / "chunks"
                split_file_streaming(src, cdir, mf, 2048, transfer_id="tx-trace-relay")

                async def _go():
                    store = TraceStore(max_entries=50)
                    async with RelayProviderAdapter("r2", relay_url) as ra:
                        await schedule_upload_multipath(
                            [RouteDescriptor(DestinationRef("r2", "tams-r2-1"), ra)],
                            mf, cdir, num_workers=1, trace_store=store,
                        )
                    # Relay omitting timing headers must degrade honestly
                    mf2 = base / "mf2.json"
                    cdir2 = base / "chunks2"
                    split_file_streaming(src, cdir2, mf2, 2048, transfer_id="tx-trace-bare")
                    async with RelayProviderAdapter("r2", bare.url) as ra_bare:
                        await schedule_upload_multipath(
                            [RouteDescriptor(DestinationRef("r2", "tams-r2-1"), ra_bare)],
                            mf2, cdir2, num_workers=1, trace_store=store,
                        )
                    return store

                store = asyncio.run(_go())
                t_relay = store.query(transfer_id="tx-trace-relay")
                self.assertEqual(len(t_relay), 1)
                self.assertEqual(t_relay[0]["transport_path"], "relay")
                self.assertTrue(t_relay[0]["relay_timing_available"])
                self.assertIsNotNone(t_relay[0]["relay_duration_ms"])
                self.assertIsNotNone(t_relay[0]["upstream_duration_ms"])
                self.assertGreaterEqual(t_relay[0]["upstream_duration_ms"], 15.0)
                self.assertEqual(adapter.calls[0]["trace_id"], t_relay[0]["trace_id"])
                self.assertEqual(adapter.calls[0]["attempt_id"], t_relay[0]["attempt_id"])

                t_bare = store.query(transfer_id="tx-trace-bare")
                self.assertEqual(len(t_bare), 1)
                self.assertFalse(t_bare[0]["relay_timing_available"])
                self.assertIn("relay_duration_ms", t_bare[0]["missing_measurements"])
                self.assertIn("upstream_duration_ms", t_bare[0]["missing_measurements"])
        finally:
            srv.shutdown()
            srv.server_close()
            bare.close()

    def test_bounded_ring_buffer_redaction_and_admin_access_control(self) -> None:
        store = TraceStore(max_entries=3)
        synth_hook = "https://discord.com/api/webhooks/1234567890/SynthSecretTokenABCDEF1234567890"
        synth_tok = "Bearer eyJhbGciOiJIUzI1NiJ9.synthetic_payload_value"
        for i in range(5):
            store.record(
                AttemptTraceRecord(
                    trace_id=f"tr-{i}",
                    attempt_id=f"att-{i}",
                    transfer_id="tx-bound",
                    chunk_id=i,
                    operation="upload",
                    provider="discord",
                    destination_alias="tams-test-1",
                    transport_path="relay",
                    attempt_number=1,
                    outcome="ok",
                    retry_reason=f"err {synth_hook} {synth_tok} C:\\Users\\alice\\secret.bin",
                    client_duration_ms=10.0,
                )
            )
        summary = store.summary()
        self.assertEqual(summary["buffered_entries"], 3)
        self.assertEqual(summary["evicted_count"], 2)
        exp = store.export_bounded(limit=10)
        assert_trace_export_clean(exp)
        dumped = json.dumps(exp)
        self.assertNotIn("SynthSecretToken", dumped)
        self.assertNotIn("synthetic_payload_value", dumped)
        self.assertNotIn("C:\\\\Users\\\\alice", dumped)
        self.assertIn("<URL_OMITTED>", sanitize_trace_text("https://example.com/private/file?sig=1"))

        # Verify Admin-only HTTP access control on /api/admin/traces
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            import os
            old_u = os.environ.get("TAMS_ADMIN_USERNAME")
            old_h = os.environ.get("TAMS_ADMIN_PASSWORD_HASH")
            os.environ["TAMS_ADMIN_USERNAME"] = "traceadmin"
            os.environ["TAMS_ADMIN_PASSWORD_HASH"] = hash_admin_password("TracePass!123")
            try:
                svc = TransferService(db_path=base / "h.db", work_dir=base / "w", settings_path=base / "s.json")
                svc.trace_store.record(
                    AttemptTraceRecord(
                        trace_id="tr-http-1", attempt_id="att-http-1", transfer_id="tx-http",
                        chunk_id=0, operation="upload", provider="mock", destination_alias="m1",
                        transport_path="direct", attempt_number=1, outcome="ok", client_duration_ms=5.0,
                    )
                )
                srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                url = f"http://127.0.0.1:{srv.server_address[1]}"
                try:
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(f"{url}/api/admin/traces")
                    self.assertEqual(ctx.exception.code, 401)
                    # Login as admin and confirm bounded trace payload
                    req = urllib.request.Request(
                        f"{url}/api/admin/auth/login",
                        data=json.dumps({"username": "traceadmin", "password": "TracePass!123"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req) as resp:
                        cookie = resp.headers.get("Set-Cookie", "").split(";", 1)[0]
                    req2 = urllib.request.Request(f"{url}/api/admin/traces?limit=5", headers={"Cookie": cookie})
                    with urllib.request.urlopen(req2) as resp2:
                        data = json.loads(resp2.read().decode("utf-8"))
                    self.assertTrue(data["ok"])
                    self.assertEqual(data["returned_count"], 1)
                    assert_trace_export_clean(data)
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                if old_u is None:
                    os.environ.pop("TAMS_ADMIN_USERNAME", None)
                else:
                    os.environ["TAMS_ADMIN_USERNAME"] = old_u
                if old_h is None:
                    os.environ.pop("TAMS_ADMIN_PASSWORD_HASH", None)
                else:
                    os.environ["TAMS_ADMIN_PASSWORD_HASH"] = old_h


if __name__ == "__main__":
    unittest.main()
