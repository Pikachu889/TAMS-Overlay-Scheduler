# TAMS Adaptive Studio redesign · Phases 71–82

**Phases 71–82 implemented and verified.** See [the final review](phase82_visual_testing_and_final_review.md) and [the handoff](agent_handoff.md) for the pass/fail/unrun matrix, sanitized screenshots, and verification results. The unnumbered standalone release package requires separate explicit authorization.

## Objective and starting point

Make the File Library the everyday home of TAMS. A guest can select several files, understand the upload plan, follow each transfer, return later and download a verified file with one action. An authenticated administrator can inspect provider behavior and demonstrate Round Robin (RR) versus Token-Aware Multipath Scheduling (TAMS) without crowding the guest workflow.

The roadmap and `docs/agent_handoff.md` record work through Phase 70 and a subsequent admin authentication and minimal guest logging task, with confirmation pending. Source inspection found the corresponding UI and service hooks. This is a planning baseline, not a fresh runtime verification. Preserve the current worktree, including untracked project files. No root or docs AGENTS.md was found at inspection time.

| Area | Existing implementation to inspect and reuse |
|---|---|
| Presentation | `src/tams/ui_static.html` contains markup and inline behavior including switchWorkspace, switchView, switchAdminView, loadLibrary and toggleFavorite. Check event handlers, selectors and tests before moving elements. |
| Shared UI | `src/tams/ui_theme.css` supplies Calm Workspace variables. `ui_shared.js` supplies formatting and progress helpers. Retain locale behavior in `locales.json` and preference handling in `settings.py`. Source filenames in this plan are relative to src/tams unless specified. |
| Guest workflows | Reuse previews, collections, filters, transfer center, activity history, recycle bin, backup, diagnostics and preferences. Preserve Phase 66–68 behavior in `availability_monitor.py`, `transfer_planner.py` and `session_recovery.py`. |
| Service and access | `ui_service.py` enforces protected GET and POST routes using `admin_auth.py`. Preserve #adminLoginGate, #adminProtectedContent, session status and logout behavior. Existing #adminGuestTable is a separate restricted feature. |
| Visualization | `chunk_map.py` and `network_visualizer.py` already supply data. #adminNetworkVisualizerCard lives in Scheduling Experiments. Reuse existing traces, playback, sampling and live snapshots. |
| Desktop | Inspect `desktop.py`, `launcher.py` and `docs/windows_packaging_and_release.md`. Keep browser and launcher workflows working. |

## Execution contract for future agents

1. At each authorized start, check git status, applicable AGENTS.md files, README.md, TAMS_CONTINUATION_ROADMAP.md, this plan, the short handoff and relevant tests. Read the applicable guidance under `.agents/skills/` for tams-calm-design, tams-ui-workflows and tams-usability-review, plus `docs/tams_calm_workspace_design.md`. Read only the relevant source sections.
2. Adaptive Studio replaces the older palette and layout direction for this redesign. Retain the earlier guidance on focused tasks, real telemetry, privacy and accessibility. Use **Download** for the complete retrieval and save flow. Show a representative screen before expanding a visual change across the application.
3. Work on the approved phase alone. Inspect what already works, identify missing behavior and migrate incrementally in the existing Python and static HTML/CSS/JS architecture. Preserve selectors where feasible. If a selector must change, migrate all callers and update tests without weakening behavioral assertions. Check how assets are served and bundled before splitting files. Prefer existing dependencies and local assets.
4. Preserve scheduling, provider adapters, manifests, persistence, reconstruction, integrity checks, retry semantics and experimental results. Keep guest actions account-free and server-side admin checks intact. Never expose credentials, private configuration, full paths or raw telemetry in screenshots, fixtures, logs or handoffs. Use synthetic examples for review. No new identifying collection, tracking or external services.
5. For each screen define its primary action, focus order, empty, loading, partial, failed and recovered states. Preserve selection, scroll and active transfers across navigation. Display unavailable values honestly. Keep provider details in the service layer and detailed metrics in Admin Studio.
6. At each phase boundary run focused tests and a UI walkthrough, update the roadmap and `docs/agent_handoff.md` with phase, files, decisions, results, limitations and next action. Compact context when supported after saving the handoff. Resume from the handoff and relevant plan section. Never infer approval from compaction.
7. Report changed files, actual commands and outcomes, manual reproduction steps, limitations and the proposed next phase. Mark skipped or blocked checks explicitly. Stop for confirmation. No automatic commits or packaging.

## Design specification

Use semantic tokens, mapping existing names to the new values during migration. Use violet for primary actions, cyan for secondary emphasis and measured network activity. Reserve status colors for their meanings. Keep the same component language in both workspaces.

| Token | Dark | Light |
|---|---|---|
| Background | #111318 | #F5F6F9 |
| Surface | #1B1E26 | #FFFFFF |
| Elevated surface | #252936 | #EEF0F5 |
| Primary | #8B85FF | #6258E8 |
| Secondary | #50C7E8 | #087D9C |
| Success | #45C69A | #16845F |
| Warning | #F2B65E | #A86A12 |

Use Segoe UI or locally available Inter with system fallbacks. Define heading, body, caption and tabular metric styles. Use consistent outline icons, 4/8/12/16/24/32 px spacing, 10–14 px card radii, 6–10 px control radii, restrained shadows and clear hierarchy. Avoid excessive borders, glow, gradients, glass and decorative motion. Derive text, muted, danger, border, focus and on-accent tokens after contrast checks. Aim for 4.5:1 normal text and 3:1 large text and essential control boundaries. Pair status color with text or symbols.

| Interaction | Duration |
|---|---|
| Hover | 100–150 ms |
| Button press | 90–120 ms |
| Toggle | 180–240 ms |
| Menu | 150–220 ms |
| Panel | 220–300 ms |
| Page | 200–280 ms |
| Success feedback | 300–500 ms |

Use shared easing, short travel and interruptible transitions. Prefer opacity and transforms. Never delay actions for decoration. Respect reduced motion from the first component. Provide immediate state changes and static equivalents. Reserve continuous motion for actual activity or explicitly playing a labeled replay.

## Phase 71 — Design system and application foundations

- Audit variables, inline overrides, existing shared helpers and theme persistence. Define color, typography, spacing, radius, elevation, duration and easing tokens. Preserve existing saved preferences. Support System, Light and Dark, reacting to OS changes only in System.
- Build reusable buttons, inputs, toggles, segmented tabs, cards, dialogs, menus, notifications and progress components. Cover default, hover, focus-visible, pressed, selected, disabled, loading, error and success states.
- Prepare a development-only component preview and a representative Library example with synthetic data. Document component usage, theme mapping and design decisions. Leave navigation and screen migrations for their phases.

**Acceptance** — Review both palettes, keyboard focus, contrast, system switching and persistence after reload. Show the preview before broader rollout. Start with tests for Phases 35, 37 and 53.

## Phase 72 — Application shell and navigation

- Build a collapsible sidebar, top bar with workspace context and global search entry, consistent page headings, main content, optional right details panel and compact bottom transfer indicator. Preserve the current upload entry until Phase 74.
- Guest navigation includes Library, Transfers, Activity and Preferences. Keep collections, recycle bin, backups and onboarding reachable. Admin Studio opens through the existing session check. Retain a clear return to the guest workspace.
- Remember sidebar state. Collapse to a drawer on narrow windows, with details in a dismissible overlay when needed. Maintain focus, scroll and transfer state across view changes.

**Acceptance** — Navigate all existing destinations by keyboard and pointer, resize and reload, return from Admin Studio and confirm no protected data loads before authentication. Check Phases 36, 42–44 and admin auth tests.

## Phase 73 — File Library redesign

- Make Library the default destination while preserving first-run onboarding. Put Upload beside the heading. Offer grid/list views, thumbnails with format icons as fallback, recent files, favorites, collections, search and filters.
- Preserve stable file IDs across sorting, filtering, moving and multi-selection. Show contextual batch actions and edge-aware action menus. Keep one visible Download per eligible item. Preview and favorite controls must be independently operable.
- Open metadata, availability, last check and verification details in context. Differentiate metadata availability from verified content. Include empty library, no matches, delayed loading, partial failure and retry. Keep transitions stable when items move.

**Acceptance** — Exercise long and duplicate filenames, mixed formats, no results, multiple selection, favorite persistence, menu placement and return from details. Check Phases 39, 41, 46–48, 54–55 and 66.

## Phase 74 — Upload and download experience

- Use a focused dialog with one shared selection flow for drop and multi-file Browse. Show filenames, sizes, removable rows and total size. Recompute estimated duration and chunk count using the existing planner when selection changes. Mark uncertain estimates and keep advanced details collapsed.
- Transform the upload action into genuine batch progress. Preserve per-file tracking if the dialog closes. Prevent duplicate submissions. Group success notices and keep failures actionable.
- Download invokes existing retrieval, verification and save steps once. Reuse a valid local result where supported. Handle missing data, failed verification and save cancellation explicitly. Distinguish browser handoff from confirmed disk save.

**Acceptance** — Select three files by each method, remove one, check recalculation, upload and return later to download. Verify no automatic round trip in normal mode, no extra Check or Retrieve step and no false success. Check Phases 30, 39–40 and 67.

## Phase 75 — Transfer Center

- Show active, paused, completed and failed views where supported. Group batches while keeping each filename, bytes, progress, speed, ETA, status and available pause/resume/retry/cancel actions distinct. Keep technical details expandable and appropriately restricted.
- Reuse real events and shared formatting. Animate only up to confirmed progress. Show indeterminate or stale status when needed. Avoid overlapping refreshes, outdated responses, duplicate listeners and progress resets during navigation.
- Preserve restart recovery, distinguish file totals from batch totals and destination counts, and give actionable failure messages. Keep the footer synchronized.

**Acceptance** — Follow three simultaneous files through partial failure, retry and restart. Confirm terminal states reflect service outcomes. Check Phases 31–32, 40, 49–50 and 68.

## Phase 76 — Motion and interaction system

Apply the shared motion rules to existing controls. Preserve immediate input handling, layout size and keyboard equivalents.

| Effect | Required behavior |
|---|---|
| Toggle squash | Slightly compress, glide and restore the knob in about 200 ms. Update the track and semantic state together. |
| Hold to confirm | For permanent deletion or similarly consequential actions, fill a ring over about one second. Cancel on early release, pointer cancellation, blur or Escape. Provide an explicit accessible confirmation dialog as an alternative. Execute only once. |
| Tap pill glide | Move the selection indicator to the active tab's measured width and position in 180–220 ms. Recalculate on resize and translation. |
| Skeleton handoff | Delay placeholders for quick loads. Match final dimensions and crossfade on completion. Replace with an error and retry on failure. |
| Button to progress | Keep action dimensions stable across pending, determinate, indeterminate, success and retry states. Use actual operation status. |
| Origin-aware menu | Expand from the trigger or pointer, flip or clamp at edges, support keyboard opening and return focus on dismissal. |
| Search expand | Expand into a centered panel with results, arrow navigation, Enter and Escape. Restore focus and ignore stale queries. |
| Liquid heart | Use a contained fill and ripple over 250–350 ms. Expose favorite state to assistive technology and revert on failed persistence. |

Add sidebar collapse, panel slides, optional thumbnail-to-details continuity, restrained card lift, smooth reordering and success feedback. Avoid repeated animation during refresh.

**Acceptance** — Demonstrate all eight interactions with pointer and keyboard where applicable, normal and reduced motion, rapid reversals, interrupted holds, slow responses and failures. Check Phases 37 and 57 plus focused new behavior tests.

## Phase 77 — Admin Studio and activity overview

- Give authenticated admins dedicated destinations for Overview, Providers, Network Visualizer, Scheduler Lab, Experiments, Availability, Diagnostics and Activity Summary. Preserve report exports and existing settings. Use a concise overview linking to details.
- Preserve login, logout, expiry and server enforcement. Clear protected UI and stop protected refreshes on logout or expiry. Keep Upload, Library and Activity usable by guests.
- Build Activity Summary only from existing aggregate counts, outcomes and timestamps. Label genuinely anonymous aggregates accordingly. Keep the existing restricted guest records separate from that summary. Never label identifiable rows anonymous. Do not add IP, device, location, fingerprint or other private telemetry, or copy guest records into exports.

**Acceptance** — Verify guest access, blocked protected requests, sign-in, navigation, expiration and logout. Confirm summary data excludes identifiers and no new tracking occurs. Check Phase 44, Phase 58 and `tests/test_admin_auth_guest_activity.py`.

## Phase 78 — Visual Chunk Map

- Reuse Phase 69 provider styles and recorded chunk data. Provide a compact distribution summary in guest file details and a detailed labeled grid for admins. Keep technical fields within existing permissions.
- Select a cell to inspect index, size, recorded destination and status. Distinguish uploaded, retrieved, verified, failed and unknown states with labels and symbols. Group large sets with counts and drill-down. Provide a keyboard-accessible table or equivalent.

**Acceptance** — Verify zero, one, many, missing and mixed-state chunks against records. Confirm grouping preserves totals and unknowns remain explicit. Check Phases 66 and 69.

## Phase 79 — Interactive Network Visualizer

- Refine the existing admin SVG topology using protected /api/visualizer/scenarios, /api/visualizer/trace and /api/visualizer/live responses. Show configured Discord, Telegram, R2 and SeaweedFS routes as applicable. Reuse Phase 63–65 experiment outputs and Phase 70 playback.
- Keep live, mock and simulated modes visibly distinct. Animate movement only from available events. Use static measurements for snapshot-only data. Label sampled traces and avoid implying literal network packet capture.
- Synchronize RR and TAMS comparisons on one timeline with play, pause, replay, seek and speed controls. Include measured throughput, latency, waiting, route changes and recovery markers where available. Use comparable chart scales and units.
- Supply a static table and event list, reduced-motion playback and clear empty, disconnected and incomplete-data states. Stop background animation and polling when leaving.

**Acceptance** — Compare a replay to its source trace, seek across a disruption, check recovery, verify live separation and missing metrics, and test large sampled workloads. Check Phases 63, 65, 69 and 70.

## Phase 80 — Accessibility and responsive refinement

Audit every view for semantic controls, labels, predictable tab order, visible focus, dialog focus containment and restoration, keyboard menus, readable contrast and non-color status cues. Announce meaningful progress and errors without flooding screen readers. Test reduced motion, narrow layouts, long translated labels and zoom. Keep actions reachable when panels stack.

**Acceptance** — Complete the guest transfer journey and admin navigation using only the keyboard. Review both themes at representative 1024×768, 1366×768 and 1920×1080 windows, 100%, 125% and 150% Windows scaling and 200% browser zoom. Record which were physical or emulated. Check Phase 57 and repeat affected interaction tests.

## Phase 81 — Desktop experience polish

Refine startup, loading, shutdown, title bar, remembered window bounds, notifications and opening folders only where the host supports them. Preserve launcher behavior, multi-file Explorer drop and browser fallbacks. Avoid imitation window controls or promises of native capabilities the host lacks.

| Suggested shortcut | Action |
|---|---|
| Ctrl+K | Global search |
| Ctrl+U | Upload |
| Ctrl+J | Transfers |
| Ctrl+, | Preferences |
| Ctrl+1 / Ctrl+2 | Library / Transfers |
| Escape | Close the topmost menu or dialog |
| Space | Preview a selected file when appropriate |

Check host conflicts before binding. Preserve editing, browser shortcuts and focused controls. Publish only working shortcuts and retain visible alternatives.

**Acceptance** — Check launcher startup, existing preferences, file drop, notifications denied, folder opening, keyboard conflicts and shutdown during a transfer. Record unsupported features. Check Phase 52, Phase 53 and `tests/test_desktop_packaging.py` without producing a release.

## Phase 82 — Visual testing and final review

Run the full regression suite and repeat the guest and admin journeys in both themes. Include first use, system theme changes, upload planning, three-file progress, interruption and recovery, library persistence, download integrity, search, favorites, empty and failed states, admin session transitions, maps and synchronized playback. Recheck motion, keyboard, zoom and scaling.

Capture sanitized representative screenshots of Library, upload, Transfer Center, Admin Overview, chunk map and visualizer. Record viewport, theme, mode and test data source. For issues document screen, steps, expected and actual behavior, severity and remaining work. Update README, roadmap, design documentation and handoff with evidence and limitations. Reconcile the old Calm Workspace guidance with approved Adaptive Studio decisions.

**Acceptance** — Provide a pass/fail/unrun matrix, links to review evidence, unresolved issues and a release-readiness recommendation. Stop for review. The unnumbered standalone release requires separate authorization.

## Verification instructions for implementation sessions

From the repository root in PowerShell, use the existing environment. Substitute the relevant test filename pattern for each focused run. These are future commands, not results.

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_phase35_visual_system.py" -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_admin_auth_guest_activity.py" -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

For manual review follow the README launch procedure with isolated local sample data and mocked providers. The service entry point is `.\.venv\Scripts\python.exe -m tams.ui_service`. Inspect the actual startup output for the local address. Avoid real uploads, real guest records and destructive operations on personal files. Verify interactions visually as well as through automated tests. Record any unavailable host checks as pending. No test, launch, implementation or release is part of writing this plan.
