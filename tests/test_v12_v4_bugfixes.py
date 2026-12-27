"""Regression tests for TAMS v1.2 v4 bugfixes.

Covers:
  1. Reveal in Explorer on Windows uses raw ``explorer.exe /select,"<normpath>"``
     with ``shell=False`` so paths containing spaces are selected instead of
     opening Documents; unmanaged outside paths are still rejected (403).
  2. Deleting a locally verified output file keeps ``can_retrieve_remote=True``
     and ``availability_label="Stored remotely"`` so the Download action remains
     available and cleanly re-downloads & re-verifies the file from remote chunks.
  3. Default download directory resolves to ``default_downloads_dir`` (the user's
     Downloads folder in production/launcher) instead of ``tams_ui_runs``, does
     not pollute ``recent_output_dirs``, allows Reveal in Explorer, enforces 409
     overwrite confirmation for a different file with the same name, and honors
     ``TAMS_DEFAULT_DOWNLOADS_DIR`` in ``default_user_downloads_dir()``.
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.desktop import default_user_downloads_dir
from tams.ui_service import TransferService, inspect_available_destinations


def _upload_mock(service: TransferService, src: Path) -> str:
    res = service.start_transfer(
        source_path=str(src),
        destinations=["mock:tams-mock-1", "mock:tams-mock-2"],
        policy="tams",
        chunk_size_bytes=65_536,
    )
    assert res["ok"], res
    tid = res["transfer_id"]
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        st = service.get_status()
        if st.get("transfer_id") == tid and st.get("state") in ("uploaded", "verified", "failed"):
            assert st["state"] == "uploaded", st
            return tid
        time.sleep(0.05)
    raise AssertionError(f"Upload did not finish in time for {tid}")


class TestV12V4Bugfixes(unittest.TestCase):
    def test_reveal_in_explorer_windows_select_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_dir = base / "runs"
            dl_dir = base / "My Downloads"
            dl_dir.mkdir(parents=True)
            outside = base / "outside"
            outside.mkdir()
            outside_file = outside / "other file.bin"
            outside_file.write_bytes(b"xx")

            src = base / "report final.bin"
            src.write_bytes(b"REVEAL-TEST-" * 1000)

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=work_dir,
                settings_path=base / "settings.json",
                default_downloads_dir=dl_dir,
            )
            tid = _upload_mock(service, src)
            dl = service.download_transfer(tid)
            self.assertTrue(dl["ok"], dl)
            target = Path(dl["output_path"])
            self.assertTrue(target.is_file())
            self.assertEqual(target.parent.resolve(), dl_dir.resolve())

            # Unmanaged path outside work_dir / default_downloads_dir / configured dirs returns 403.
            service.history.upsert({
                "transfer_id": "tx-unmanaged",
                "filename": "other file.bin",
                "mode": "mock",
                "policy": "tams",
                "state": "verified",
                "size_bytes": 2,
                "chunk_size_bytes": 65_536,
                "chunk_count": 1,
                "bytes_uploaded": 2,
                "bytes_downloaded": 2,
                "bytes_verified": 2,
                "whole_file_sha256": hashlib.sha256(b"xx").hexdigest(),
                "output_path": str(outside_file),
                "manifest_path": None,
                "error": None,
                "category": "",
                "created_at": "2026-12-27T00:00:00Z",
                "updated_at": "2026-12-27T00:00:00Z",
            })
            denied = service.reveal_saved_file("tx-unmanaged")
            self.assertFalse(denied["ok"])
            self.assertEqual(denied["status_code"], 403)

            # On Windows, explorer.exe /select,"<normpath>" is passed as a raw string with shell=False.
            expected_win = os.path.normpath(str(target.resolve()))
            with (
                mock.patch("tams.ui_service.sys.platform", "win32"),
                mock.patch("tams.ui_service.subprocess.Popen") as popen_mock,
            ):
                ok_res = service.reveal_saved_file(tid)
                self.assertTrue(ok_res["ok"], ok_res)
                self.assertEqual(ok_res["revealed"], expected_win)
                popen_mock.assert_called_once()
                args, kwargs = popen_mock.call_args
                self.assertIsInstance(args[0], str)
                self.assertEqual(args[0], f'explorer.exe /select,"{expected_win}"')
                self.assertFalse(kwargs.get("shell", False))

    def test_deleted_verified_file_keeps_download_action_and_redownloads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_dir = base / "runs"
            dl_dir = base / "Downloads"
            dl_dir.mkdir(parents=True)
            src = base / "notes.bin"
            payload = bytes((i * 17) % 256 for i in range(131_072))
            src.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=work_dir,
                settings_path=base / "settings.json",
                default_downloads_dir=dl_dir,
            )
            tid = _upload_mock(service, src)

            dl1 = service.download_transfer(tid)
            self.assertTrue(dl1["ok"], dl1)
            self.assertTrue(dl1["verified"])
            out_path = Path(dl1["output_path"])
            self.assertTrue(out_path.is_file())

            # Before deleting local verified copy: can_retrieve=True, can_retrieve_remote=False.
            item_before = service.get_library_item(tid)
            self.assertIsNotNone(item_before)
            self.assertTrue(item_before["has_local_output"])
            self.assertTrue(item_before["can_retrieve"])
            self.assertFalse(item_before["can_retrieve_remote"])

            # Delete the verified file locally.
            out_path.unlink()
            self.assertFalse(out_path.exists())

            # Both get_library() and get_library_item() must expose can_retrieve_remote=True.
            item_after = service.get_library_item(tid)
            self.assertIsNotNone(item_after)
            self.assertFalse(item_after["has_local_output"])
            self.assertFalse(item_after["can_retrieve"])
            self.assertTrue(item_after["can_retrieve_remote"])
            self.assertEqual(item_after["availability_tone"], "ok")
            self.assertEqual(item_after["availability_label"], "Available remotely")

            lib_rows = service.get_library()
            row = next(r for r in lib_rows if r["transfer_id"] == tid)
            self.assertFalse(row["has_local_output"])
            self.assertFalse(row["can_retrieve"])
            self.assertTrue(row["can_retrieve_remote"])
            self.assertEqual(row["availability_tone"], "ok")
            self.assertEqual(row["availability_label"], "Available remotely")

            # Even when availability_state is 'unknown' (e.g. legacy verified row), label is 'Stored remotely'.
            service.history.set_availability(tid, "unknown")
            item_unknown = service.get_library_item(tid)
            self.assertTrue(item_unknown["can_retrieve_remote"])
            self.assertEqual(item_unknown["availability_label"], "Stored remotely")

            # Re-downloading fetches from remote chunks, re-verifies SHA-256, and restores local copy.
            dl2 = service.download_transfer(tid)
            self.assertTrue(dl2["ok"], dl2)
            self.assertTrue(dl2["verified"])
            self.assertFalse(dl2["reused_local"])
            self.assertEqual(Path(dl2["output_path"]).resolve(), out_path.resolve())
            self.assertEqual(hashlib.sha256(out_path.read_bytes()).hexdigest(), expected_sha)

            item_restored = service.get_library_item(tid)
            self.assertTrue(item_restored["has_local_output"])
            self.assertTrue(item_restored["can_retrieve"])
            self.assertFalse(item_restored["can_retrieve_remote"])

    def test_default_downloads_folder_behavior_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env_dl = base / "EnvDownloads"
            with mock.patch.dict(os.environ, {"TAMS_DEFAULT_DOWNLOADS_DIR": str(env_dl)}):
                self.assertEqual(default_user_downloads_dir(), env_dl)
            with mock.patch.dict(os.environ, {"TAMS_DEFAULT_DOWNLOADS_DIR": ""}):
                unset_path = default_user_downloads_dir()
                self.assertIsInstance(unset_path, Path)
                self.assertTrue(str(unset_path).strip())

            work_dir = base / "tams_ui_runs"
            dl_dir = base / "UserDownloads"
            dl_dir.mkdir(parents=True)
            dir_a = base / "src_a"
            dir_b = base / "src_b"
            dir_a.mkdir()
            dir_b.mkdir()
            f1 = dir_a / "sample.bin"
            f2 = dir_b / "sample.bin"
            f1_bytes = b"FIRST-FILE-" * 5000
            f2_bytes = b"SECOND-FILE-" * 5000
            f1.write_bytes(f1_bytes)
            f2.write_bytes(f2_bytes)

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=work_dir,
                settings_path=base / "settings.json",
                default_downloads_dir=dl_dir,
            )

            # Desktop shortcut and open_managed_folder("downloads") point to default_downloads_dir.
            status = service.get_desktop_status()
            dl_shortcut = next(s for s in status["shortcuts"] if s["id"] == "downloads")
            self.assertEqual(Path(dl_shortcut["path"]).resolve(), dl_dir.resolve())

            opened = service.open_managed_folder("downloads", dry_run=True)
            self.assertTrue(opened["ok"], opened)
            self.assertEqual(Path(opened["opened"]).resolve(), dl_dir.resolve())

            # Blank output_dir saves directly to default_downloads_dir without polluting recent_output_dirs.
            tid1 = _upload_mock(service, f1)
            dl1 = service.download_transfer(tid1)
            self.assertTrue(dl1["ok"], dl1)
            self.assertTrue(dl1["saved_to_custom_dir"])
            self.assertTrue(dl1["saved_to_default_downloads"])
            expected_out = dl_dir / "sample.bin"
            self.assertEqual(Path(dl1["output_path"]).resolve(), expected_out.resolve())
            self.assertNotIn("tams_ui_runs", Path(dl1["output_path"]).parts)
            self.assertEqual(expected_out.read_bytes(), f1_bytes)
            self.assertEqual(service.settings_store.load().get("recent_output_dirs", []), [])

            # Repeat download of the same transfer reuses the verified file in Downloads.
            dl1_again = service.download_transfer(tid1)
            self.assertTrue(dl1_again["ok"], dl1_again)
            self.assertTrue(dl1_again["reused_local"])
            self.assertTrue(dl1_again["saved_to_default_downloads"])

            # A different transfer with the same filename must prompt for overwrite (409).
            tid2 = _upload_mock(service, f2)
            dl2_blocked = service.download_transfer(tid2)
            self.assertFalse(dl2_blocked["ok"])
            self.assertEqual(dl2_blocked["status_code"], 409)
            self.assertTrue(dl2_blocked.get("needs_overwrite"))
            self.assertEqual(expected_out.read_bytes(), f1_bytes)

    def test_default_selected_prefers_live_providers_over_mock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_cfg = Path(tmp) / "missing.json"

            # When 7 live relay destinations are available, all 7 are default_selected and mocks are not.
            relay_dests = [
                {"provider": "discord", "alias": f"tams-test-{i}", "configured": True, "max_chunk_mib": 8}
                for i in range(1, 4)
            ] + [
                {"provider": "telegram", "alias": f"tams-test-{i}", "configured": True, "max_chunk_mib": 15}
                for i in range(1, 4)
            ] + [
                {"provider": "r2", "alias": "tams-r2-1", "configured": True, "max_chunk_mib": 16}
            ]
            items_live = inspect_available_destinations(missing_cfg, relay_destinations=relay_dests)
            live_selected = [x["id"] for x in items_live if x["default_selected"]]
            self.assertEqual(len(live_selected), 7)
            self.assertEqual(
                set(live_selected),
                {
                    "discord:tams-test-1",
                    "discord:tams-test-2",
                    "discord:tams-test-3",
                    "telegram:tams-test-1",
                    "telegram:tams-test-2",
                    "telegram:tams-test-3",
                    "r2:tams-r2-1",
                },
            )
            mock_items_when_live = [x for x in items_live if x["provider"] == "mock"]
            self.assertEqual(len(mock_items_when_live), 3)
            self.assertTrue(all(not x["default_selected"] for x in mock_items_when_live))

            # Without config or relay, mock destinations fall back to default_selected=True.
            items_offline = inspect_available_destinations(missing_cfg, relay_destinations=None)
            self.assertTrue(all(x["default_selected"] for x in items_offline if x["provider"] == "mock"))
            self.assertTrue(all(not x["default_selected"] for x in items_offline if x["provider"] != "mock"))

        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        self.assertIn("default_selected", html)
        self.assertIn("hasLiveDests", html)
        self.assertIn("_userModifiedDests", html)


if __name__ == "__main__":
    unittest.main()
