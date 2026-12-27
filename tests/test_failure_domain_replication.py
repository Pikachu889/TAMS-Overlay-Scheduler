"""Part 4 regression tests: failure-domain-aware provider-diverse replication & recovery."""

from __future__ import annotations

import asyncio
import hashlib
import sys
import tempfile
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
    RemoteObjectRef,
)
from tams.local_store import load_manifest, reassemble_file_streaming, split_file_streaming
from tams.multipath_scheduler import (
    RouteDescriptor,
    schedule_download_multipath,
    schedule_upload_multipath,
)
from tams.replication import analyze_manifest_diversity, evaluate_placement_coverage


class _MemProviderAdapter:
    def __init__(self, provider: str, *, fail_upload: bool = False, unavailable: bool = False, max_chunk_bytes: int = 16 * 1024 * 1024) -> None:
        self.provider = provider
        self.fail_upload = fail_upload
        self.unavailable = unavailable
        self.max_chunk_bytes = max_chunk_bytes
        self.blobs: dict[str, bytes] = {}
        self.uploads = 0

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=False,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self.max_chunk_bytes,
        )

    async def upload(self, destination: DestinationRef, chunk_id: int, data: bytes, *, filename: str | None = None, transfer_id: str | None = None):
        now = 0.0
        self.uploads += 1
        if self.fail_upload or self.unavailable:
            return ProviderResult(ProviderOperation.UPLOAD, destination, False, now, now, 1.0, status_code=503, error=ProviderError(ProviderErrorCode.SERVER_ERROR, "Upload failed", True, 503))
        rid = f"{transfer_id or 't'}-{destination.alias}-{chunk_id}"
        self.blobs[rid] = data
        return ProviderResult(
            ProviderOperation.UPLOAD,
            destination,
            True,
            now,
            now,
            1.0,
            value=RemoteObjectRef(self.provider, destination.alias, rid, size_bytes=len(data), checksum_sha256=hashlib.sha256(data).hexdigest()),
            bytes_transferred=len(data),
            status_code=200,
        )

    async def download(self, remote_ref: RemoteObjectRef):
        now = 0.0
        dest = DestinationRef(remote_ref.provider, remote_ref.destination_alias)
        if self.unavailable:
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, now, now, 1.0, status_code=503, error=ProviderError(ProviderErrorCode.SERVER_ERROR, "Provider unavailable", True, 503))
        blob = self.blobs.get(remote_ref.remote_id)
        if blob is None:
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, now, now, 1.0, status_code=404, error=ProviderError(ProviderErrorCode.NOT_FOUND, "Missing", False, 404))
        return ProviderResult(ProviderOperation.DOWNLOAD, dest, True, now, now, 1.0, value=blob, bytes_transferred=len(blob), status_code=200)


class TestFailureDomainReplication(unittest.TestCase):
    def test_two_aliases_same_provider_rejected_before_upload(self) -> None:
        cov = evaluate_placement_coverage(
            [
                {"provider": "discord", "alias": "tams-test-1", "via_relay": False},
                {"provider": "discord", "alias": "tams-test-2", "via_relay": False},
            ],
            replication_factor=2,
            replication_policy="provider_diverse",
        )
        self.assertFalse(cov["satisfiable"])
        self.assertEqual(cov["storage_domain_count"], 1)
        self.assertIsNotNone(cov["blocking_error"])

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "f.bin"
            src.write_bytes(b"SAME-PROV-" * 5000)
            split_file_streaming(src, base / "chunks", base / "mf.json", 32 * 1024, transfer_id="tx-same")
            ad = _MemProviderAdapter("discord")
            routes = [
                RouteDescriptor(DestinationRef("discord", "tams-test-1"), ad),
                RouteDescriptor(DestinationRef("discord", "tams-test-2"), ad),
            ]
            with self.assertRaises(ValueError):
                asyncio.run(schedule_upload_multipath(routes, base / "mf.json", base / "chunks", replication_factor=2, replication_policy="provider_diverse"))
            self.assertEqual(ad.uploads, 0, "Must fail before uploading any chunks")

    def test_insufficient_domains_due_to_chunk_cap_rejected_before_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "big.bin"
            src.write_bytes(b"BIG-" * 3000)
            split_file_streaming(src, base / "chunks", base / "mf.json", 12 * 1024, transfer_id="tx-cap")
            ad_d = _MemProviderAdapter("discord", max_chunk_bytes=8 * 1024)
            ad_r = _MemProviderAdapter("r2", max_chunk_bytes=16 * 1024)
            routes = [
                RouteDescriptor(DestinationRef("discord", "d1"), ad_d),
                RouteDescriptor(DestinationRef("r2", "r1"), ad_r),
            ]
            with self.assertRaises(ValueError):
                asyncio.run(schedule_upload_multipath(routes, base / "mf.json", base / "chunks", replication_factor=2, replication_policy="provider_diverse"))
            self.assertEqual(ad_d.uploads, 0)
            self.assertEqual(ad_r.uploads, 0)

    def test_two_providers_survive_each_provider_outage_in_turn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data = b"DIVERSE-RECOVERY-" * 6000
            expected_sha = hashlib.sha256(data).hexdigest()
            src = base / "data.bin"
            src.write_bytes(data)
            split_file_streaming(src, base / "chunks", base / "mf.json", 32 * 1024, transfer_id="tx-div")
            ad_d = _MemProviderAdapter("discord")
            ad_r = _MemProviderAdapter("r2")
            routes = [
                RouteDescriptor(DestinationRef("discord", "tams-test-1"), ad_d),
                RouteDescriptor(DestinationRef("r2", "tams-r2-1"), ad_r),
            ]
            mf, _ = asyncio.run(schedule_upload_multipath(routes, base / "mf.json", base / "chunks", policy="tams", replication_factor=2, replication_policy="provider_diverse"))
            div = analyze_manifest_diversity(mf)
            self.assertTrue(div["survives_any_single_provider_outage"])
            self.assertEqual(div["min_distinct_providers"], 2)

            # Reconstruct with Discord down, then with R2 down
            for down_name, down_ad, up_ad in (("discord", ad_d, ad_r), ("r2", ad_r, ad_d)):
                with self.subTest(unavailable_provider=down_name):
                    down_ad.unavailable = True
                    up_ad.unavailable = False
                    dl_dir = base / f"dl_{down_name}"
                    out_file = base / f"out_{down_name}.bin"
                    asyncio.run(schedule_download_multipath(routes, base / "mf.json", dl_dir, num_workers=2, selection_strategy="adaptive", default_retry_delay=0.01))
                    reassemble_file_streaming(base / "mf.json", dl_dir, out_file, overwrite=True)
                    self.assertEqual(hashlib.sha256(out_file.read_bytes()).hexdigest(), expected_sha)

    def test_failed_placement_reroutes_to_third_provider_and_counts_only_confirmed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "data.bin"
            src.write_bytes(b"REROUTE-" * 4000)
            split_file_streaming(src, base / "chunks", base / "mf.json", 32 * 1024, transfer_id="tx-rr3")
            ad_d = _MemProviderAdapter("discord", fail_upload=True)
            ad_r = _MemProviderAdapter("r2")
            ad_t = _MemProviderAdapter("telegram")
            routes = [
                RouteDescriptor(DestinationRef("discord", "d1"), ad_d),
                RouteDescriptor(DestinationRef("r2", "r1"), ad_r),
                RouteDescriptor(DestinationRef("telegram", "t1"), ad_t),
            ]
            mf, _ = asyncio.run(schedule_upload_multipath(routes, base / "mf.json", base / "chunks", policy="tams", replication_factor=2, replication_policy="provider_diverse", default_retry_delay=0.01))
            div = analyze_manifest_diversity(mf)
            self.assertTrue(div["survives_any_single_provider_outage"])
            self.assertEqual(set(div["providers_present"]), {"r2", "telegram"})

    def test_shared_relay_reports_storage_vs_access_domain_separation(self) -> None:
        cov = evaluate_placement_coverage(
            [
                {"provider": "discord", "alias": "tams-test-1", "via_relay": True},
                {"provider": "r2", "alias": "tams-r2-1", "via_relay": True},
            ],
            replication_factor=2,
            replication_policy="provider_diverse",
            relay_url="https://relay.example.com",
        )
        self.assertTrue(cov["satisfiable"])
        self.assertEqual(cov["storage_domain_count"], 2)
        self.assertEqual(cov["access_domain_count"], 1)
        self.assertTrue(cov["shared_relay_risk"])

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "data.bin"
            src.write_bytes(b"SHARED-RELAY-" * 1000)
            split_file_streaming(src, base / "chunks", base / "mf.json", 16 * 1024, transfer_id="tx-sr")
            ad_d = _MemProviderAdapter("discord")
            ad_r = _MemProviderAdapter("r2")
            routes = [
                RouteDescriptor(DestinationRef("discord", "d1"), ad_d),
                RouteDescriptor(DestinationRef("r2", "r1"), ad_r),
            ]
            mf, _ = asyncio.run(schedule_upload_multipath(routes, base / "mf.json", base / "chunks", replication_factor=2, replication_policy="provider_diverse"))
            access_map = {"discord:d1": "relay:https://relay.example.com", "r2:r1": "relay:https://relay.example.com"}
            div = analyze_manifest_diversity(mf, route_access_map=access_map)
            self.assertTrue(div["survives_any_single_provider_outage"])
            self.assertTrue(div["shared_relay_single_point_of_failure"])

            # Losing the shared relay breaks both providers simultaneously
            ad_d.unavailable = True
            ad_r.unavailable = True
            with self.assertRaises(RuntimeError):
                asyncio.run(schedule_download_multipath(routes, base / "mf.json", base / "dl_down", default_retry_delay=0.01, max_total_attempts_per_chunk=2))

            # Recovery once relay returns
            ad_d.unavailable = False
            ad_r.unavailable = False
            asyncio.run(schedule_download_multipath(routes, base / "mf.json", base / "dl_up", default_retry_delay=0.01))
            reassemble_file_streaming(base / "mf.json", base / "dl_up", base / "out.bin", overwrite=True)
            self.assertEqual(hashlib.sha256((base / "out.bin").read_bytes()).hexdigest(), hashlib.sha256(src.read_bytes()).hexdigest())

    def test_legacy_single_copy_manifest_reports_honest_diversity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "legacy.bin"
            src.write_bytes(b"LEGACY-" * 1000)
            split_file_streaming(src, base / "chunks", base / "mf.json", 16 * 1024, transfer_id="tx-leg")
            ad_r = _MemProviderAdapter("r2")
            routes = [RouteDescriptor(DestinationRef("r2", "r1"), ad_r)]
            asyncio.run(schedule_upload_multipath(routes, base / "mf.json", base / "chunks", replication_factor=1))
            mf = load_manifest(base / "mf.json")
            div = analyze_manifest_diversity(mf)
            self.assertEqual(div["min_confirmed_replicas"], 1)
            self.assertEqual(div["min_distinct_providers"], 1)
            self.assertFalse(div["survives_any_single_provider_outage"])


if __name__ == "__main__":
    unittest.main()
