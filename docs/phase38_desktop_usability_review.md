# TAMS Phase 38 — Desktop Usability Review (Calm Workspace)

**Date:** 2026-12-25  
**Scope:** Automated regression checks, live browser walkthrough at `1280×800` and `720×800` on an isolated temporary local server (`http://127.0.0.1:8788`), targeted fixes for all confirmed usability/layout blockers, and pre-packaging release readiness checklist.  
**Design reference:** [tams_calm_workspace_design.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/tams_calm_workspace_design.md).  
**Dependencies added:** None. **Secrets stored:** None.

## 1. Issues Found & Fixed During Phase 38

| # | Issue | Fix Applied | Verification |
| --- | --- | --- | --- |
| 1 | Intermittent `/api/batch` counter mismatch (`4 != 6` in `test_phase29_batch_progress.py`) because `summary` and `jobs` read SQLite separately | Updated `BatchQueueStore.aggregate_summary(jobs=...)` ([batch_queue.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/batch_queue.py)) and `TransferService.get_batch_status()` ([ui_service.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_service.py)) to aggregate one snapshot | Verified in `tests/test_phase38_usability_review.py` & `tests/test_phase29_batch_progress.py` |
| 2 | Sidebar active/selected button contrast lost on hover/focus in both Light and Dark themes (CSS specificity collision) | Raised specificity for `.ws-btn[aria-selected="true"]` and `.nav-item[aria-selected="true"]` including `:hover:not(:disabled)` and `:focus-visible` ([ui_theme.css](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_theme.css)) | Verified live in browser (`Dark` and `Light` themes) |
| 3 | Empty red-bordered `#errorBanner` box visible on initial load before any error occurred | Added `.banner:empty { display: none !important; }` ([ui_theme.css](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_theme.css)) and initial `style="display:none"` ([ui_static.html](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_static.html)) | Verified live after reload at `1280×800` |
| 4 | `"Unavailable"` in `Estimated ETA` KPI split mid-word (`Unavaila / ble`) | Switched `.kpis` to `repeat(auto-fit, minmax(120px, 1fr))` and `.kpi .val` to `word-break: normal` ([ui_theme.css](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_theme.css)) | Verified live on single line at `1280×800` |
| 5 | Sidebar Light/Dark theme toggle reverted when opening `Settings` | Updated `toggleTheme()` to sync `#setTheme` and persist via `POST /api/settings` ([ui_static.html](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_static.html)) | Verified live (`Light -> Settings -> Dark -> Settings`) |
| 6 | Squeezed `File` column (`42.7px` in Library at `720×800`), clipped `Actions`, and right-column Batch Queue overflow at `1280×800` | Added `.grid > * { min-width: 0; }`, balanced `.grid` (`minmax(280px, 340px) minmax(0, 1fr)`), `.filename-cell` (`min-width: 110px; max-width: 240px`), `.actions-cell` (`flex-wrap: wrap`), and compact narrow-screen table padding ([ui_theme.css](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_theme.css)) | Verified live: **0 horizontal overflow** on both `1280×800` Upload and `720×800` Library; all 8 Library columns & 4 action controls visible inside `647.2px` |
| 7 | Counter scope clarity | Labeled `Live Progress (Active File)`, `Chunks Sent (Per Destination)`, and `Batch totals:` ([ui_static.html](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_static.html)) | Verified in `tests/test_phase38_usability_review.py` and live browser |

## 2. Live Browser Review Matrix (`http://127.0.0.1:8788`)

Host-observed origins verified (`BROWSER_HOST_FACTS`): `http://127.0.0.1:8788`, `blocked_origins: none`. Captured review screenshots:
- `final_step_61.png` (initial full walkthrough)
- `final_step_82.png` (post-fix verification of issues 1–5)
- `final_step_92.png` (final overflow verification at `1280×800` and `720×800`)

| Check | Viewport / Theme | Result | Notes |
| --- | --- | --- | --- |
| Sticky sidebar, icons, contextual header, primary `Upload` action | `1280×800`, Dark & Light | **PASS** | Active/hovered/focused tab contrast crisp in both themes |
| Empty states (`Queue empty`, `No matching files`, `No activity yet`) | `1280×800`, Light/Dark | **PASS** | No empty error box rendered on load |
| Empty Upload validation + dismissible actionable error banner | `1280×800` | **PASS** | Shows `No source file selected.` + `Next step:` + `×` dismiss |
| 3-file batch upload (`sample_small.bin`, `sample_medium.bin`, `100+` char filename) | `1280×800` | **PASS** | Reconciled `Batch totals: 3 job(s) · 516,384 B (100%) · chunks 4/4`; `Pause`/`Resume`/`Cancel` inside card; zero page overflow |
| Expandable diagnostic breakdown (`Chunks Sent (Per Destination)`) | `1280×800` | **PASS** | Sparkline and per-destination table present |
| Library search + contextual `Retrieve` modal + SHA-256 verification + `Details` panel | `1280×800` | **PASS** | No native browser `prompt()`; verified `200,000 B` with SHA-256 and working `Close` button |
| Dedicated `Settings` view + theme sync | `1280×800`, Light & Dark | **PASS** | Sidebar toggle persists cleanly to Settings dropdown |
| `Activity` timeline | `1280×800` | **PASS** | Verified retrieval event displayed (note: batch upload completions are not yet emitted to Activity feed — non-blocking minor note) |
| `Admin` workspace (`Overview` 4 cards -> `Providers`, `Experiments`, `Reports`) | `1280×800`, Light & Dark | **PASS** | Access-control honesty notice visible; no giant tables on Overview; 35 saved runs chart/table & export links accessible |
| Narrow viewport `Library` (all 3 files incl. long filename) | `720×800` | **PASS** | Sidebar collapses to top bar; entire 8-column table (`647.2px`) fits without horizontal scroll; all 4 action controls visible |
| Narrow viewport `Upload` | `720×800` | **PASS** | Single-column stacking; zero horizontal overflow |

## 3. Checks Still Needed Before Packaging (Manual / Human Only)

- [ ] Physical Windows display scaling visual check at `100%`, `125%`, `150%`, and `175%`.
- [ ] OS-level `prefers-reduced-motion` toggle verification in Windows Settings.
- [ ] Live Windows Explorer **Reveal** action check on a verified output file.
- [ ] Unassisted first-time human walkthrough (3 files via Browse/drag-and-drop -> inspect batch -> retrieve 1 file -> review Admin report).
- [ ] Live Telegram testing remains **blocked** in Pakistan (`api.telegram.org:443` unreachable); evaluated in mock mode only.

## 4. Non-Blocking Limitations

- **Batch upload events in Activity feed:** Verified retrievals appear in Activity; ordinary batch-upload completions currently appear in Batch Queue/Library without emitting a separate Activity row.
- **View separation is organizational only:** User/Admin workspace separation does not enforce authentication or role-based access control.
- **Chat platforms are not durable storage:** Discord and Telegram carry no long-term retention or SLA guarantee.
