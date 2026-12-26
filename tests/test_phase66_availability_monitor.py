"""Phase 66 tests: File Availability Monitor (per-chunk, partial, temp errors, 429 cooldown, stale, schedule, API)."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.availability_monitor import (
    METADATA_CHECK_NOTE,
    ProviderRateGuard,
    is_check_stale,
    probe_manifest_availability,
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
from tams.manifest import ChunkRecord, ChunkState, TransferManifest, TransferState
from tams.multipath_scheduler import RouteDescriptor
from tams.security import redact_secrets
from tams.settings import SettingsStore
from tams.ui_service import TransferService, make_handler


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t


class _FakeLookupAdapter:
    def __init__(
        self,
        provider: str,
        responses: dict[str, ProviderResult],
        *,
        supports_lookup: bool = True,
    ) -> None:
        self._provider = provider
        self._responses = responses
        self._supports_lookup = supports_lookup
        self.calls: list[str] = []

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self._provider,
            supports_upload=True,
            supports_lookup=self._supports_lookup,
            supports_list=False,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=16 * 1024 * 1024,
        )

    async def lookup(self, destination: DestinationRef, remote_id: str) -> ProviderResult:
        self.calls.append(remote_id)
        return self._responses[remote_id]


def _make_manifest(transfer_id: str, chunk_refs: list[tuple[int, str, str, str] | None]) -> TransferManifest:
    chunks: list[ChunkRecord] = []
    for idx, spec in enumerate(chunk_refs):
        refs = []
        if spec is not None:
            cid, prov, alias, rid = spec
            refs = [
                RemoteObjectRef(
                    provider=prov,
                    destination_alias=alias,
                    remote_id=rid,
                    size_bytes=1024,
                    checksum_sha256="a" * 64,
                )
            ]
        chunks.append(
            ChunkRecord(
                chunk_id=idx,
                offset=idx * 1024,
                size_bytes=1024,
                sha256="a" * 64,
                state=ChunkState.UPLOADED,
                remote_refs=refs,
            )
        )
    return TransferManifest(
        transfer_id=transfer_id,
        original_filename="sample.bin",
        size_bytes=len(chunk_refs) * 1024,
        mime_hint="application/octet-stream",
        chunk_size_bytes=1024,
        chunk_count=len(chunk_refs),
        whole_file_sha256="b" * 64,
        state=TransferState.UPLOADED,
        chunks=chunks,
    )


def _ok_res() -> ProviderResult:
    return ProviderResult(
        operation=ProviderOperation.LOOKUP,
        destination=DestinationRef("mock", "d1"),
        ok=True,
        status_code=200,
        dispatch_ts=1.0,
        complete_ts=1.01,
        latency_ms=10.0,
    )


def _err_res(
    code: ProviderErrorCode,
    status: int,
    msg: str,
    *,
    retry_after: float | None = None,
    scope: RateLimitScope = RateLimitScope.PER_DESTINATION,
) -> ProviderResult:
    rl = (
        RateLimitInfo(retry_after=retry_after, scope=scope)
        if retry_after is not None or code == ProviderErrorCode.RATE_LIMITED
        else None
    )
    return ProviderResult(
        operation=ProviderOperation.LOOKUP,
        destination=DestinationRef("mock", "d1"),
        ok=False,
        status_code=status,
        dispatch_ts=1.0,
        complete_ts=1.01,
        latency_ms=10.0,
        error=ProviderError(code=code, message=msg, status_code=status, rate_limit=rl),
        rate_limit=rl,
    )


class TestPhase66AvailabilityMonitor(unittest.TestCase):
    def test_partial_unavailable_temporary_and_unsupported_probe_states(self) -> None:
        # 1) Partial availability (1 available, 1 missing/404)
        mf_partial = _make_manifest(
            "tx-partial",
            [(0, "mock", "d1", "r0"), (1, "mock", "d1", "r1")],
        )
        ad_partial = _FakeLookupAdapter(
            "mock",
            {"r0": _ok_res(), "r1": _err_res(ProviderErrorCode.NOT_FOUND, 404, "missing")},
        )
        rm_partial = {"mock:d1": RouteDescriptor(DestinationRef("mock", "d1"), ad_partial)}
        res_partial = asyncio.run(probe_manifest_availability(mf_partial, rm_partial))
        self.assertEqual(res_partial["availability_state"], "partially_available")
        self.assertEqual(res_partial["monitor_status"], "partially_available")
        self.assertEqual(res_partial["check_type"], "metadata_only")
        self.assertFalse(res_partial["integrity_verified_by_check"])
        self.assertEqual(res_partial["integrity_note"], METADATA_CHECK_NOTE)
        self.assertEqual([c["status"] for c in res_partial["chunks"]], ["available", "unavailable"])

        # 2) Temporary error only -> indeterminate (unknown), never falsely unavailable
        mf_temp = _make_manifest("tx-temp", [(0, "mock", "d1", "r0")])
        ad_temp = _FakeLookupAdapter(
            "mock",
            {"r0": _err_res(ProviderErrorCode.TIMEOUT, 0, "timed out")},
        )
        res_temp = asyncio.run(
            probe_manifest_availability(mf_temp, {"mock:d1": RouteDescriptor(DestinationRef("mock", "d1"), ad_temp)})
        )
        self.assertEqual(res_temp["availability_state"], "unknown")
        self.assertEqual(res_temp["monitor_status"], "indeterminate")
        self.assertEqual(res_temp["chunks"][0]["status"], "temporary_error")
        self.assertIn("Temporary", res_temp["chunks"][0]["message"])

        # 3) Unsupported lookup capability
        mf_unsup = _make_manifest("tx-unsup", [(0, "discord", "c1", "m0")])
        ad_unsup = _FakeLookupAdapter("discord", {}, supports_lookup=False)
        res_unsup = asyncio.run(
            probe_manifest_availability(
                mf_unsup,
                {"discord:c1": RouteDescriptor(DestinationRef("discord", "c1"), ad_unsup)},
            )
        )
        self.assertEqual(res_unsup["availability_state"], "unknown")
        self.assertEqual(res_unsup["monitor_status"], "indeterminate")
        self.assertEqual(res_unsup["chunks"][0]["status"], "unsupported")
        self.assertEqual(res_unsup["unsupported_providers"], ["discord"])
        self.assertEqual(res_unsup["probes_executed"], 0)

    def test_rate_guard_respects_per_destination_and_global_cooldowns(self) -> None:
        clk = _FakeClock(50.0)
        guard = ProviderRateGuard(clock=clk)

        # Global 429 on telegram:t1 blocks telegram:t2 without calling adapter again
        mf = _make_manifest(
            "tx-rl",
            [(0, "telegram", "t1", "a"), (1, "telegram", "t2", "b")],
        )
        ad_tg = _FakeLookupAdapter(
            "telegram",
            {
                "a": _err_res(
                    ProviderErrorCode.RATE_LIMITED,
                    429,
                    "Too Many Requests",
                    retry_after=25.0,
                    scope=RateLimitScope.GLOBAL,
                ),
                "b": _ok_res(),
            },
        )
        route_map = {
            "telegram:t1": RouteDescriptor(DestinationRef("telegram", "t1"), ad_tg),
            "telegram:t2": RouteDescriptor(DestinationRef("telegram", "t2"), ad_tg),
        }
        res = asyncio.run(probe_manifest_availability(mf, route_map, rate_guard=guard))
        self.assertEqual(ad_tg.calls, ["a"])
        self.assertEqual(res["probes_executed"], 1)
        self.assertEqual(res["chunks"][0]["error_code"], "rate_limited")
        self.assertEqual(res["chunks"][1]["error_code"], "rate_limit_cooldown")
        cds = guard.snapshot()
        self.assertEqual(len(cds), 1)
        self.assertEqual(cds[0]["scope"], "global")
        self.assertEqual(cds[0]["provider"], "telegram")

        # After cooldown elapses, probe is allowed again
        clk.t += 26.0
        self.assertEqual(guard.remaining_wait("telegram", "t2"), 0.0)
        self.assertEqual(guard.snapshot(), [])

    def test_service_partial_chunk_persistence_stale_status_and_bounded_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "multi.bin"
            src.write_bytes(b"A" * 262_144 + b"B" * 262_144 + b"C" * 262_144)

            svc = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            started = svc.start_transfer(
                source_path=str(src),
                destinations=["mock:tams-mock-1"],
                chunk_size_bytes=262_144,
            )
            tid = started["transfer_id"]
            for _ in range(80):
                row_chk = svc.history.get_by_id(tid)
                if row_chk is not None and row_chk.get("state") == "uploaded":
                    break
                time.sleep(0.05)

            # Before check: monitor_status is not_checked while availability_label stays backward-compatible
            before_list = svc.get_library()
            self.assertEqual(before_list[0]["availability_label"], "Stored remotely")
            self.assertEqual(before_list[0]["availability_monitor_status"], "not_checked")
            self.assertFalse(before_list[0]["availability_is_stale"])

            # Delete exactly chunk 1 from shared mock adapter -> partially_available
            mf = TransferManifest.from_dict(json.loads(Path(svc.history.get_by_id(tid)["manifest_path"]).read_text(encoding="utf-8")))
            ch1_ref = mf.chunks[1].remote_refs[-1]
            del_res = asyncio.run(svc._shared_mock_adapter.delete(ch1_ref))
            self.assertTrue(del_res.ok)

            t0 = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)
            chk = svc.check_availability(tid, now=t0)
            self.assertTrue(chk["ok"])
            self.assertEqual(chk["availability_state"], "partially_available")
            self.assertEqual(chk["monitor_status"], "partially_available")
            self.assertFalse(chk["integrity_verified_by_check"])
            self.assertEqual(chk["summary"]["available"], 2)
            self.assertEqual(chk["summary"]["unavailable"], 1)

            # File state MUST remain "uploaded" (never upgraded to verified by metadata check)
            row = svc.history.get_by_id(tid)
            self.assertEqual(row["state"], "uploaded")
            self.assertEqual(row["bytes_verified"], 0)

            # Per-chunk availability persisted and returned via get_library_item()
            detail = svc.get_library_item(tid)
            self.assertEqual(
                [c["availability_status"] for c in detail["chunks"]],
                ["available", "unavailable", "available"],
            )

            # Stale detection after 25 hours (default threshold = 24 hours)
            later = t0 + timedelta(hours=25)
            self.assertTrue(is_check_stale(chk["checked_at"], stale_after_minutes=1440, now=later))
            self.assertFalse(is_check_stale(chk["checked_at"], stale_after_minutes=1440, now=t0 + timedelta(hours=2)))
            mon_later = svc.get_availability_monitor_status(now=later)
            self.assertEqual(mon_later["counts"]["partially_available"], 1)
            self.assertEqual(mon_later["counts"]["stale"], 1)

            # Bounded batch check respects max_chunks=1 and marks remaining chunks not_checked
            batch = svc.check_availability_batch(transfer_ids=[tid], max_files=1, max_chunks=1, now=later)
            self.assertTrue(batch["ok"])
            self.assertEqual(batch["probes_executed"], 1)
            detail_after = svc.get_library_item(tid)
            self.assertEqual(
                [c["availability_status"] for c in detail_after["chunks"]],
                ["available", "not_checked", "not_checked"],
            )

    def test_schedule_persistence_validation_and_http_api_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            settings_path = base / "settings.json"
            svc = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=settings_path,
            )

            # Disabled by default
            self.assertTrue(svc.run_scheduled_availability_check()["skipped"])

            # Invalid interval rejected without overwriting valid settings
            bad = svc.update_availability_schedule(enabled=True, interval_minutes=7)
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["status_code"], 400)

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                from tests._admin_test_helper import admin_get, admin_post_json, configured_admin_env, login_admin_cookie

                base_url = f"http://127.0.0.1:{port}"
                with configured_admin_env():
                    cookie = login_admin_cookie(base_url)
                    # GET status
                    st = json.loads(admin_get(f"{base_url}/api/availability/status", cookie).decode("utf-8"))
                    self.assertTrue(st["ok"])
                    self.assertFalse(st["schedule"]["enabled"])
                    self.assertEqual(st["check_type"], "metadata_only")

                    # POST schedule
                    upd = admin_post_json(
                        f"{base_url}/api/availability/schedule",
                        {"enabled": True, "interval_minutes": 15, "stale_after_minutes": 120},
                        cookie,
                    )
                    self.assertTrue(upd["ok"])
                    self.assertTrue(upd["schedule"]["enabled"])
                    self.assertEqual(upd["schedule"]["interval_minutes"], 15)
                    self.assertEqual(upd["schedule"]["stale_after_minutes"], 120)

                    # Reload settings store -> persists cleanly
                    reloaded = SettingsStore(settings_path).load()
                    self.assertTrue(reloaded["availability_check_enabled"])
                    self.assertEqual(reloaded["availability_check_interval_minutes"], 15)
                    self.assertEqual(reloaded["availability_stale_after_minutes"], 120)

                    # POST batch check on empty catalog returns bounded clean summary
                    bres = admin_post_json(
                        f"{base_url}/api/library/check_availability_batch",
                        {"only_stale_or_unchecked": True},
                        cookie,
                    )
                    self.assertTrue(bres["ok"])
                    self.assertEqual(bres["checked_files"], 0)
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_markers_and_secret_hygiene(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        for marker in (
            "Remote availability (metadata check)",
            "Check Availability",
            "Metadata check only — does not download bytes or verify SHA-256",
            "adminAvailabilityMonitorCard",
            "File Availability Monitor",
            "Check Stale / Unchecked",
            "avSchedEnabled",
            "/api/availability/status",
            "/api/availability/schedule",
            "/api/library/check_availability_batch",
        ):
            self.assertIn(marker, html, f"Missing UI marker: {marker}")

        for path in (
            ROOT / "src" / "tams" / "availability_monitor.py",
            ROOT / "src" / "tams" / "settings.py",
            ROOT / "docs" / "agent_handoff.md",
            Path(__file__),
        ):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(text), text, f"Secret pattern flagged in {path.name}")


if __name__ == "__main__":
    unittest.main()
