"""Phase 80 tests: live-region hygiene, dialog focus containment/restoration, non-color cues, responsive CSS, locale parity."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.security import redact_secrets


class TestPhase80AccessibilityResponsive(unittest.TestCase):
    def test_live_region_hygiene_and_sr_coalescing(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        # High-frequency / whole-tree containers must NOT carry aria-live="polite"
        self.assertIn('<div id="sessionRecoveryList" class="recovery-list"></div>', html)
        self.assertIn('<ul id="vizEventsFeed" class="viz-events-list">', html)
        self.assertIn('<div class="avail-stats-grid">', html)
        self.assertNotIn('id="vizEventsFeed" class="viz-events-list" aria-live', html)
        self.assertNotIn('id="sessionRecoveryList" class="recovery-list" aria-live', html)
        self.assertNotIn('class="avail-stats-grid" aria-live', html)

        # Coalescing / deduplication announcer markers
        for marker in (
            "window._srLastMsg",
            "window._srLastAt",
            "window._srTimer",
            "function announceSr(msg, opts = {})",
            "Visualizer playback started.",
            "Visualizer playback paused.",
        ):
            self.assertIn(marker, html, f"Missing live-region marker: {marker}")

    def test_dialog_focus_containment_and_restoration(self) -> None:
        html = (ROOT / "src" / "tams" / "ui_static.html").read_text(encoding="utf-8")
        for marker in (
            "let _uploadDialogReturnFocus = null;",
            "_trapFocusInContainer(_uploadDialog, e)",
            "_uploadDialog.addEventListener('close'",
            "_trapFocusInContainer(dlg, e)",
            "prevFocus && prevFocus.isConnected && prevFocus.offsetParent !== null",
            "_trapFocusInContainer(document.getElementById('shortcutsModal'), e)",
            "_trapFocusInContainer(document.getElementById('previewModal'), e)",
            "_trapFocusInContainer(document.getElementById('libDetails'), e)",
        ):
            self.assertIn(marker, html, f"Missing focus-trap marker: {marker}")

    def test_non_color_status_cues_focus_rings_and_responsive_css(self) -> None:
        shared = (ROOT / "src" / "tams" / "ui_shared.js").read_text(encoding="utf-8")
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        self.assertIn("badge-cue", shared)
        self.assertIn("const cue = cls === 'ok' ? '✓'", shared)
        for css_marker in (
            ".badge-cue",
            "border-style: dashed;",
            "@media (max-width: 1120px)",
            ".viz-split-grid",
            "#vizSavedBench",
            ".cmap-view-btn:focus-visible",
            ".cmap-row-btn:focus-visible",
            ".breadcrumb-link:focus-visible",
            ".hold-confirm-btn:focus-visible",
            ".studio-toggle input:focus-visible + .studio-toggle-track",
            ".viz-mode-badge",
            ".guest-privacy-note",
            "overflow-wrap: anywhere;",
        ):
            self.assertIn(css_marker, css, f"Missing CSS marker: {css_marker}")

    def test_locale_key_parity_and_secret_hygiene(self) -> None:
        locales_path = ROOT / "src" / "tams" / "locales.json"
        data = json.loads(locales_path.read_text(encoding="utf-8"))
        self.assertIn("en", data)
        self.assertIn("ur-Latn", data)
        en_keys = set(data["en"].keys())
        ur_keys = set(data["ur-Latn"].keys())
        self.assertEqual(en_keys, ur_keys)
        for loc in ("en", "ur-Latn"):
            for k, v in data[loc].items():
                self.assertTrue(str(v).strip(), f"Empty translation for {loc}.{k}")

        for path in (
            ROOT / "src" / "tams" / "ui_static.html",
            ROOT / "src" / "tams" / "ui_shared.js",
            ROOT / "src" / "tams" / "ui_theme.css",
            locales_path,
            Path(__file__),
        ):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(redact_secrets(text), text, f"Secret pattern flagged in {path.name}")


if __name__ == "__main__":
    unittest.main()
