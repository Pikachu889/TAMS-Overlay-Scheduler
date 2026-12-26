"""Phase 67 tests: Transfer Planning (empty, multi-GB, batch, provider caps, uncertainty, API, UI)."""

from __future__ import annotations

import json
import math
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.security import redact_secrets
from tams.transfer_planner import (
    MANIFEST_BASE_BYTES,
    MANIFEST_PER_CHUNK_BYTES,
    build_transfer_plan,
    estimate_chunk_count,
    estimate_duration,
    estimate_temp_disk,
)
from tams.ui_service import TransferService, make_handler

_AVAIL_DESTS = [
    {"id": "mock:m1", "provider": "mock", "alias": "m1", "configured": True, "max_chunk_mib": 16},
    {"id": "discord:d1", "provider": "discord", "alias": "d1", "configured": True, "max_chunk_mib": 8},
    {"id": "r2:r1", "provider": "r2", "alias": "r1", "configured": True, "max_chunk_mib": 16},
    {"id": "telegram:t1", "provider": "telegram", "alias": "t1", "configured": False, "max_chunk_mib": 15, "unavailable_reason": "Telegram credentials not configured."},
]


class TestPhase67TransferPlanning(unittest.TestCase):
    def test_empty_file_large_file_and_mixed_batch_plans(self) -> None:
        # 1) Empty file (0 B)
        empty_plan = build_transfer_plan(
            files=[{"filename": "C:\\secret_dir\\empty.txt", "size_bytes": 0}],
            destinations=["mock:m1"],
            available_destinations=_AVAIL_DESTS,
            chunk_size_bytes=262_144,
        )
        self.assertTrue(empty_plan["can_start"])
        self.assertEqual(empty_plan["total_bytes"], 0)
        self.assertEqual(empty_plan["total_chunks"], 0)
        self.assertEqual(empty_plan["files"][0]["filename"], "empty.txt")  # basename only
        self.assertEqual(empty_plan["duration"]["estimated_seconds"], 0.0)
        self.assertEqual(empty_plan["disk"]["total_required_bytes"], MANIFEST_BASE_BYTES)
        self.assertTrue(any("empty" in w.lower() for w in empty_plan["warnings"]))

        # 2) Large multi-GB file (2.5 GiB) with round-trip & tight disk check
        gib_2_5 = int(2.5 * 1024 * 1024 * 1024)
        chunk_8m = 8 * 1024 * 1024
        large_plan = build_transfer_plan(
            files=[{"filename": "archive.iso", "size_bytes": gib_2_5}],
            destinations=["r2:r1"],
            available_destinations=_AVAIL_DESTS,
            chunk_size_bytes=chunk_8m,
            verify_round_trip=True,
            free_disk_bytes=1024 * 1024 * 1024,  # 1 GiB free -> insufficient!
        )
        expected_chunks = math.ceil(gib_2_5 / chunk_8m)
        self.assertEqual(large_plan["total_chunks"], expected_chunks)
        self.assertEqual(estimate_chunk_count(gib_2_5, chunk_8m), expected_chunks)
        self.assertEqual(
            large_plan["disk"]["total_required_bytes"],
            gib_2_5 * 3 + MANIFEST_BASE_BYTES + expected_chunks * MANIFEST_PER_CHUNK_BYTES,
        )
        self.assertFalse(large_plan["disk"]["sufficient_space"])
        self.assertFalse(large_plan["can_start"])
        self.assertTrue(any("disk space" in e.lower() for e in large_plan["blocking_errors"]))

        # 3) Mixed batch (empty + small + multi-chunk)
        batch_plan = build_transfer_plan(
            files=[
                {"filename": "a.txt", "size_bytes": 0},
                {"filename": "b.bin", "size_bytes": 1000},
                {"filename": "c.zip", "size_bytes": 300_000},
            ],
            destinations=["mock:m1"],
            available_destinations=_AVAIL_DESTS,
            chunk_size_bytes=262_144,
        )
        self.assertTrue(batch_plan["can_start"])
        self.assertTrue(batch_plan["is_batch"])
        self.assertEqual(batch_plan["file_count"], 3)
        self.assertEqual(batch_plan["total_bytes"], 301_000)
        self.assertEqual(batch_plan["total_chunks"], 0 + 1 + 2)

    def test_provider_chunk_size_constraints_and_unconfigured_destinations(self) -> None:
        # 15 MiB chunk: discord (8 MiB) excluded, r2 (16 MiB) eligible, telegram unconfigured
        p_mixed = build_transfer_plan(
            files=[{"filename": "video.mp4", "size_bytes": 20 * 1024 * 1024}],
            destinations=["discord:d1", "r2:r1", "telegram:t1"],
            available_destinations=_AVAIL_DESTS,
            chunk_size_bytes=15 * 1024 * 1024,
        )
        self.assertTrue(p_mixed["can_start"])
        self.assertEqual([d["id"] for d in p_mixed["eligible_destinations"]], ["r2:r1"])
        self.assertEqual([d["id"] for d in p_mixed["ineligible_destinations"]], ["discord:d1", "telegram:t1"])
        self.assertIn("8 MiB", p_mixed["ineligible_destinations"][0]["reason"])
        self.assertEqual(p_mixed["advanced"]["effective_max_chunk_bytes"], 16 * 1024 * 1024)

        # Only discord selected with 15 MiB chunk -> blocked!
        p_blocked = build_transfer_plan(
            files=[{"filename": "video.mp4", "size_bytes": 20 * 1024 * 1024}],
            destinations=["discord:d1"],
            available_destinations=_AVAIL_DESTS,
            chunk_size_bytes=15 * 1024 * 1024,
        )
        self.assertFalse(p_blocked["can_start"])
        self.assertEqual(p_blocked["eligible_destinations"], [])
        self.assertTrue(p_blocked["blocking_errors"])

    def test_duration_uncertainty_levels(self) -> None:
        ten_mb = 10_000_000
        # 0 samples -> Unavailable
        d0 = estimate_duration(ten_mb, [], mode="mock")
        self.assertFalse(d0["available"])
        self.assertEqual(d0["confidence"], "none")
        self.assertEqual(d0["label"], "Unavailable")

        # 1 sample -> low confidence, wide [0.5x, 2.0x] band
        d1 = estimate_duration(ten_mb, [1_000_000.0], mode="mock")
        self.assertTrue(d1["available"])
        self.assertEqual(d1["confidence"], "low")
        self.assertAlmostEqual(d1["estimated_seconds"], 10.0, places=2)
        self.assertAlmostEqual(d1["min_seconds"], 5.0, places=2)
        self.assertAlmostEqual(d1["max_seconds"], 20.0, places=2)

        # 5 consistent samples -> high confidence
        d5 = estimate_duration(ten_mb, [1_000_000.0, 1_050_000.0, 980_000.0, 1_020_000.0, 990_000.0], mode="mock")
        self.assertTrue(d5["available"])
        self.assertEqual(d5["confidence"], "high")
        self.assertEqual(d5["sample_count"], 5)
        self.assertLess(d5["max_seconds"] - d5["min_seconds"], d1["max_seconds"] - d1["min_seconds"])

        # Disk estimate headroom warning
        disk_tight = estimate_temp_disk(1000, 1, free_disk_bytes=1000 + MANIFEST_BASE_BYTES + MANIFEST_PER_CHUNK_BYTES + 10)
        self.assertTrue(disk_tight["sufficient_space"])
        self.assertTrue(disk_tight["tight_headroom"])

    def test_service_records_upload_timing_and_api_plan_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "payload.bin"
            src.write_bytes(b"Z" * 524_288)

            svc = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            # Before any upload: duration unavailable
            pre = svc.plan_transfer(
                source_paths=[str(src)],
                destinations=["mock:tams-mock-1"],
                chunk_size_bytes=262_144,
            )
            self.assertTrue(pre["ok"])
            self.assertFalse(pre["plan"]["duration"]["available"])
            self.assertEqual(pre["plan"]["files"][0]["filename"], "payload.bin")

            # Run a real local mock upload -> persists upload_duration_s & upload_throughput_bps
            started = svc.start_transfer(
                source_path=str(src),
                destinations=["mock:tams-mock-1"],
                chunk_size_bytes=262_144,
            )
            tid = started["transfer_id"]
            for _ in range(80):
                if svc.get_status().get("state") == "uploaded":
                    break
                time.sleep(0.05)

            row = svc.history.get_by_id(tid)
            self.assertIsNotNone(row)
            assert row is not None
            self.assertGreater(row["upload_duration_s"] or 0, 0)
            self.assertGreater(row["upload_throughput_bps"] or 0, 0)

            # POST /api/plan now uses the recorded historical upload throughput
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/plan",
                    data=json.dumps({
                        "file_specs": [{"filename": "next.bin", "size_bytes": 1_048_576}],
                        "destinations": ["mock:tams-mock-1", "mock:tams-mock-2"],
                        "chunk_size_bytes": 262_144,
                        "policy": "tams",
                        "verify_round_trip": True,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as r:
                    data = json.loads(r.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                plan = data["plan"]
                self.assertTrue(plan["can_start"])
                self.assertEqual(plan["total_chunks"], 4)
                self.assertTrue(plan["duration"]["available"])
                self.assertEqual(plan["duration"]["confidence"], "low")
                self.assertEqual(plan["duration"]["sample_count"], 1)
                self.assertGreater(plan["disk"]["round_trip_buffer_bytes"], 0)
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_markers_and_secret_hygiene(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        for marker in (
            "transferPlanCard",
            "Transfer Plan",
            "refreshTransferPlan",
            "/api/plan",
            "Advanced scheduling details",
            "btnPlanStart",
            "Temp Disk Needed",
            "Est. Duration",
        ):
            self.assertIn(marker, html, f"Missing UI marker: {marker}")

        for path in (
            ROOT / "src" / "tams" / "transfer_planner.py",
            ROOT / "src" / "tams" / "ui_theme.css",
            ROOT / "docs" / "agent_handoff.md",
            Path(__file__),
        ):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(text), text, f"Secret pattern flagged in {path.name}")


if __name__ == "__main__":
    unittest.main()
