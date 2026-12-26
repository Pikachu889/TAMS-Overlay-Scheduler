"""Phase 56 tests: Catalog metadata backup export, compatibility validation, and restore."""

from __future__ import annotations

import copy
import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.backup import (
    CATALOG_BACKUP_SCHEMA_VERSION,
    export_catalog_backup,
    restore_catalog_backup,
    validate_catalog_backup,
)
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


def _req_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestPhase56BackupRestore(unittest.TestCase):
    def test_validation_rejects_incompatible_and_unsafe_payloads(self) -> None:
        self.assertFalse(validate_catalog_backup(["not", "a", "dict"])["compatible"])

        bad_ver = {"schema_version": "2.0", "collections": [], "transfers": []}
        rep_ver = validate_catalog_backup(bad_ver)
        self.assertFalse(rep_ver["compatible"])
        self.assertTrue(any("Incompatible" in e for e in rep_ver["errors"]))

        bad_secret = {
            "schema_version": CATALOG_BACKUP_SCHEMA_VERSION,
            "collections": [],
            "transfers": [],
            "settings": {"api_token": "never-allowed"},
        }
        rep_sec = validate_catalog_backup(bad_secret)
        self.assertFalse(rep_sec["compatible"])
        self.assertTrue(any("Forbidden" in e for e in rep_sec["errors"]))

        bad_trav = {
            "schema_version": CATALOG_BACKUP_SCHEMA_VERSION,
            "collections": [],
            "transfers": [{"transfer_id": "../evil", "filename": "x.bin", "size_bytes": 10}],
        }
        rep_trav = validate_catalog_backup(bad_trav)
        self.assertFalse(rep_trav["compatible"])
        self.assertTrue(any("traversal" in e.lower() or "path" in e.lower() for e in rep_trav["errors"]))

        missing_mf = {
            "schema_version": CATALOG_BACKUP_SCHEMA_VERSION,
            "collections": [],
            "transfers": [{"transfer_id": "tx-no-mf", "filename": "orphan.txt", "size_bytes": 10}],
        }
        rep_ok = validate_catalog_backup(missing_mf)
        self.assertTrue(rep_ok["compatible"])
        self.assertTrue(any("no embedded manifest" in w for w in rep_ok["warnings"]))

    def test_export_validate_restore_end_to_end_and_on_demand_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src_work = base / "src_runs"
            dst_work = base / "dst_runs"
            shared_mock_store = base / "mock_blobs"
            src_work.mkdir()
            dst_work.mkdir()
            shared_mock_store.mkdir()

            sample_file = base / "lecture.bin"
            payload = b"phase56-catalog-backup-payload-" * 500
            sample_file.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()

            trashed_file = base / "old_draft.bin"
            trashed_file.write_bytes(b"draft-bytes")

            svc1 = TransferService(
                config_path=base / "missing.json",
                db_path=base / "src.db",
                work_dir=src_work,
                settings_path=base / "src_settings.json",
            )
            svc1._shared_mock_adapter._store_dir = shared_mock_store
            srv1 = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc1))
            t1 = threading.Thread(target=srv1.serve_forever, daemon=True)
            t1.start()

            try:
                url1 = f"http://127.0.0.1:{srv1.server_address[1]}"

                def upload(p: Path) -> str:
                    _, st = _req_json(
                        f"{url1}/api/start",
                        "POST",
                        {
                            "source_path": str(p),
                            "chunk_size_bytes": 4096,
                            "policy": "tams",
                            "destinations": ["mock:tams-mock-1"],
                        },
                    )
                    for _ in range(80):
                        _, cur = _req_json(f"{url1}/api/status")
                        if cur.get("state") in ("uploaded", "verified", "failed"):
                            break
                        time.sleep(0.03)
                    return st["transfer_id"]

                tid_main = upload(sample_file)
                tid_trash = upload(trashed_file)

                # Set collection hierarchy, tag, favorite, theme, and soft-delete second file
                _, c_parent = _req_json(f"{url1}/api/collections", "POST", {"name": "Coursework"})
                parent_id = c_parent["collection"]["collection_id"]
                _, c_child = _req_json(
                    f"{url1}/api/collections", "POST", {"name": "Networks", "parent_id": parent_id}
                )
                child_id = c_child["collection"]["collection_id"]
                _req_json(f"{url1}/api/library/move", "POST", {"transfer_id": tid_main, "collection_id": child_id})
                _req_json(f"{url1}/api/library/category", "POST", {"transfer_id": tid_main, "category": "slides"})
                _req_json(f"{url1}/api/library/favorite", "POST", {"transfer_id": tid_main, "favorite": True})
                _req_json(f"{url1}/api/settings/theme", "POST", {"theme": "light"})
                _req_json(f"{url1}/api/library/trash", "POST", {"transfer_id": tid_trash})

                # Export without trash
                c_exp, bundle = _req_json(f"{url1}/api/backup/export?include_settings=1&include_trash=0")
                self.assertEqual(c_exp, 200)
                self.assertEqual(bundle["schema_version"], CATALOG_BACKUP_SCHEMA_VERSION)
                self.assertEqual(bundle["counts"]["collections"], 2)
                self.assertEqual(bundle["counts"]["transfers"], 1)
                self.assertEqual(bundle["counts"]["manifests_embedded"], 1)
                self.assertIn("included", bundle["scope"])
                self.assertIn("excluded", bundle["scope"])

                # Zero secrets and zero local output_path / manifest_path leakage
                raw_json = json.dumps(bundle)
                self.assertEqual(redact_secrets(raw_json), raw_json)
                self.assertNotIn("output_path", bundle["transfers"][0])
                self.assertNotIn("manifest_path", bundle["transfers"][0])
                self.assertNotIn("phase56-catalog-backup-payload-", raw_json)

                # Export including trash
                bundle_with_trash = export_catalog_backup(
                    history=svc1.history,
                    settings_store=svc1.settings_store,
                    work_dir=src_work,
                    include_trash=True,
                    include_settings=False,
                )
                self.assertEqual(bundle_with_trash["counts"]["transfers"], 2)
                self.assertEqual(bundle_with_trash["counts"]["trashed_transfers"], 1)
                self.assertIsNone(bundle_with_trash["settings"])
            finally:
                srv1.shutdown()
                srv1.server_close()

            # Restore into a completely fresh service sharing only the remote mock store
            svc2 = TransferService(
                config_path=base / "missing.json",
                db_path=base / "dst.db",
                work_dir=dst_work,
                settings_path=base / "dst_settings.json",
            )
            svc2._shared_mock_adapter._store_dir = shared_mock_store
            srv2 = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc2))
            t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
            t2.start()
            try:
                url2 = f"http://127.0.0.1:{srv2.server_address[1]}"

                c_val, rep = _req_json(f"{url2}/api/backup/validate", "POST", {"backup": bundle})
                self.assertEqual(c_val, 200)
                self.assertTrue(rep["compatible"])
                self.assertEqual(rep["summary"]["collections"], 2)
                self.assertEqual(rep["summary"]["transfers"], 1)
                self.assertEqual(rep["summary"]["manifests_present"], 1)
                self.assertTrue(rep["summary"]["has_settings"])

                c_rst, rst = _req_json(
                    f"{url2}/api/backup/restore",
                    "POST",
                    {"backup": bundle, "conflict_policy": "skip", "restore_settings": True},
                )
                self.assertEqual(c_rst, 200)
                self.assertTrue(rst["ok"])
                self.assertEqual(rst["collections_restored"], 2)
                self.assertEqual(rst["transfers_restored"], 1)
                self.assertEqual(rst["manifests_written"], 1)
                self.assertTrue(rst["settings_restored"])
                self.assertEqual(svc2.settings_store.load()["theme"], "light")

                # Restored entry is honestly marked 'uploaded' (no local copy yet), then downloads & SHA-256 verifies
                item = svc2.history.get_by_id(tid_main)
                assert item is not None
                self.assertEqual(item["state"], "uploaded")
                self.assertIsNone(item["output_path"])
                self.assertEqual(item["collection_id"], child_id)
                self.assertEqual(item["category"], "slides")
                self.assertEqual(item["is_favorite"], 1)

                c_dl, dl = _req_json(f"{url2}/api/library/download", "POST", {"transfer_id": tid_main})
                self.assertEqual(c_dl, 200)
                self.assertTrue(dl["verified"])
                self.assertEqual(hashlib.sha256(Path(dl["output_path"]).read_bytes()).hexdigest(), expected_sha)

                # Conflict policy: skip leaves existing metadata intact; overwrite updates metadata
                mod_bundle = copy.deepcopy(bundle)
                mod_bundle["transfers"][0]["category"] = "updated-tag"
                res_skip = restore_catalog_backup(
                    mod_bundle,
                    history=svc2.history,
                    settings_store=svc2.settings_store,
                    work_dir=dst_work,
                    conflict_policy="skip",
                )
                self.assertEqual(res_skip["transfers_skipped"], 1)
                self.assertEqual(svc2.history.get_by_id(tid_main)["category"], "slides")

                res_ovr = restore_catalog_backup(
                    mod_bundle,
                    history=svc2.history,
                    settings_store=svc2.settings_store,
                    work_dir=dst_work,
                    conflict_policy="overwrite",
                )
                self.assertEqual(res_ovr["transfers_restored"], 1)
                self.assertEqual(svc2.history.get_by_id(tid_main)["category"], "updated-tag")
            finally:
                srv2.shutdown()
                srv2.server_close()

    def test_ui_backup_restore_wiring_and_no_secrets(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        py_mod = (ROOT / "src" / "tams" / "backup.py").read_text(encoding="utf-8")

        for blob in (html, css, py_mod):
            self.assertEqual(redact_secrets(blob), blob)

        for token in (
            'id="settingsGroupBackup"',
            "Included in backup",
            "Not included in backup",
            'id="backupIncludeSettings"',
            'id="backupIncludeTrash"',
            'id="btnExportBackup"',
            'id="backupFileInput"',
            'id="backupValidateBox"',
            'id="backupConflictPolicy"',
            'id="backupRestoreSettings"',
            'id="btnConfirmRestore"',
            "/api/backup/export",
            "/api/backup/validate",
            "/api/backup/restore",
            "function exportCatalogBackup()",
            "async function onBackupFileSelected(",
            "async function confirmCatalogRestore(",
        ):
            self.assertIn(token, html, msg=f"missing {token}")

        self.assertIn(".backup-scope-grid", css)


if __name__ == "__main__":
    unittest.main()
