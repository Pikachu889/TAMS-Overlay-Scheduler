"""Mocked unit tests for Phase 4 Discord/Telegram adapters, retries, and resume."""

from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.adapters import (
    DiscordWebhookAdapter,
    RetryPolicy,
    TelegramBotAdapter,
    execute_with_retry,
)
from tams.contracts import (
    DestinationRef,
    ProviderErrorCode,
    RateLimitScope,
    StorageProviderAdapter,
)
from tams.local_store import (
    load_manifest,
    reassemble_file_streaming,
    split_file_streaming,
)
from tams.manifest import ChunkState, TransferState
from tams.transfer_engine import download_chunks_durable, upload_chunks_durable


class TestDiscordAdapter(unittest.IsolatedAsyncioTestCase):
    async def test_protocol_and_roundtrip_and_redaction(self) -> None:
        wh = "https://discord.com/api/webhooks/111/secret-token-xyz"
        dest = DestinationRef(provider="discord", alias="tams-test-1")
        payload = b"hello-discord-chunk"
        stored: dict[str, bytes] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "POST" and path == "/api/webhooks/111/secret-token-xyz":
                stored["m1"] = payload
                return httpx.Response(
                    200,
                    headers={
                        "X-RateLimit-Bucket": "bkt-1",
                        "X-RateLimit-Limit": "5",
                        "X-RateLimit-Remaining": "4",
                        "X-RateLimit-Reset-After": "1.0",
                    },
                    json={
                        "id": "m1",
                        "channel_id": "ch-1",
                        "attachments": [{"size": len(payload), "url": "https://cdn.example.invalid/m1"}],
                    },
                )
            if request.method == "GET" and path.endswith("/messages/m1"):
                return httpx.Response(
                    200,
                    headers={"X-RateLimit-Bucket": "bkt-1", "X-RateLimit-Remaining": "3"},
                    json={
                        "id": "m1",
                        "channel_id": "ch-1",
                        "attachments": [{"size": len(payload), "url": "https://cdn.example.invalid/m1"}],
                    },
                )
            if request.method == "GET" and request.url.host == "cdn.example.invalid":
                return httpx.Response(200, content=stored["m1"])
            if request.method == "DELETE" and path.endswith("/messages/m1"):
                return httpx.Response(204, headers={"X-RateLimit-Bucket": "bkt-1"})
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with DiscordWebhookAdapter({"tams-test-1": wh}, client=client) as adapter:
                self.assertIsInstance(adapter, StorageProviderAdapter)
                self.assertNotIn("secret-token-xyz", repr(adapter))
                self.assertFalse(adapter.capabilities.supports_list)

                up = await adapter.upload(dest, 0, payload)
                self.assertTrue(up.ok)
                assert up.value is not None
                self.assertEqual(up.value.remote_id, "m1")
                self.assertEqual(up.rate_limit_scope, RateLimitScope.PER_DESTINATION)
                self.assertNotIn("secret-token-xyz", repr(up.value))

                lk = await adapter.lookup(dest, "m1")
                self.assertTrue(lk.ok)

                ls = await adapter.list_objects(dest)
                self.assertFalse(ls.ok)
                assert ls.error is not None
                self.assertEqual(ls.error.code, ProviderErrorCode.UNSUPPORTED)

                dl = await adapter.download(up.value)
                self.assertTrue(dl.ok)
                self.assertEqual(dl.value, payload)

                # Corrupt download triggers CHECKSUM_MISMATCH
                stored["m1"] = b"corrupted-bytes"
                dl_bad = await adapter.download(up.value)
                self.assertFalse(dl_bad.ok)
                assert dl_bad.error is not None
                self.assertEqual(dl_bad.error.code, ProviderErrorCode.CHECKSUM_MISMATCH)

                de = await adapter.delete(up.value)
                self.assertTrue(de.ok)

    async def test_error_normalization_and_global_429(self) -> None:
        wh = "https://discord.com/api/webhooks/222/secret-abc"
        dest = DestinationRef(provider="discord", alias="tams-test-1")
        mode = {"status": 429}

        def handler(request: httpx.Request) -> httpx.Response:
            st = mode["status"]
            if st == 0:
                raise httpx.ConnectTimeout("timeout")
            if st == 429:
                return httpx.Response(
                    429,
                    headers={"X-RateLimit-Scope": "global", "Retry-After": "1.5"},
                    json={"retry_after": 1.75},
                )
            return httpx.Response(st)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with DiscordWebhookAdapter({"tams-test-1": wh}, client=client) as adapter:
                r429 = await adapter.upload(dest, 0, b"x")
                self.assertTrue(r429.is_rate_limited)
                self.assertEqual(r429.retry_after, 1.75)
                self.assertEqual(r429.rate_limit_scope, RateLimitScope.GLOBAL)

                for status, expected in (
                    (403, ProviderErrorCode.AUTH_ERROR),
                    (404, ProviderErrorCode.NOT_FOUND),
                    (413, ProviderErrorCode.PAYLOAD_TOO_LARGE),
                    (503, ProviderErrorCode.SERVER_ERROR),
                    (0, ProviderErrorCode.TIMEOUT),
                ):
                    mode["status"] = status
                    res = await adapter.upload(dest, 0, b"x")
                    self.assertFalse(res.ok)
                    assert res.error is not None
                    self.assertEqual(res.error.code, expected)


class TestTelegramAdapter(unittest.IsolatedAsyncioTestCase):
    async def test_roundtrip_and_429_and_redaction(self) -> None:
        token = "123456:SECRET_TG_TOKEN"
        dest = DestinationRef(provider="telegram", alias="tams-test-1")
        payload = b"hello-telegram-chunk"
        stored: dict[str, bytes] = {}
        fail_mode: dict[str, int] = {"status": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if fail_mode["status"] == 429:
                return httpx.Response(
                    429,
                    json={"ok": False, "description": f"Too Many Requests {token}", "parameters": {"retry_after": 3}},
                )
            if fail_mode["status"] == 401:
                return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})
            if fail_mode["status"] == -1:
                raise httpx.ConnectTimeout("timed out")

            path = request.url.path
            if path.endswith("/sendDocument"):
                stored["tg_f1"] = payload
                return httpx.Response(
                    200,
                    json={"ok": True, "result": {"message_id": 42, "document": {"file_id": "tg_f1", "file_size": len(payload)}}},
                )
            if path.endswith("/getFile"):
                return httpx.Response(
                    200,
                    json={"ok": True, "result": {"file_id": "tg_f1", "file_size": len(payload), "file_path": "documents/f1.bin"}},
                )
            if "/file/bot" in path:
                return httpx.Response(200, content=stored["tg_f1"])
            if path.endswith("/deleteMessage"):
                return httpx.Response(200, json={"ok": True, "result": True})
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with TelegramBotAdapter(token, {"tams-test-1": "-100123"}, client=client) as adapter:
                self.assertIsInstance(adapter, StorageProviderAdapter)
                self.assertNotIn(token, repr(adapter))
                self.assertFalse(adapter.capabilities.supports_list)

                up = await adapter.upload(dest, 0, payload)
                self.assertTrue(up.ok)
                assert up.value is not None
                self.assertEqual(up.value.remote_id, "tg_f1")
                self.assertEqual(up.value.container_id, "42")

                lk = await adapter.lookup(dest, "tg_f1")
                self.assertTrue(lk.ok)

                ls = await adapter.list_objects(dest)
                self.assertFalse(ls.ok)
                assert ls.error is not None
                self.assertEqual(ls.error.code, ProviderErrorCode.UNSUPPORTED)

                dl = await adapter.download(up.value)
                self.assertTrue(dl.ok)
                self.assertEqual(dl.value, payload)

                stored["tg_f1"] = b"bad"
                dl_bad = await adapter.download(up.value)
                self.assertFalse(dl_bad.ok)
                assert dl_bad.error is not None
                self.assertEqual(dl_bad.error.code, ProviderErrorCode.CHECKSUM_MISMATCH)

                de = await adapter.delete(up.value)
                self.assertTrue(de.ok)

                fail_mode["status"] = 429
                r429 = await adapter.upload(dest, 0, payload)
                self.assertTrue(r429.is_rate_limited)
                self.assertEqual(r429.retry_after, 3.0)
                self.assertEqual(r429.rate_limit_scope, RateLimitScope.GLOBAL)
                assert r429.error is not None
                self.assertNotIn(token, r429.error.message)

                fail_mode["status"] = 401
                r401 = await adapter.upload(dest, 0, payload)
                assert r401.error is not None
                self.assertEqual(r401.error.code, ProviderErrorCode.AUTH_ERROR)

                fail_mode["status"] = -1
                rto = await adapter.upload(dest, 0, payload)
                assert rto.error is not None
                self.assertEqual(rto.error.code, ProviderErrorCode.TIMEOUT)


class TestRetryAndDurableResume(unittest.IsolatedAsyncioTestCase):
    async def test_bounded_retry_honors_retry_after(self) -> None:
        wh = "https://discord.com/api/webhooks/333/secret"
        dest = DestinationRef(provider="discord", alias="tams-test-1")
        calls = {"n": 0}
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] < 3:
                return httpx.Response(429, json={"retry_after": 0.75})
            return httpx.Response(
                200,
                json={"id": "ok-1", "channel_id": "c1", "attachments": [{"size": 3, "url": "https://cdn.example.invalid/1"}]},
            )

        async def fake_sleep(s: float) -> None:
            sleeps.append(s)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            async with DiscordWebhookAdapter({"tams-test-1": wh}, client=client) as adapter:
                res, attempts = await execute_with_retry(
                    lambda: adapter.upload(dest, 0, b"abc"),
                    policy=RetryPolicy(max_attempts=4),
                    sleep_fn=fake_sleep,
                )
        self.assertTrue(res.ok)
        self.assertEqual(attempts, 3)
        self.assertEqual(sleeps, [0.75, 0.75])

    async def test_crash_resume_skips_uploaded_chunks(self) -> None:
        wh = "https://discord.com/api/webhooks/444/secret"
        dest = DestinationRef(provider="discord", alias="tams-test-1")
        payload = bytes((i * 17) % 256 for i in range(9000))
        remote_blobs: dict[str, bytes] = {}
        upload_calls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "POST":
                body = await request.aread()
                # Extract raw payload from multipart body
                idx = len(remote_blobs)
                msg_id = f"msg-{idx}"
                # Find chunk file name in multipart body to map accurately
                upload_calls.append(msg_id)
                start = body.find(b"\r\n\r\n") + 4
                end = body.rfind(b"\r\n--")
                remote_blobs[msg_id] = body[start:end]
                return httpx.Response(
                    200,
                    json={
                        "id": msg_id,
                        "channel_id": "ch-1",
                        "attachments": [{"size": len(remote_blobs[msg_id]), "url": f"https://cdn.example.invalid/{msg_id}"}],
                    },
                )
            if request.method == "GET" and "/messages/" in path:
                msg_id = path.rsplit("/", 1)[-1]
                return httpx.Response(
                    200,
                    json={
                        "id": msg_id,
                        "channel_id": "ch-1",
                        "attachments": [{"size": len(remote_blobs[msg_id]), "url": f"https://cdn.example.invalid/{msg_id}"}],
                    },
                )
            if request.method == "GET" and request.url.host == "cdn.example.invalid":
                msg_id = path.lstrip("/")
                return httpx.Response(200, content=remote_blobs[msg_id])
            return httpx.Response(404)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "source.bin"
            chunks_dir = base / "chunks"
            dl_chunks_dir = base / "dl_chunks"
            mf = base / "manifest.json"
            out = base / "restored.bin"
            src.write_bytes(payload)

            split_file_streaming(src, chunks_dir, mf, 2500)  # 4 chunks

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                async with DiscordWebhookAdapter({"tams-test-1": wh}, client=client) as adapter:
                    # Simulate crash after 2 chunks
                    partial = await upload_chunks_durable(adapter, dest, mf, chunks_dir, max_chunks=2)
                    self.assertEqual(partial.state, TransferState.INTERRUPTED)
                    self.assertEqual(len(upload_calls), 2)

                    # Resume from persisted manifest
                    finished = await upload_chunks_durable(adapter, dest, mf, chunks_dir)
                    self.assertEqual(finished.state, TransferState.UPLOADED)
                    self.assertEqual(len(upload_calls), 4)  # chunks 0,1 NOT re-sent!
                    for rec in finished.chunks:
                        self.assertEqual(rec.state, ChunkState.UPLOADED)
                        self.assertEqual(len(rec.remote_refs), 1)

                    await download_chunks_durable(adapter, mf, dl_chunks_dir)

            done = reassemble_file_streaming(mf, dl_chunks_dir, out)
            self.assertEqual(done.state, TransferState.VERIFIED)
            self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), hashlib.sha256(payload).hexdigest())


if __name__ == "__main__":
    unittest.main()
