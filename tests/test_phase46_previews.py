"""Phase 46 tests: text previews, byte-range streaming, custom output dirs, modal UI wiring."""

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

from tams.previews import (
    MAX_TEXT_PREVIEW_BYTES,
    classify_file,
    is_safe_preview_path,
    parse_byte_range,
    read_text_preview,
)
from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


class TestPhase46Previews(unittest.TestCase):
    def test_classify_text_media_and_fallback(self) -> None:
        for name in ("notes.txt", "README.md", "data.csv", "config.json", "app.py", "page.html"):
            info = classify_file(name)
            self.assertEqual(info["preview_kind"], "text", msg=name)
            self.assertEqual(info["mime_type"], "text/plain; charset=utf-8", msg=name)
        self.assertEqual(classify_file("photo.jpeg")["preview_kind"], "image")
        self.assertEqual(classify_file("report.pdf")["preview_kind"], "pdf")
        self.assertEqual(classify_file("track.mp3")["preview_kind"], "audio")
        self.assertEqual(classify_file("clip.webm")["preview_kind"], "video")
        self.assertEqual(classify_file("pack.tar.gz")["preview_kind"], "archive")
        for unsupported in ("raw.bin", "doc.docx", "mystery.xyz"):
            self.assertEqual(classify_file(unsupported)["preview_kind"], "none", msg=unsupported)

    def test_read_text_preview_truncation_and_binary_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            short_txt = base / "short.txt"
            short_txt.write_text("line1\nline2\nline3", encoding="utf-8")
            res = read_text_preview(short_txt)
            self.assertFalse(res["is_binary"])
            self.assertFalse(res["truncated"])
            self.assertEqual(res["line_count"], 3)
            self.assertEqual(res["shown_bytes"], res["total_bytes"])
            self.assertIn("line2", res["text"])

            big_txt = base / "big.log"
            big_txt.write_bytes(b"A" * (MAX_TEXT_PREVIEW_BYTES + 200))
            res_big = read_text_preview(big_txt)
            self.assertFalse(res_big["is_binary"])
            self.assertTrue(res_big["truncated"])
            self.assertEqual(res_big["shown_bytes"], MAX_TEXT_PREVIEW_BYTES)
            self.assertEqual(res_big["total_bytes"], MAX_TEXT_PREVIEW_BYTES + 200)

            bin_txt = base / "fake.txt"
            bin_txt.write_bytes(b"hello\x00world")
            res_bin = read_text_preview(bin_txt)
            self.assertTrue(res_bin["is_binary"])
            self.assertEqual(res_bin["text"], "")
            self.assertEqual(res_bin["shown_bytes"], 0)

    def test_parse_byte_range(self) -> None:
        self.assertEqual(parse_byte_range("bytes=0-9", 100), (0, 9))
        self.assertEqual(parse_byte_range("bytes=50-", 100), (50, 99))
        self.assertEqual(parse_byte_range("bytes=-10", 100), (90, 99))
        self.assertEqual(parse_byte_range("bytes=-500", 100), (0, 99))
        self.assertEqual(parse_byte_range("bytes=0-500", 100), (0, 99))
        for bad in ("bytes=100-110", "bytes=10-5", "bytes=0-1,2-3", "items=0-5", "bytes=-0", ""):
            self.assertIsNone(parse_byte_range(bad, 100), msg=bad)
        self.assertIsNone(parse_byte_range("bytes=0-1", 0))

    def test_http_endpoints_text_range_and_managed_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            work_dir = base / "runs"
            work_dir.mkdir()
            custom_dir = base / "downloads"
            custom_dir.mkdir()
            unmanaged = base / "outside.txt"
            unmanaged.write_text("secret outside", encoding="utf-8")

            tx_dir = work_dir / "tx-all"
            tx_dir.mkdir()

            html_path = tx_dir / "verified_page.html"
            html_bytes = b"<script>alert(1)</script>\n<p>hello</p>"
            html_path.write_bytes(html_bytes)

            big_log = tx_dir / "verified_big.log"
            big_log.write_bytes(b"logline\n" * 40000)  # > 256 KiB

            bin_fake = tx_dir / "verified_fake.txt"
            bin_fake.write_bytes(b"MZ\x00\x01binary")

            audio_path = tx_dir / "verified_sound.wav"
            audio_bytes = b"RIFF0123456789ABCDEFwave"
            audio_path.write_bytes(audio_bytes)

            video_path = tx_dir / "verified_clip.mp4"
            video_bytes = b"\x00\x00\x00\x18ftypmp420123456789"
            video_path.write_bytes(video_bytes)

            pdf_path = tx_dir / "verified_doc.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")

            raw_bin = tx_dir / "verified_raw.bin"
            raw_bin.write_bytes(b"opaque")

            custom_img = custom_dir / "saved_pic.png"
            custom_img.write_bytes(b"\x89PNG\r\n\x1a\nCUSTOM")

            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=work_dir,
            )
            service.settings_store.settings_path = base / "settings.json"
            service.settings_store.record_recent_output_dir(str(custom_dir))

            def add_rec(tid: str, fname: str, path: Path, state: str = "verified") -> None:
                size = path.stat().st_size if path.exists() else 128
                service.history.upsert(
                    {
                        "transfer_id": tid,
                        "filename": fname,
                        "size_bytes": size,
                        "chunk_size_bytes": 1024,
                        "chunk_count": 1,
                        "policy": "tams",
                        "mode": "mock",
                        "state": state,
                        "bytes_uploaded": size,
                        "bytes_downloaded": size if state == "verified" else 0,
                        "bytes_verified": size if state == "verified" else 0,
                        "whole_file_sha256": "a" * 64,
                        "output_path": str(path) if state == "verified" else None,
                        "manifest_path": None,
                        "error": None,
                        "category": "",
                        "created_at": "2026-12-25T00:00:00Z",
                        "updated_at": "2026-12-25T00:00:00Z",
                    }
                )

            add_rec("tx-html", "page.html", html_path)
            add_rec("tx-big", "big.log", big_log)
            add_rec("tx-bintxt", "fake.txt", bin_fake)
            add_rec("tx-aud", "sound.wav", audio_path)
            add_rec("tx-vid", "clip.mp4", video_path)
            add_rec("tx-pdf", "doc.pdf", pdf_path)
            add_rec("tx-bin", "raw.bin", raw_bin)
            add_rec("tx-custom", "saved_pic.png", custom_img)
            add_rec("tx-out", "outside.txt", unmanaged)
            add_rec("tx-remote", "cloud.png", custom_img, state="uploaded")

            # Direct helper safety check
            self.assertIsNone(is_safe_preview_path(unmanaged, work_dir, extra_roots=[custom_dir]))
            self.assertEqual(
                is_safe_preview_path(custom_img, work_dir, extra_roots=[custom_dir]),
                custom_img.resolve(),
            )

            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"

                # 1. HTML preview served safely as text/plain + nosniff
                with urllib.request.urlopen(f"{url}/api/library/preview?transfer_id=tx-html") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "text/plain; charset=utf-8")
                    self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(resp.headers.get("X-Tams-Truncated"), "false")
                    self.assertEqual(resp.read(), html_bytes)

                # 2. JSON text preview endpoint returns metadata + truncation
                txt_json = json.loads(
                    urllib.request.urlopen(f"{url}/api/library/preview_text?transfer_id=tx-big").read().decode()
                )
                self.assertTrue(txt_json["ok"])
                self.assertTrue(txt_json["truncated"])
                self.assertEqual(txt_json["shown_bytes"], MAX_TEXT_PREVIEW_BYTES)

                # 3. Binary file with .txt extension rejected (415)
                with self.assertRaises(urllib.error.HTTPError) as ctx_bin_txt:
                    urllib.request.urlopen(f"{url}/api/library/preview_text?transfer_id=tx-bintxt")
                self.assertEqual(ctx_bin_txt.exception.code, 415)
                body = json.loads(ctx_bin_txt.exception.read().decode())
                self.assertTrue(body["is_binary"])

                # 4. Audio full 200 advertises Accept-Ranges, Range returns 206, invalid returns 416
                with urllib.request.urlopen(f"{url}/api/library/preview?transfer_id=tx-aud") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
                    self.assertEqual(resp.read(), audio_bytes)

                req_rng = urllib.request.Request(
                    f"{url}/api/library/preview?transfer_id=tx-aud",
                    headers={"Range": "bytes=0-7"},
                )
                with urllib.request.urlopen(req_rng) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.headers.get("Content-Range"), f"bytes 0-7/{len(audio_bytes)}")
                    self.assertEqual(resp.read(), audio_bytes[:8])

                req_bad = urllib.request.Request(
                    f"{url}/api/library/preview?transfer_id=tx-aud",
                    headers={"Range": "bytes=999-1000"},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_416:
                    urllib.request.urlopen(req_bad)
                self.assertEqual(ctx_416.exception.code, 416)

                # 5. Video & PDF preview endpoints succeed
                with urllib.request.urlopen(f"{url}/api/library/preview?transfer_id=tx-vid") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "video/mp4")
                with urllib.request.urlopen(f"{url}/api/library/preview?transfer_id=tx-pdf") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "application/pdf")

                # 6. Custom configured output_dir allowed, unmanaged outside path rejected
                with urllib.request.urlopen(f"{url}/api/library/preview?transfer_id=tx-custom") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "image/png")

                with self.assertRaises(urllib.error.HTTPError) as ctx_out:
                    urllib.request.urlopen(f"{url}/api/library/preview?transfer_id=tx-out")
                self.assertEqual(ctx_out.exception.code, 404)

                # 7. Unsupported format (415) and remote-only file (400)
                with self.assertRaises(urllib.error.HTTPError) as ctx_unsup:
                    urllib.request.urlopen(f"{url}/api/library/preview?transfer_id=tx-bin")
                self.assertEqual(ctx_unsup.exception.code, 415)

                with self.assertRaises(urllib.error.HTTPError) as ctx_remote:
                    urllib.request.urlopen(f"{url}/api/library/preview?transfer_id=tx-remote")
                self.assertEqual(ctx_remote.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()

    def test_ui_modal_and_fallback_wiring(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        js = (ROOT / "src" / "tams" / "ui_shared.js").read_text(encoding="utf-8")

        for blob in (html, css, js):
            self.assertEqual(redact_secrets(blob), blob)

        for token in (
            'id="previewModalBackdrop"',
            'id="previewModal"',
            'id="libPreview"',
            'id="btnPreviewPrev"',
            'id="btnPreviewNext"',
            'id="btnPreviewClose"',
            "function closePreviewModal()",
            "function stepPreviewModal(",
            "function _stopActivePreviewMedia()",
            "/api/library/preview_text?transfer_id=",
            "pre.textContent = d.text",
            "Preview not supported for this format",
            "Stored remotely — download to preview locally",
            "lib-name-btn",
            "lib-card-thumb-btn",
            "Actual size",
        ):
            self.assertIn(token, html, msg=f"missing {token}")

        self.assertIn(".preview-modal", css)
        self.assertIn(".preview-text-pre", css)
        self.assertIn(".preview-fallback", css)
        self.assertIn("eye:", js)


if __name__ == "__main__":
    unittest.main()
