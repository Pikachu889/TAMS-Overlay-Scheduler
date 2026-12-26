"""Phase 78 tests: Visual Chunk Map states, symbols, missing records/manifests, grouping, permission boundary, UI markers."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _admin_test_helper import admin_get, configured_admin_env, login_admin_cookie
from tams.chunk_map import (
    GROUPING_THRESHOLD,
    MAX_VISIBLE_GROUPS,
    STATE_LABELS,
    STATE_SYMBOLS,
    build_chunk_map,
    build_missing_manifest_chunk_map,
    normalize_chunk_display_state,
)
from tams.contracts import RemoteObjectRef
from tams.local_store import save_manifest_atomic
from tams.manifest import ChunkRecord, ChunkState, TransferManifest, TransferState, utc_now_iso
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


def _make_ref(prov: str, alias: str, cid: int, size_bytes: int = 1024) -> RemoteObjectRef:
    return RemoteObjectRef(
        provider=prov,
        destination_alias=alias,
        remote_id=f"{prov}-{alias}-{cid}",
        size_bytes=size_bytes,
        checksum_sha256="a" * 64,
    )


class TestPhase78VisualChunkMap(unittest.TestCase):
    def test_zero_one_many_and_group_totals_reconcile(self) -> None:
        # Zero chunks
        mf_zero = TransferManifest(
            transfer_id="tx-zero",
            original_filename="empty.bin",
            size_bytes=0,
            chunk_size_bytes=1024,
            chunk_count=0,
            chunks=[],
            state=TransferState.UPLOADED,
        )
        cm_zero = build_chunk_map(mf_zero, include_technical=False)
        self.assertEqual(cm_zero["total_chunks"], 0)
        self.assertEqual(cm_zero["missing_chunk_count"], 0)
        self.assertFalse(cm_zero["manifest_missing"])
        self.assertFalse(cm_zero["include_technical"])
        self.assertEqual(cm_zero["scope"], "guest")
        self.assertEqual(sum(cm_zero["states_summary"].values()), 0)

        # Single chunk
        mf_one = TransferManifest(
            transfer_id="tx-one",
            original_filename="single.txt",
            size_bytes=512,
            chunk_size_bytes=1024,
            chunk_count=1,
            chunks=[
                ChunkRecord(
                    chunk_id=0,
                    offset=0,
                    size_bytes=512,
                    sha256="c" * 64,
                    state=ChunkState.VERIFIED,
                    attempts=1,
                    remote_refs=[_make_ref("telegram", "t1", 0, 512)],
                )
            ],
            state=TransferState.VERIFIED,
        )
        cm_one = build_chunk_map(mf_one, include_technical=True)
        self.assertEqual(cm_one["total_chunks"], 1)
        self.assertFalse(cm_one["is_grouped"])
        self.assertEqual(cm_one["chunks"][0]["state"], "verified")
        self.assertEqual(cm_one["chunks"][0]["state_symbol"], STATE_SYMBOLS["verified"])
        self.assertEqual(cm_one["chunks"][0]["size_bytes"], 512)
        self.assertTrue(cm_one["chunks"][0]["size_known"])

        # Many chunks (160) with mixed states and missing gap
        n = 160
        self.assertGreater(n, GROUPING_THRESHOLD)
        chunks = []
        for i in range(n):
            if i == 100:
                continue  # missing record inside a later bucket
            st = ChunkState.FAILED if i == 12 else (ChunkState.VERIFIED if i % 4 == 0 else ChunkState.UPLOADED)
            chunks.append(
                ChunkRecord(
                    chunk_id=i,
                    offset=i * 2048,
                    size_bytes=2048,
                    sha256="d" * 64,
                    state=st,
                    attempts=1,
                    remote_refs=[_make_ref("r2" if i % 2 else "discord", "d1", i, 2048)],
                )
            )
        mf_many = TransferManifest(
            transfer_id="tx-160",
            original_filename="large.bin",
            size_bytes=len(chunks) * 2048,
            chunk_size_bytes=2048,
            chunk_count=len(chunks),
            chunks=chunks,
            state=TransferState.UPLOADED,
        )
        # Simulate a damaged/gapped manifest whose declared chunk_count exceeds recorded chunks
        object.__setattr__(mf_many, "size_bytes", n * 2048)
        object.__setattr__(mf_many, "chunk_count", n)
        cm_many = build_chunk_map(mf_many, offset=96, limit=16, include_technical=True)
        self.assertTrue(cm_many["is_grouped"])
        self.assertLessEqual(len(cm_many["groups"]), MAX_VISIBLE_GROUPS)
        self.assertEqual(cm_many["total_chunks"], n)
        self.assertEqual(cm_many["missing_chunk_count"], 1)
        self.assertEqual(sum(g["chunk_count"] for g in cm_many["groups"]), n)
        expected_bytes = sum(c.size_bytes for c in chunks)
        self.assertEqual(sum(g["total_bytes"] for g in cm_many["groups"]), expected_bytes)
        self.assertTrue(any(g["has_failed"] for g in cm_many["groups"]))
        self.assertTrue(any(g["has_unknown"] for g in cm_many["groups"]))
        self.assertEqual(sum(cm_many["states_summary"].values()), n)
        # Missing chunk 100 appears in drill-down window 96..111
        c100 = next(c for c in cm_many["chunks"] if c["chunk_id"] == 100)
        self.assertEqual(c100["state"], "unknown")
        self.assertEqual(c100["state_symbol"], "?")
        self.assertTrue(c100["is_missing_record"])
        self.assertFalse(c100["size_known"])

    def test_mixed_states_symbols_and_unknown_normalization(self) -> None:
        self.assertEqual(normalize_chunk_display_state(ChunkState.PENDING, has_remote_ref=False), "pending")
        self.assertEqual(normalize_chunk_display_state(ChunkState.UPLOADED, has_remote_ref=True), "uploaded")
        self.assertEqual(normalize_chunk_display_state(ChunkState.UPLOADED, has_remote_ref=False), "unknown")
        self.assertEqual(normalize_chunk_display_state(ChunkState.DOWNLOADED, has_remote_ref=True), "retrieved")
        self.assertEqual(normalize_chunk_display_state(ChunkState.VERIFIED, has_remote_ref=True), "verified")
        self.assertEqual(normalize_chunk_display_state(ChunkState.FAILED, has_remote_ref=False), "failed")
        self.assertEqual(normalize_chunk_display_state("", has_remote_ref=False), "unknown")
        self.assertEqual(normalize_chunk_display_state(None, has_remote_ref=False), "unknown")
        self.assertEqual(normalize_chunk_display_state("corrupt_state", has_remote_ref=True), "unknown")

        # 6 declared chunks: 0 uploaded, 1 retrieved, 2 missing, 3 verified, 4 missing, 5 failed
        chunks = [
            ChunkRecord(chunk_id=0, offset=0, size_bytes=1024, sha256="1" * 64, state=ChunkState.UPLOADED, remote_refs=[_make_ref("discord", "d1", 0)]),
            ChunkRecord(chunk_id=1, offset=1024, size_bytes=1024, sha256="2" * 64, state=ChunkState.DOWNLOADED, remote_refs=[_make_ref("telegram", "t1", 1)]),
            ChunkRecord(chunk_id=3, offset=3072, size_bytes=1024, sha256="3" * 64, state=ChunkState.VERIFIED, remote_refs=[_make_ref("r2", "b1", 3)]),
            ChunkRecord(chunk_id=5, offset=5120, size_bytes=1024, sha256="4" * 64, state=ChunkState.FAILED, remote_refs=[]),
        ]
        mf = TransferManifest(
            transfer_id="tx-gaps",
            original_filename="gapped.bin",
            size_bytes=len(chunks) * 1024,
            chunk_size_bytes=1024,
            chunk_count=len(chunks),
            chunks=chunks,
            state=TransferState.UPLOADED,
        )
        object.__setattr__(mf, "size_bytes", 6144)
        object.__setattr__(mf, "chunk_count", 6)
        cm = build_chunk_map(mf, include_technical=True)
        self.assertEqual(cm["total_chunks"], 6)
        self.assertEqual(cm["missing_chunk_count"], 2)
        self.assertEqual(cm["states_summary"]["uploaded"], 1)
        self.assertEqual(cm["states_summary"]["retrieved"], 1)
        self.assertEqual(cm["states_summary"]["verified"], 1)
        self.assertEqual(cm["states_summary"]["failed"], 1)
        self.assertEqual(cm["states_summary"]["unknown"], 2)
        self.assertEqual(sum(cm["states_summary"].values()), 6)
        self.assertIn("Missing records: 2", cm["accessible_summary"])
        legend_syms = {entry["state"]: entry["symbol"] for entry in cm["legend_states"]}
        self.assertEqual(legend_syms, STATE_SYMBOLS)
        self.assertEqual(set(STATE_LABELS.keys()), {"pending", "uploaded", "retrieved", "verified", "failed", "unknown"})
        for missing_id in (2, 4):
            entry = cm["chunks"][missing_id]
            self.assertTrue(entry["is_missing_record"])
            self.assertEqual(entry["state"], "unknown")
            self.assertEqual(entry["state_symbol"], "?")
            self.assertEqual(entry["primary_provider"], "unassigned")
        # Filter to unknown returns exactly the two missing records
        unk = build_chunk_map(mf, state_filter="unknown", include_technical=True)
        self.assertEqual([c["chunk_id"] for c in unk["chunks"]], [2, 4])

    def test_missing_manifest_and_permission_boundaries(self) -> None:
        cm_missing = build_missing_manifest_chunk_map(
            transfer_id="tx-miss",
            filename="gone.bin",
            size_bytes=4096,
            chunk_size_bytes=1024,
            chunk_count=4,
            transfer_state="uploaded",
            reason="Manifest file not found on disk.",
            include_technical=False,
        )
        self.assertTrue(cm_missing["manifest_missing"])
        self.assertEqual(cm_missing["total_chunks"], 4)
        self.assertEqual(cm_missing["missing_chunk_count"], 4)
        self.assertEqual(cm_missing["states_summary"]["unknown"], 4)
        self.assertEqual(cm_missing["states_summary"]["uploaded"], 0)
        self.assertNotIn("raw_state", cm_missing["chunks"][0])
        self.assertNotIn("sha256_prefix", cm_missing["chunks"][0])

        with configured_admin_env(), tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runs = base / "runs"
            runs.mkdir(parents=True)
            mf_path = runs / "tx-perm.manifest.json"
            mf = TransferManifest(
                transfer_id="tx-perm",
                original_filename="perm.bin",
                size_bytes=2048,
                chunk_size_bytes=1024,
                chunk_count=2,
                chunks=[
                    ChunkRecord(chunk_id=0, offset=0, size_bytes=1024, sha256="a" * 64, state=ChunkState.UPLOADED, attempts=2, remote_refs=[_make_ref("mock", "m1", 0)]),
                    ChunkRecord(chunk_id=1, offset=1024, size_bytes=1024, sha256="b" * 64, state=ChunkState.VERIFIED, attempts=1, remote_refs=[_make_ref("mock", "m2", 1)]),
                ],
                state=TransferState.UPLOADED,
            )
            save_manifest_atomic(mf, mf_path)

            svc = TransferService(
                config_path=base / "m.json",
                db_path=base / "h.db",
                work_dir=runs,
                settings_path=base / "s.json",
            )
            now = utc_now_iso()
            svc.history.upsert(
                {
                    "transfer_id": "tx-perm",
                    "filename": "perm.bin",
                    "size_bytes": 2048,
                    "chunk_size_bytes": 1024,
                    "chunk_count": 2,
                    "state": "uploaded",
                    "mode": "mock",
                    "policy": "tams",
                    "manifest_path": str(mf_path),
                    "created_at": now,
                    "updated_at": now,
                }
            )
            svc.history.upsert(
                {
                    "transfer_id": "tx-no-mf",
                    "filename": "nomf.bin",
                    "size_bytes": 3072,
                    "chunk_size_bytes": 1024,
                    "chunk_count": 3,
                    "state": "uploaded",
                    "mode": "mock",
                    "policy": "tams",
                    "manifest_path": str(runs / "does-not-exist.manifest.json"),
                    "created_at": now,
                    "updated_at": now,
                }
            )

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
            port = server.server_address[1]
            base_url = f"http://127.0.0.1:{port}"
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                # Guest library item preview excludes admin technical fields
                with urllib.request.urlopen(f"{base_url}/api/library/item?transfer_id=tx-perm") as resp:
                    detail = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(detail["ok"])
                prev = detail["item"]["chunk_map_preview"]
                self.assertEqual(prev["scope"], "guest")
                self.assertFalse(prev["include_technical"])
                for key in ("raw_state", "attempts", "sha256_prefix", "availability_message"):
                    self.assertNotIn(key, prev["chunks"][0])

                # Unauthenticated chunk_map omits technical fields
                with urllib.request.urlopen(f"{base_url}/api/library/chunk_map?transfer_id=tx-perm") as resp:
                    guest_cm = json.loads(resp.read().decode("utf-8"))["chunk_map"]
                self.assertFalse(guest_cm["include_technical"])
                self.assertNotIn("raw_state", guest_cm["chunks"][0])
                self.assertNotIn("attempts", guest_cm["chunks"][0])
                self.assertNotIn("sha256_prefix", guest_cm["chunks"][0])

                # Unauthenticated scope=admin returns 401
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base_url}/api/library/chunk_map?scope=admin&transfer_id=tx-perm")
                self.assertEqual(ctx.exception.code, 401)
                ctx.exception.close()

                # Authenticated admin scope=admin returns technical fields
                cookie = login_admin_cookie(base_url)
                admin_payload = json.loads(
                    admin_get(f"{base_url}/api/library/chunk_map?scope=admin&transfer_id=tx-perm", cookie).decode("utf-8")
                )
                self.assertTrue(admin_payload["ok"])
                adm_cm = admin_payload["chunk_map"]
                self.assertTrue(adm_cm["include_technical"])
                self.assertEqual(adm_cm["scope"], "admin")
                self.assertEqual(adm_cm["chunks"][0]["attempts"], 2)
                self.assertEqual(len(adm_cm["chunks"][0]["sha256_prefix"]), 12)
                self.assertIn("raw_state", adm_cm["chunks"][0])
                self.assertEqual(redact_secrets(json.dumps(admin_payload)), json.dumps(admin_payload))

                # Missing manifest returns explicit unknown map (never fabricated uploaded)
                miss_payload = json.loads(
                    admin_get(f"{base_url}/api/library/chunk_map?scope=admin&transfer_id=tx-no-mf", cookie).decode("utf-8")
                )
                self.assertTrue(miss_payload["ok"])
                miss_cm = miss_payload["chunk_map"]
                self.assertTrue(miss_cm["manifest_missing"])
                self.assertEqual(miss_cm["missing_chunk_count"], 3)
                self.assertEqual(miss_cm["states_summary"]["unknown"], 3)
                self.assertEqual(miss_cm["states_summary"]["uploaded"], 0)
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_markers_and_secret_hygiene(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        shared = (ROOT / "src" / "tams" / "ui_shared.js").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        for marker in (
            "CHUNK_STATE_META",
            "handleChunkMapKeydown",
            "cmap-dist-bar",
            "cmap-table",
            "cmap-missing-banner",
            "cmap-view-toggle",
            "aria-pressed",
            "ArrowRight",
        ):
            self.assertIn(marker, shared, f"Missing ui_shared.js marker: {marker}")
        for marker in (
            'option value="unknown"',
            'option value="unassigned"',
            "setAdminChunkMapView",
            "setDetailsChunkMapView",
            "selectDetailsChunkGroup",
            "scope: 'admin'",
            "_adminFetch(`/api/library/chunk_map?",
        ):
            self.assertIn(marker, html, f"Missing ui_static.html marker: {marker}")
        for marker in (
            ".cmap-dist-bar",
            ".cmap-table",
            ".cmap-tile.is-unknown",
            ".cmap-state-chip.is-unknown",
            ".cmap-missing-banner",
        ):
            self.assertIn(marker, css, f"Missing ui_theme.css marker: {marker}")
        for path in (
            ROOT / "src" / "tams" / "chunk_map.py",
            ROOT / "src" / "tams" / "ui_shared.js",
            ROOT / "src" / "tams" / "ui_theme.css",
            ROOT / "src" / "tams" / "ui_static.html",
            Path(__file__),
        ):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(text), text, f"Secret pattern flagged in {path.name}")


if __name__ == "__main__":
    unittest.main()
