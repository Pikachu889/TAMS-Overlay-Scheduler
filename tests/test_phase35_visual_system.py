"""Phase 35 tests: Calm Workspace CSS theme, WCAG AA contrast, and shared components."""

from __future__ import annotations

import re
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.security import redact_secrets
from tams.ui_service import TransferService, make_handler


def _rel_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    rgb = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_ratio(fg: str, bg: str) -> float:
    l1, l2 = _rel_luminance(fg), _rel_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _extract_tokens(css_text: str, selector_regex: str) -> dict[str, str]:
    match = re.search(selector_regex + r"\s*\{([^}]*)\}", css_text, re.DOTALL)
    assert match is not None, f"Block not found for {selector_regex}"
    return dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})\s*;", match.group(1)))


class TestPhase35VisualSystem(unittest.TestCase):
    def test_theme_tokens_states_and_wcag_aa_contrast(self) -> None:
        css_path = ROOT / "src" / "tams" / "ui_theme.css"
        css = css_path.read_text(encoding="utf-8")
        self.assertEqual(redact_secrets(css), css)

        # Required scales, motion preference, and component states
        for marker in (
            "--space-1: 4px;",
            "--space-2: 8px;",
            "--space-3: 12px;",
            "--space-4: 16px;",
            "--space-5: 24px;",
            "--space-6: 32px;",
            "--text-base: 0.9375rem;",
            "prefers-reduced-motion: reduce",
            ":hover:not(:disabled)",
            ":focus-visible",
            ":disabled",
            '[aria-busy="true"]',
            '[aria-invalid="true"]',
            ".file-row",
            ".empty-state",
            ".tams-dialog",
            ".loading-state",
            ".badge-dot",
            '[data-theme="dark"] #wsAdmin',
        ):
            self.assertIn(marker, css)

        light = _extract_tokens(css, r':root,\s*\[data-theme="light"\]')
        dark = _extract_tokens(css, r'\[data-theme="dark"\]')
        admin_dark = dict(dark)
        admin_dark.update(_extract_tokens(css, r'\[data-theme="dark"\]\s+#wsAdmin'))

        for theme_name, tok in (("light", light), ("dark", dark), ("admin_dark", admin_dark)):
            pairs = [
                ("text/bg", tok["--text"], tok["--bg"]),
                ("text/panel", tok["--text"], tok["--panel"]),
                ("muted/bg", tok["--muted"], tok["--bg"]),
                ("muted/panel", tok["--muted"], tok["--panel"]),
                ("accent-btn", tok["--accent-ink"], tok["--accent"]),
                ("accent-link", tok["--accent"], tok["--panel"]),
                ("ok", tok["--ok-ink"], tok["--ok-bg"]),
                ("warn", tok["--warn-ink"], tok["--warn-bg"]),
                ("err", tok["--err-ink"], tok["--err-bg"]),
                ("danger-btn", tok["--danger-ink"], tok["--danger-bg"]),
            ]
            for label, fg, bg in pairs:
                ratio = _contrast_ratio(fg, bg)
                self.assertGreaterEqual(
                    ratio,
                    4.5,
                    f"{theme_name} {label} ({fg} on {bg}) contrast {ratio:.2f}:1 < 4.5:1",
                )

    def test_adaptive_studio_contrast(self) -> None:
        css = (ROOT / "src" / "tams" / "ui_theme.css").read_text(encoding="utf-8")
        light = _extract_tokens(css, r'\[data-design="adaptive"\]')
        dark = {**light, **_extract_tokens(css, r'\[data-design="adaptive"\]\[data-theme="dark"\]')}
        for theme, tokens in (("light", light), ("dark", dark)):
            for surface in ("--canvas", "--layer", "--layer-raised"):
                for foreground in ("--text", "--muted", "--primary"):
                    with self.subTest(theme=theme, foreground=foreground, surface=surface):
                        self.assertGreaterEqual(_contrast_ratio(tokens[foreground], tokens[surface]), 4.5)
                for foreground in ("--focus", "--control-border", "--secondary"):
                    with self.subTest(theme=theme, foreground=foreground, surface=surface):
                        self.assertGreaterEqual(_contrast_ratio(tokens[foreground], tokens[surface]), 3)
            for foreground, background in (
                ("--accent-ink", "--primary"),
                ("--accent-ink", "--accent-hover"),
                ("--selected-ink", "--accent-soft"),
                ("--ok-ink", "--ok-bg"),
                ("--warn-ink", "--warn-bg"),
                ("--err-ink", "--err-bg"),
            ):
                with self.subTest(theme=theme, foreground=foreground, background=background):
                    self.assertGreaterEqual(_contrast_ratio(tokens[foreground], tokens[background]), 4.5)

    def test_theme_css_and_shared_components_served(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            service = TransferService(
                config_path=base / "missing.json",
                db_path=base / "h.db",
                work_dir=base / "runs",
                settings_path=base / "settings.json",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{url}/ui_theme.css") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/css", resp.headers.get("Content-Type", ""))
                    css = resp.read().decode("utf-8")
                    self.assertIn("#087F78", css)
                    self.assertIn("#51C7BA", css)

                js = urllib.request.urlopen(f"{url}/ui_shared.js").read().decode("utf-8")
                for fn in ("renderEmptyState", "renderFileRow", "renderLoadingState", "badge-dot"):
                    self.assertIn(fn, js)

                html = urllib.request.urlopen(f"{url}/").read().decode("utf-8")
                self.assertIn('<link rel="stylesheet" href="/ui_theme.css" />', html)
                self.assertIn("window.TamsShared.renderEmptyState", html)
                self.assertIn("window.TamsShared.renderFileRow", html)
                self.assertIn("teal=TAMS", html)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
