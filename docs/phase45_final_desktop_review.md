# TAMS Phase 45 — Final Desktop Experience Review

**Date:** 2026-12-25  
**Scope:** End-to-end review of Phases 39–44 before rebuilding the Windows desktop package — combining automated 11-step walkthrough verification ([test_phase45_desktop_review.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/tests/test_phase45_desktop_review.py)), live browser walkthrough on an isolated temporary local mock instance (`http://127.0.0.1:8789`), targeted fixes for all confirmed defects, and final regression checks.  
**Design reference:** [tams_calm_workspace_design.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/tams_calm_workspace_design.md).  
**Dependencies added:** None. **Secrets stored:** None. **Live network transfers run:** None (local mocks only).

---

## 1. Issues Found & Fixed During Phase 45

| # | Issue | Root Cause | Fix Applied | Verification |
|---|---|---|---|---|
| 1 | Sidebar Light/Dark theme toggle silently reset other preferences (`output_dir`, `library_view`, `onboarding_completed`, `default_scheduler`, `recent_output_dirs`) | `toggleTheme()` called `POST /api/settings` with only `{ theme: next }`, which validates missing fields against defaults | Added `SettingsStore.set_theme()` ([settings.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/settings.py)), `POST /api/settings/theme` ([ui_service.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_service.py)), and wired `toggleTheme()` to it ([ui_static.html](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_static.html)) | Verified in `tests/test_phase45_desktop_review.py` |
| 2 | Sidebar language selector did not persist to `settings.json` or sync with `#setLocale` | `changeLocale()` wrote only to `localStorage` | Added `SettingsStore.set_locale()`, `POST /api/settings/locale`, synced `#setLocale` in `applyLocale()`, and called `/api/settings/locale` in `changeLocale()` | Verified in `tests/test_phase45_desktop_review.py` |
| 3 | Library `⋯` menu clipped inside 1-row table and failed mouse click on `Details` | `.lib-table-wrap` had `overflow-x: auto`, causing CSS to compute `overflow-y: auto` and clip `position: absolute` popovers | Switched `.ctx-popover` to `position: fixed; z-index: 160` ([ui_theme.css](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_theme.css)), added `_positionCtxPopover()` viewport-clamped positioning + scroll/resize auto-close + deferred `.ctx-item` close ([ui_static.html](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_static.html)) | Re-verified live on `http://127.0.0.1:8789` (popover unclipped at `175×178`; direct mouse click opened Details cleanly) |
| 4 | Duplicate `VERIFIED` toasts stacked and persisted after download | `applyStatusUpdate()` called `showStatus('VERIFIED — ...')` on every `2.5s` poll tick, exceeding `showToast()`'s `1.5s` dedup window | Added `opts.silentToast` in `showStatus()` and tracked `window._lastVerifiedToastTid` per `transfer_id` in `applyStatusUpdate()` ([ui_static.html](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_static.html)) | Re-verified live across `6s`: only 2 distinct download lifecycle toasts appeared, then auto-dismissed to `0` |
| 5 | Mid-extension `.bin` wrapping (`...bi` / `n`) in Library Grid cards | `.filename-cell` inherited `word-break: break-word` into narrow `220px` Grid card titles | Added `overflow-wrap: break-word; word-break: normal; max-width: none;` on `.lib-card-name` and widened `.lib-grid` cards to `minmax(250px, 1fr)` ([ui_theme.css](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_theme.css)) | Re-verified live on `v1.1.0` (`final_step_65.png`): `f64db3_tams_welcome_sample.bin` fits cleanly on **one single unbroken line** inside the `303.5 × 257.5 px` card (`0 px` overflow) |

---

## 2. Complete 11-Journey Review Matrix

Host-verified browser origins (`BROWSER_HOST_FACTS`): `http://127.0.0.1:8789`, `blocked_origins: none`, `0` JS console errors. Screenshots:
- `browser_evidence/a99ccbf0-1301-4649-9280-df6e9285c1e7/final_step_47.png` (Light theme Upload + Welcome + KPIs + toast)
- `browser_evidence/a99ccbf0-1301-4649-9280-df6e9285c1e7/final_step_59.png` (Post-fix verification)

| # | Journey | Automated Test | Live Browser (`127.0.0.1:8789`) | Result & Notes |
|---|---|---|---|---|
| 1 | First launch | PASS | PASS | `#welcomeCard`, breadcrumb `User Workspace > Upload`, 3 ready `mock:` simulators, no empty error banner |
| 2 | Selecting multiple files | PASS | *(single guided sample live)* | 3 distinct files incl. 110+ char filename staged via `/api/stage_file` |
| 3 | Uploading | PASS | PASS | Guided 1 MiB sample uploaded (`92.05 Mbps`); 3-file batch reconciled atomically with `0` downloaded bytes |
| 4 | Navigating during a transfer | PASS | PASS | `#sidebarLiveStatus`, breadcrumb updates, and `ArrowDown` keyboard tab switch verified |
| 5 | Searching the library | PASS | PASS | Search, List/Grid toggle, Favorites pill, `⋯` → Details (plain-language summary first, `Technical details` collapsed) all passed after Defect 3 fix |
| 6 | Downloading with one action | PASS | PASS | Single `Download` verified SHA-256 (`1,048,576 B`), reused valid local copy on 2nd click (`0` remote bytes fetched), clean auto-dismissing toast after Defect 4 fix |
| 7 | Handling a failed retrieval | PASS | *(automated only)* | Missing remote blob returns `400` (`state="failed"`), identifies `Chunk 0` + provider + `missing_object`, preserves manifest intact |
| 8 | Revealing a saved file | PASS *(mocked `Popen`)* | *(manual Explorer check still needed)* | Enforces managed path safety and invokes Explorer with `shell=False` |
| 9 | Changing themes & locale | PASS | PASS | Dark ↔ Light toggle syncs cleanly with Settings and preserves `output_dir`, `library_view`, `onboarding_completed`, and `locale` after Defects 1–2 fixes |
| 10 | Viewing an admin report | PASS | PASS | Overview uncluttered (4 cards + separate local Uploaded/Downloaded/Verified strip); Providers shows availability & usage; Experiments shows mode scope badge, TAMS vs RR cards, collapsible 35-row table; Reports syncs `mode=live` & updates CSV/JSON/MD URLs |
| 11 | Restarting the application | PASS | *(automated only)* | Full server shutdown + fresh `TransferService(..., persist_mock=True)` retains settings, favorites, 3 catalog entries, and downloads/verifies the 3rd (long-filename) file into remembered `output_dir` |

### Viewport & Scaling Overflow Matrix (Live Browser)

| Viewport / DPI Equivalent | View | Horiz. Scroll Delta | Overflow? |
|---|---|---:|---|
| `1280×800` (100%) | User → Upload / Library, Admin → Experiments | `0 px` | No |
| `720×800` (narrow) | User → Library, Admin → Experiments (collapsed & expanded table inside scroll container) | `0 px` | No (page-level) |
| `1024×640` (125% DPI equiv.) | User → Upload / Library | `0 px` | No |
| `853×533` (150% DPI equiv.) | User → Upload / Library | `0 px` | No |

---

## 3. Remaining Manual Checks & Honest Limitations

### Manual checks still recommended before final release sign-off
- [ ] Physical Windows display scaling check at `100%`, `125%`, `150%`, and `175%` on the desktop monitor (direct DOM `fontSize` injection was unavailable in the browser sandbox; equivalent scaled viewports passed with `0 px` overflow).
- [ ] Physical OS-level `prefers-reduced-motion` toggle verification in Windows Settings.
- [ ] Live Windows Explorer **Reveal** action check on a verified local file.
- [ ] Stop any running `dist\tams-desktop-1.0.0-windows` launcher (`Stop-TAMS.bat`) before rebuilding the final Windows package via `scripts/build_windows_package.py`.

### Honest limitations
- **Workspace separation is organizational only:** User and Admin views do not enforce authentication or role-based access control.
- **Chat platforms are not durable storage:** Discord and Telegram carry no long-term retention or SLA guarantee.
- **Live Telegram remains blocked in Pakistan:** `api.telegram.org:443` is unreachable locally; Telegram continues to be validated via mock/simulated tests.
- **Harmless Python 3.15 unittest stderr:** Expected `HTTPError` 400/404/409/415 responses inside mocked tests emit stdlib `tempfile` `ResourceWarning` lines.

---

## 4. Packaging Readiness Verdict

**Packaged as `TAMS Desktop v1.1.0`:** Built cleanly to `dist/tams-desktop-1.1.0-windows/` (`42` files) and `dist/tams-desktop-1.1.0-windows.zip` (`147,134` bytes, SHA-256 `6F3CB9A999F7857610B087FCDFF5EB8339B123461A39BDC23722D7B7C95EC72C`) without disturbing the existing running `v1.0.0` launcher. All 92 automated tests pass, `secret_scan_hits=0`, and all 5 defects identified during Phase 45 are fixed and verified.
