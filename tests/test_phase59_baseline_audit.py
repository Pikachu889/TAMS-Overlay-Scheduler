"""Phase 59 tests: preserved tams_original policy, invalid policy rejection, and audit report."""

from __future__ import annotations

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
from tams.security import redact_secrets


class _SimpleMockAdapter:
    def __init__(self, provider: str = "mock") -> None:
        self.provider = provider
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
        now = time.time()
        rid = f"{self.provider}-{destination.alias}-c{chunk_id}"
        self.store[rid] = data
        rl = RateLimitInfo(limit=10, remaining=9, reset_after=1.0, scope=RateLimitScope.PER_DESTINATION)
        ref = RemoteObjectRef(
            provider=self.provider,
            destination_alias=destination.alias,
            remote_id=rid,
            size_bytes=len(data),
            checksum_sha256=hashlib.sha256(data).hexdigest(),
        )
        return ProviderResult(
            ProviderOperation.UPLOAD, destination, True, now, now, 0.5,
            value=ref, bytes_transferred=len(data), status_code=200, rate_limit=rl,
        )

    async def lookup(self, destination: DestinationRef, remote_id: str):
        raise NotImplementedError

    async def list_objects(self, destination: DestinationRef, *, limit: int = 100, cursor: str | None = None):
        raise NotImplementedError

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        now = time.time()
        dest = DestinationRef(self.provider, remote_ref.destination_alias)
        data = self.store.get(remote_ref.remote_id)
        if data is None:
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, now, now, 0.5, status_code=404)
        return ProviderResult(
            ProviderOperation.DOWNLOAD, dest, True, now, now, 0.5,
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


class TestPhase59BaselineAudit(unittest.IsolatedAsyncioTestCase):
    async def test_tams_original_preserved_and_verified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "payload.bin"
            payload = b"phase59-baseline-check-" * 4000
            src.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()

            adapter = _SimpleMockAdapter("mock")
            routes = [
                RouteDescriptor(DestinationRef("mock", "m1"), adapter),
                RouteDescriptor(DestinationRef("mock", "m2"), adapter),
            ]
            cdir = base / "chunks"
            dldir = base / "dl"
            mf = base / "manifest.json"
            out = base / "verified.bin"

            split_file_streaming(src, cdir, mf, 16 * 1024)
            _, up_sum = await schedule_upload_multipath(
                routes, mf, cdir, policy="tams_original", num_workers=2
            )
            self.assertEqual(up_sum.policy, "tams_original")
            self.assertEqual(up_sum.bytes_uploaded, len(payload))
            self.assertEqual(up_sum.completed_chunks, up_sum.total_chunks)

            _, dl_sum = await schedule_download_multipath(routes, mf, dldir, num_workers=2)
            done = reassemble_file_streaming(mf, dldir, out)
            self.assertTrue(verify_reassembled_file(done, out))
            self.assertEqual(done.state, TransferState.VERIFIED)
            self.assertEqual(hashlib.sha256(out.read_bytes()).hexdigest(), expected_sha)
            self.assertEqual(dl_sum.bytes_verified, len(payload))

    async def test_invalid_policy_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "tiny.bin"
            src.write_bytes(b"abc")
            mf = base / "manifest.json"
            cdir = base / "chunks"
            split_file_streaming(src, cdir, mf, 1024)
            routes = [RouteDescriptor(DestinationRef("mock", "m1"), _SimpleMockAdapter("mock"))]
            with self.assertRaises(ValueError):
                await schedule_upload_multipath(
                    routes, mf, cdir, policy="not_a_policy"  # type: ignore[arg-type]
                )

    def test_audit_report_exists_and_is_secret_free(self) -> None:
        audit_path = ROOT / "docs" / "phase59_scheduler_audit.md"
        self.assertTrue(audit_path.is_file())
        text = audit_path.read_text(encoding="utf-8")
        self.assertEqual(redact_secrets(text), text)
        for heading in (
            "## 1. Repository & Adapter State Verified",
            "## 2. Current Scheduler Architecture & Algorithms",
            "## 3. Documented Algorithmic & Telemetry Limitations",
            "## 4. Existing Tests & Experimental Gaps",
            "## 5. Reproducible Baseline Commands & Measured Results",
            "tams_original",
            "SeaweedFS",
        ):
            self.assertIn(heading, text)


if __name__ == "__main__":
    unittest.main()
