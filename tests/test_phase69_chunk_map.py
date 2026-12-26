"""Phase 69 tests: Visual Chunk Map (colors, states, grouping, filters, API, UI)."""

from __future__ import annotations

import json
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

from tams.chunk_map import (
    GROUPING_THRESHOLD,
    MAX_VISIBLE_GROUPS,
    PROVIDER_STYLES,
    build_chunk_map,
    provider_style,
)
from tams.contracts import RemoteObjectRef
from tams.manifest import ChunkRecord, ChunkState, TransferManifest, TransferState
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


def _make_ref(prov: str, alias: str, cid: int) -> RemoteObjectRef:
    return RemoteObjectRef(
        provider=prov,
        destination_alias=alias,
        remote_id=f"{prov}-{alias}-{cid}",
        size_bytes=1024,
        checksum_sha256="a" * 64,
    )


class TestPhase69ChunkMap(unittest.TestCase):
    def test_multi_provider_distribution_states_and_accessible_summary(self) -> None:
        specs = [
            (0, "discord", "c1", ChunkState.UPLOADED, True),
            (1, "discord", "c2", ChunkState.FAILED, False),
            (2, "r2", "b1", ChunkState.VERIFIED, True),
            (3, "r2", "b1", ChunkState.DOWNLOADED, True),
            (4, "telegram", "t1", ChunkState.UPLOADED, True),
            (5, "seaweedfs", "sw1", ChunkState.UPLOADED, True),
            (6, "mock", "m1", ChunkState.PENDING, False),
            (7, "r2", "b1", ChunkState.FAILED, True),
        ]
        chunks = [
            ChunkRecord(
                chunk_id=cid,
                offset=cid * 1024,
                size_bytes=1024,
                sha256="a" * 64,
                state=st,
                attempts=2 if st == ChunkState.FAILED else 1,
                remote_refs=[_make_ref(p, a, cid)] if has_ref else [],
            )
            for cid, p, a, st, has_ref in specs
        ]
        mf = TransferManifest(
            transfer_id="tx-cmap",
            original_filename="mixed.bin",
            size_bytes=len(chunks) * 1024,
            chunk_size_bytes=1024,
            chunk_count=len(chunks),
            chunks=chunks,
            state=TransferState.UPLOADED,
        )
        avail = {0: {"status": "available", "message": "ok"}}
        cm = build_chunk_map(mf, chunk_availability=avail)

        self.assertFalse(cm["is_grouped"])
        self.assertEqual(cm["total_chunks"], 8)
        self.assertEqual(cm["states_summary"]["uploaded"], 3)
        self.assertEqual(cm["states_summary"]["verified"], 1)
        self.assertEqual(cm["states_summary"]["retrieved"], 1)
        self.assertEqual(cm["states_summary"]["failed"], 2)
        self.assertEqual(cm["states_summary"]["pending"], 1)
        self.assertEqual(cm["chunks"][0]["primary_color"], PROVIDER_STYLES["discord"]["color"])
        self.assertEqual(cm["chunks"][0]["availability_status"], "available")
        self.assertEqual(cm["chunks"][2]["state"], "verified")
        self.assertEqual(cm["chunks"][3]["state"], "retrieved")
        self.assertEqual(cm["chunks"][6]["primary_provider"], "unassigned")
        self.assertEqual(provider_style("r2")["label"], "Cloudflare R2")
        self.assertIn("8 chunk(s)", cm["accessible_summary"])
        self.assertIn("Cloudflare R2", cm["accessible_summary"])

        # Filter checks
        r2_only = build_chunk_map(mf, provider_filter="r2")
        self.assertEqual(r2_only["filtered_chunks"], 3)
        self.assertEqual([c["chunk_id"] for c in r2_only["chunks"]], [2, 3, 7])

        failed_only = build_chunk_map(mf, state_filter="failed")
        self.assertEqual(failed_only["filtered_chunks"], 2)
        self.assertEqual([c["chunk_id"] for c in failed_only["chunks"]], [1, 7])

    def test_large_file_grouping_and_empty_file(self) -> None:
        # 500-chunk manifest triggers automatic grouping
        n = 500
        self.assertGreater(n, GROUPING_THRESHOLD)
        chunks = [
            ChunkRecord(
                chunk_id=i,
                offset=i * 4096,
                size_bytes=4096,
                sha256="b" * 64,
                state=ChunkState.FAILED if i == 70 else ChunkState.UPLOADED,
                remote_refs=[_make_ref("r2" if i % 3 else "discord", "d1", i)],
            )
            for i in range(n)
        ]
        mf_big = TransferManifest(
            transfer_id="tx-big",
            original_filename="big.iso",
            size_bytes=n * 4096,
            chunk_size_bytes=4096,
            chunk_count=n,
            chunks=chunks,
            state=TransferState.UPLOADED,
        )
        cm = build_chunk_map(mf_big, offset=64, limit=32)
        self.assertTrue(cm["is_grouped"])
        self.assertLessEqual(len(cm["groups"]), MAX_VISIBLE_GROUPS)
        self.assertEqual(sum(g["chunk_count"] for g in cm["groups"]), n)
        self.assertEqual(sum(g["total_bytes"] for g in cm["groups"]), n * 4096)
        self.assertEqual(len(cm["chunks"]), 32)
        self.assertEqual(cm["chunks"][0]["chunk_id"], 64)
        self.assertEqual(cm["chunks"][-1]["chunk_id"], 95)
        self.assertTrue(any(g["has_failed"] for g in cm["groups"]))

        # Empty file (0 chunks)
        mf_empty = TransferManifest(
            transfer_id="tx-empty",
            original_filename="empty.txt",
            size_bytes=0,
            chunk_size_bytes=1024,
            chunk_count=0,
            chunks=[],
            state=TransferState.UPLOADED,
        )
        cm_e = build_chunk_map(mf_empty)
        self.assertFalse(cm_e["is_grouped"])
        self.assertEqual(cm_e["total_chunks"], 0)
        self.assertEqual(cm_e["chunks"], [])
        self.assertIn("Empty file", cm_e["accessible_summary"])

    def test_service_http_api_roundtrip_and_ui_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "striped.bin"
            src.write_bytes(b"S" * 524_288)
            svc = TransferService(
                config_path=base / "m.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "s.json",
            )
            started = svc.start_transfer(
                source_path=str(src),
                destinations=["mock:tams-mock-1", "mock:tams-mock-2"],
                chunk_size_bytes=131_072,
            )
            tid = started["transfer_id"]
            for _ in range(80):
                r = svc.history.get_by_id(tid)
                if r is not None and r.get("state") == "uploaded":
                    break
                time.sleep(0.05)

            detail = svc.get_library_item(tid)
            self.assertIsNotNone(detail["chunk_map_preview"])
            self.assertEqual(detail["chunk_map_preview"]["total_chunks"], 4)

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/library/chunk_map?transfer_id={tid}") as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(payload["ok"])
                cm = payload["chunk_map"]
                self.assertEqual(cm["total_chunks"], 4)
                self.assertEqual(cm["states_summary"]["uploaded"], 4)
                self.assertEqual(redact_secrets(json.dumps(payload)), json.dumps(payload))
            finally:
                server.shutdown()
                server.server_close()

        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        shared = (ROOT / "src" / "tams" / "ui_shared.js").read_text(encoding="utf-8")
        self.assertIn("renderChunkMap", shared)
        self.assertIn("CHUNK_PROVIDER_STYLES", shared)
        for marker in (
            "detailsChunkMap",
            "adminChunkMapCard",
            "adminCmapTransferSelect",
            "adminCmapProvider",
            "adminCmapState",
            "/api/library/chunk_map",
            "Open detailed chunk map in Admin",
        ):
            self.assertIn(marker, html, f"Missing UI marker: {marker}")

        for path in (
            ROOT / "src" / "tams" / "chunk_map.py",
            ROOT / "src" / "tams" / "ui_shared.js",
            ROOT / "src" / "tams" / "ui_theme.css",
            ROOT / "docs" / "agent_handoff.md",
            Path(__file__),
        ):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(text), text, f"Secret pattern flagged in {path.name}")


if __name__ == "__main__":
    unittest.main()
