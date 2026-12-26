"""Regression tests for the R2 chunk object-key collision fix & retrieval diagnostics."""

from __future__ import annotations

import hashlib
import re
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from recover_local_transfer import recover_local_transfer
from tams.adapters import CloudflareR2Adapter
from tams.contracts import DestinationRef, RemoteObjectRef
from tams.local_store import (
    load_manifest,
    reassemble_file_streaming,
    save_manifest_atomic,
    split_file_streaming,
    verify_reassembled_file,
)
from tams.manifest import ChunkRecord, ChunkState, TransferManifest, TransferState
from tams.multipath_scheduler import (
    RouteDescriptor,
    schedule_download_multipath,
    schedule_upload_multipath,
)


def _make_mock_r2_transport(
    blobs: dict[str, bytes],
    *,
    fail_get_key: dict[str, str] | None = None,
) -> httpx.MockTransport:
    faults = fail_get_key or {}

    async def handler(request: httpx.Request) -> httpx.Response:
        key = request.url.path.split("/test-bucket/", 1)[-1]
        if request.method == "PUT":
            blobs[key] = await request.aread()
            return httpx.Response(200)
        if request.method == "HEAD":
            if key not in blobs:
                return httpx.Response(404)
            return httpx.Response(200, headers={"Content-Length": str(len(blobs[key]))})
        if request.method == "GET" and request.url.params.get("list-type") == "2":
            prefix = request.url.params.get("prefix", "")
            matched = [(k, v) for k, v in blobs.items() if k.startswith(prefix)]
            xml = "<ListBucketResult>" + "".join(
                f"<Contents><Key>{k}</Key><Size>{len(v)}</Size></Contents>" for k, v in matched
            ) + "</ListBucketResult>"
            return httpx.Response(200, text=xml, headers={"Content-Type": "application/xml"})
        if request.method == "GET":
            fault = faults.get(key)
            if fault == "timeout":
                raise httpx.ConnectTimeout("simulated transport timeout")
            if fault == "missing" or key not in blobs:
                return httpx.Response(404)
            return httpx.Response(200, content=blobs[key])
        if request.method == "DELETE":
            blobs.pop(key, None)
            return httpx.Response(204)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


class TestR2CollisionFix(unittest.IsolatedAsyncioTestCase):
    async def test_two_transfers_with_same_chunk_indexes_never_collide(self) -> None:
        blobs: dict[str, bytes] = {}
        dest = DestinationRef(provider="r2", alias="tams-r2-1")
        chunk_sz = 16 * 1024

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            file_a = base / "alpha.bin"
            file_b = base / "beta.bin"
            data_a = b"A" * (chunk_sz * 3 + 500)
            data_b = b"B" * (chunk_sz * 3 + 700)
            file_a.write_bytes(data_a)
            file_b.write_bytes(data_b)

            dir_a, dir_b = base / "tx_a", base / "tx_b"
            mf_a_path, mf_b_path = dir_a / "manifest.json", dir_b / "manifest.json"
            split_file_streaming(file_a, dir_a / "chunks", mf_a_path, chunk_sz, transfer_id="tx-alpha0001")
            split_file_streaming(file_b, dir_b / "chunks", mf_b_path, chunk_sz, transfer_id="tx-beta00002")

            async with httpx.AsyncClient(transport=_make_mock_r2_transport(blobs)) as client:
                async with CloudflareR2Adapter(
                    endpoint_url="https://acct.r2.cloudflarestorage.com",
                    bucket="test-bucket",
                    access_key_id="AKID_TEST",
                    secret_access_key="SECRET_TEST_VALUE",
                    client=client,
                ) as adapter:
                    routes = [RouteDescriptor(dest, adapter)]
                    mf_a, _ = await schedule_upload_multipath(routes, mf_a_path, dir_a / "chunks", num_workers=2)
                    mf_b, _ = await schedule_upload_multipath(routes, mf_b_path, dir_b / "chunks", num_workers=2)

                    keys_a = {r.remote_id for c in mf_a.chunks for r in c.remote_refs}
                    keys_b = {r.remote_id for c in mf_b.chunks for r in c.remote_refs}
                    self.assertEqual(len(keys_a), 4)
                    self.assertEqual(len(keys_b), 4)
                    self.assertEqual(keys_a & keys_b, set())
                    for k in keys_a:
                        self.assertRegex(k, r"^transfers/tx-alpha0001/chunk_\d{8}\.bin$")
                    for k in keys_b:
                        self.assertRegex(k, r"^transfers/tx-beta00002/chunk_\d{8}\.bin$")
                    self.assertEqual(set(blobs.keys()), keys_a | keys_b)

                    # Retrieve both files and verify SHA-256 matches originals
                    await schedule_download_multipath(routes, mf_a_path, dir_a / "dl", num_workers=2)
                    await schedule_download_multipath(routes, mf_b_path, dir_b / "dl", num_workers=2)
                    out_a, out_b = base / "out_a.bin", base / "out_b.bin"
                    done_a = reassemble_file_streaming(mf_a_path, dir_a / "dl", out_a, overwrite=True)
                    done_b = reassemble_file_streaming(mf_b_path, dir_b / "dl", out_b, overwrite=True)
                    self.assertTrue(verify_reassembled_file(done_a, out_a))
                    self.assertTrue(verify_reassembled_file(done_b, out_b))
                    self.assertEqual(hashlib.sha256(out_a.read_bytes()).hexdigest(), hashlib.sha256(data_a).hexdigest())
                    self.assertEqual(hashlib.sha256(out_b.read_bytes()).hexdigest(), hashlib.sha256(data_b).hexdigest())

    async def test_legacy_manifest_key_still_retrieves(self) -> None:
        legacy_key = "tams-chunks/tams-r2-1/chunk_00000003.bin"
        payload = b"legacy-recorded-object-bytes"
        sha = hashlib.sha256(payload).hexdigest()
        blobs = {legacy_key: payload}
        dest = DestinationRef(provider="r2", alias="tams-r2-1")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mf_path = base / "manifest.json"
            mf = TransferManifest(
                transfer_id="tx-legacy001",
                original_filename="legacy.bin",
                size_bytes=len(payload),
                chunk_size_bytes=len(payload),
                chunk_count=1,
                whole_file_sha256=sha,
                state=TransferState.UPLOADED,
                chunks=[
                    ChunkRecord(
                        chunk_id=0,
                        offset=0,
                        size_bytes=len(payload),
                        sha256=sha,
                        state=ChunkState.UPLOADED,
                        attempts=1,
                        remote_refs=[
                            RemoteObjectRef(
                                provider="r2",
                                destination_alias="tams-r2-1",
                                remote_id=legacy_key,
                                size_bytes=len(payload),
                                checksum_sha256=sha,
                                container_id="test-bucket",
                            )
                        ],
                    )
                ],
            )
            save_manifest_atomic(mf, mf_path)

            async with httpx.AsyncClient(transport=_make_mock_r2_transport(blobs)) as client:
                async with CloudflareR2Adapter(
                    endpoint_url="https://acct.r2.cloudflarestorage.com",
                    bucket="test-bucket",
                    access_key_id="AKID_TEST",
                    secret_access_key="SECRET_TEST_VALUE",
                    client=client,
                ) as adapter:
                    routes = [RouteDescriptor(dest, adapter)]
                    await schedule_download_multipath(routes, mf_path, base / "dl", num_workers=1)
                    out = base / "out.bin"
                    done = reassemble_file_streaming(mf_path, base / "dl", out, overwrite=True)
                    self.assertTrue(verify_reassembled_file(done, out))
                    self.assertEqual(out.read_bytes(), payload)

    async def test_retrieval_errors_identify_chunk_provider_and_category(self) -> None:
        dest = DestinationRef(provider="r2", alias="tams-r2-1")
        payload = b"expected-chunk-three-data"
        sha = hashlib.sha256(payload).hexdigest()
        key = "transfers/tx-errtest01/chunk_00000003.bin"

        for label, blobs_init, faults, expected_cat in (
            ("missing", {}, {key: "missing"}, "missing_object"),
            ("corrupt", {key: b"OVERWRITTEN-BY-OTHER-TRANSFER"}, {}, "checksum_mismatch"),
            ("timeout", {key: payload}, {key: "timeout"}, "transport_failure"),
        ):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                mf_path = base / "manifest.json"
                mf = TransferManifest(
                    transfer_id="tx-errtest01",
                    original_filename="err.bin",
                    size_bytes=len(payload),
                    chunk_size_bytes=len(payload),
                    chunk_count=1,
                    whole_file_sha256=sha,
                    state=TransferState.UPLOADED,
                    chunks=[
                        ChunkRecord(
                            chunk_id=3,
                            offset=0,
                            size_bytes=len(payload),
                            sha256=sha,
                            state=ChunkState.UPLOADED,
                            attempts=1,
                            remote_refs=[
                                RemoteObjectRef(
                                    provider="r2",
                                    destination_alias="tams-r2-1",
                                    remote_id=key,
                                    size_bytes=len(payload),
                                    checksum_sha256=sha,
                                    container_id="test-bucket",
                                )
                            ],
                        )
                    ],
                )
                # Adjust chunk_id validation isn't restricted; write JSON cleanly
                save_manifest_atomic(mf, mf_path)

                async with httpx.AsyncClient(transport=_make_mock_r2_transport(dict(blobs_init), fail_get_key=faults)) as client:
                    async with CloudflareR2Adapter(
                        endpoint_url="https://acct.r2.cloudflarestorage.com",
                        bucket="test-bucket",
                        access_key_id="AKID_TEST",
                        secret_access_key="SECRET_TEST_VALUE",
                        client=client,
                    ) as adapter:
                        routes = [RouteDescriptor(dest, adapter)]
                        with self.assertRaises(RuntimeError) as ctx:
                            await schedule_download_multipath(routes, mf_path, base / "dl", num_workers=1)
                        msg = str(ctx.exception)
                        self.assertIn("Chunk 3", msg)
                        self.assertIn("r2:tams-r2-1", msg)
                        self.assertIn(expected_cat, msg)

    def test_local_recovery_script_reconstructs_zip_non_destructively(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src_zip = base / "sample.zip"
            with zipfile.ZipFile(src_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("hello.txt", "hello world\n" * 5000)
                zf.writestr("notes.bin", bytes(range(256)) * 200)
            orig_bytes = src_zip.read_bytes()
            orig_sha = hashlib.sha256(orig_bytes).hexdigest()

            tx_dir = base / "tx-rec"
            mf_path = tx_dir / "manifest.json"
            chunk_sz = max(1024, (len(orig_bytes) // 4) + 1)
            split_file_streaming(src_zip, tx_dir / "chunks", mf_path, chunk_sz, transfer_id="tx-rec00001")
            mf_before = mf_path.read_bytes()

            res = recover_local_transfer(mf_path)
            self.assertTrue(res["ok"])
            self.assertEqual(res["whole_file_sha256"], orig_sha)
            self.assertEqual(res["zip_check"], "ok")
            out_path = Path(res["output_path"])
            self.assertEqual(out_path.read_bytes(), orig_bytes)
            # Manifest untouched!
            self.assertEqual(mf_path.read_bytes(), mf_before)
            self.assertEqual(load_manifest(mf_path).transfer_id, "tx-rec00001")


if __name__ == "__main__":
    unittest.main()
