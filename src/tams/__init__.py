"""TAMS — Token-Aware Multipath Scheduling package metadata."""

from typing import Any

APP_NAME = "TAMS Desktop"
__version__ = "1.2.0"
RELEASE_DATE = "2026-12-27"
RELEASE_CHANNEL = "local-desktop"
UPDATE_POLICY = (
    "Offline-first local desktop release. TAMS does not run background telemetry "
    "or automatic downloads; install newer builds manually when released."
)
RELEASE_NOTES: tuple[dict[str, Any], ...] = (
    {
        "version": "1.2.0",
        "date": "2026-12-27",
        "title": "Adaptive Studio & Standalone Windows Release Candidate",
        "highlights": (
            "Standalone Windows x64 executable (TAMS.exe) with native Edge WebView2 window and offline browser fallback.",
            "New TAMS brand logo (app icon, favicon, sidebar mark) and skippable MP4 startup animation respecting reduced motion.",
            "Adaptive Studio redesign (Phases 71–82): File Library home, Transfer Center batch groups, Visual Chunk Map, Interactive Network Visualizer, and Admin Studio.",
            "Verified single-instance coordination, graceful shutdown pausing active transfers, and secret-redacted file logging under the user data directory.",
        ),
    },
    {
        "version": "1.1.0",
        "date": "2026-12-25",
        "title": "Calm Workspace Desktop Release",
        "highlights": (
            "Unified Calm Workspace interface with separate User and Admin views plus light/dark themes.",
            "Single-click SHA-256 verified downloads, file previews, collections, search filters, and Transfer Center.",
            "Recycle Bin with API-backed permanent deletion and honest provider retention notes.",
            "Secret-free catalog backup & restore, keyboard navigation, reduced-motion setting, and readable diagnostics.",
        ),
    },
)

__all__ = [
    "APP_NAME",
    "RELEASE_CHANNEL",
    "RELEASE_DATE",
    "RELEASE_NOTES",
    "UPDATE_POLICY",
    "__version__",
]
