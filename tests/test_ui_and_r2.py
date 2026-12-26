"""Tests for Cloudflare R2 S3 adapter (mocked SigV4) and Phase 6 UI service."""

from __future__ import annotations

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

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.adapters import CloudflareR2Adapter
from tams.contracts import (
    DestinationRef,
    ProviderErrorCode,
    RateLimitScope,
    StorageProviderAdapter,
)
from tams.ui_service import TransferService, make_handler


class TestCloudflareR2Adapter(unittest.IsolatedAsyncioTestCase):
    async def test_sigv4_crud_and_errors(self) -> None:
        blobs: dict[str, bytes] = {}
        mode = {"status": 0}
        dest = DestinationRef(provider="r2", alias="tams-r2-1")
        payload = b"hello-cloudflare-r2"

        async def handler(request: httpx.Request) -> httpx.Response:
            if mode["status"] == 429:
                return httpx.Response(429, headers={"Retry-After": "2.0"})
            if mode["status"] == 403:
                return httpx.Response(403)
            self.assertIn("AWS4-HMAC-SHA256", request.headers.get("Authorization", ""))
            key = request.url.path.split("/my-bucket/", 1)[-1]
            if request.method == "PUT":
                blobs[key] = await request.aread()
                return httpx.Response(200)
            if request.method == "HEAD":
                if key not in blobs:
                    return httpx.Response(404)
                return httpx.Response(200, headers={"Content-Length": str(len(blobs[key]))})
            if request.method == "GET" and request.url.params.get("list-type") == "2":
                xml = "<ListBucketResult>" + "".join(
                    f"<Contents><Key>{k}</Key><Size>{len(v)}</Size></Contents>" for k, v in blobs.items()
                ) + "</ListBucketResult>"
                return httpx.Response(200, text=xml, headers={"Content-Type": "application/xml"})
            if request.method == "GET":
                if key not in blobs:
                    return httpx.Response(404)
                return httpx.Response(200, content=blobs[key])
            if request.method == "DELETE":
                blobs.pop(key, None)
                return httpx.Response(204)
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with CloudflareR2Adapter(
                endpoint_url="https://acct.r2.cloudflarestorage.com",
                bucket="my-bucket",
                access_key_id="AKID_TEST",
                secret_access_key="SECRET_TEST_VALUE",
                client=client,
            ) as adapter:
                self.assertIsInstance(adapter, StorageProviderAdapter)
                self.assertNotIn("SECRET_TEST_VALUE", repr(adapter))

                up = await adapter.upload(dest, 0, payload)
                self.assertTrue(up.ok)
                assert up.value is not None

                lk = await adapter.lookup(dest, up.value.remote_id)
                self.assertTrue(lk.ok)
                assert lk.value is not None
                self.assertEqual(lk.value.size_bytes, len(payload))

                ls = await adapter.list_objects(dest)
                self.assertTrue(ls.ok)
                assert ls.value is not None
                self.assertEqual(len(ls.value), 1)

                dl = await adapter.download(up.value)
                self.assertTrue(dl.ok)
                self.assertEqual(dl.value, payload)

                blobs[up.value.remote_id] = b"corrupt"
                bad = await adapter.download(up.value)
                self.assertFalse(bad.ok)
                assert bad.error is not None
                self.assertEqual(bad.error.code, ProviderErrorCode.CHECKSUM_MISMATCH)

                de = await adapter.delete(up.value)
                self.assertTrue(de.ok)

                mode["status"] = 429
                r429 = await adapter.upload(dest, 1, b"x")
                self.assertTrue(r429.is_rate_limited)
                self.assertEqual(r429.retry_after, 2.0)
                self.assertEqual(r429.rate_limit_scope, RateLimitScope.GLOBAL)

                mode["status"] = 403
                r403 = await adapter.upload(dest, 2, b"x")
                assert r403.error is not None
                self.assertEqual(r403.error.code, ProviderErrorCode.AUTH_ERROR)


class TestUIServiceWiring(unittest.TestCase):
    def test_end_to_end_verified_transfer_via_http_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing_config.json",
                db_path=base / "history.db",
                work_dir=base / "runs",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{port}"
                # 1. HTML loads
                html = urllib.request.urlopen(f"{base_url}/").read().decode("utf-8")
                self.assertIn("TAMS — Local Multipath Transfer Console", html)

                # 2. Destinations endpoint returns secret-free aliases
                dest_json = json.loads(urllib.request.urlopen(f"{base_url}/api/destinations").read().decode("utf-8"))
                self.assertTrue(len(dest_json["destinations"]) >= 3)

                # 3. Stage a 512 KiB file and run end-to-end verified transfer across mock routes
                req_stage = urllib.request.Request(
                    f"{base_url}/api/upload_file",
                    data=json.dumps({"filename": "ui_test.bin", "size_bytes": 512 * 1024}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                staged = json.loads(urllib.request.urlopen(req_stage).read().decode("utf-8"))
                self.assertTrue(staged["ok"])

                req_start = urllib.request.Request(
                    f"{base_url}/api/start",
                    data=json.dumps({
                        "source_path": staged["source_path"],
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2", "mock:tams-mock-3"],
                        "policy": "tams",
                        "chunk_size_bytes": 128 * 1024,
                        "verify_round_trip": True,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                started = json.loads(urllib.request.urlopen(req_start).read().decode("utf-8"))
                self.assertTrue(started["ok"])

                # 4. Poll until verified
                status = {}
                for _ in range(50):
                    status = json.loads(urllib.request.urlopen(f"{base_url}/api/status").read().decode("utf-8"))
                    if status.get("state") in ("verified", "failed", "cancelled"):
                        break
                    time.sleep(0.1)

                self.assertEqual(status.get("state"), "verified")
                self.assertTrue(status.get("verified"))
                self.assertEqual(status.get("bytes_uploaded"), 512 * 1024)
                self.assertEqual(status.get("bytes_downloaded"), 512 * 1024)
                self.assertEqual(status.get("bytes_verified"), 512 * 1024)
                self.assertEqual(len(status.get("per_destination_chunks", {})), 3)

                # 5. History catalog persisted
                hist = json.loads(urllib.request.urlopen(f"{base_url}/api/history").read().decode("utf-8"))
                self.assertEqual(len(hist["transfers"]), 1)
                self.assertEqual(hist["transfers"][0]["state"], "verified")
                self.assertEqual(
                    hist["transfers"][0]["whole_file_sha256"],
                    hashlib.sha256(Path(staged["source_path"]).read_bytes()).hexdigest(),
                )
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
