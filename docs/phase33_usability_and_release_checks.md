# TAMS Phase 33 — Usability Review & Release Checks

**Date:** 2026-12-25  
**Scope:** Automated regression checks, secret hygiene audit, UI invariant audit, and manual demonstration checklist across Phases 0–32 (both findings fixed and re-verified).

## 1. Automated Check Results (Actual Output)

| Check | Command | Outcome |
| --- | --- | --- |
| Full unit test suite | `.\.venv\Scripts\python.exe -m unittest discover -s tests -q` | **72 / 72 PASSED** (`21.178 s`) |
| SSE first-event latency (Phase 31) | Included in suite above | **PASS — `23.9 ms`** (target `< 250 ms`), idle stream closed cleanly |
| Secret pattern scan | Python regex audit across `32` files (`README.md`, `config.example.json`, `docs/*.md`, `src/tams/*.py`, `*.js`, `*.html`, `*.json`) | **PASS — `0` hits** |
| UI structural invariants | Markup audit of `src/tams/ui_static.html` | **14 / 14 PASS** (empty states, `word-break`, `@media (max-width: 900px)`, `table-wrap`, `skip-link`, `:focus-visible`, ARIA live regions, indeterminate bar, `ui_shared.js`, `wsAdmin hidden`, access-control notice) |

## 2. Failures Found & Fixed

1. **`test_phase18_a11y_l10n.py::test_locales_endpoint_and_a11y_markup` (FIXED)** — updated assertion to verify `Intl.NumberFormat` / `Intl.DateTimeFormat` in `/ui_shared.js` (where Phase 32 extracted them).
2. **`test_phase29_batch_progress.py::test_three_file_mixed_size_batch_reconciles_totals` (FIXED)** — `_execute_batch_job()` in `src/tams/ui_service.py` now reads `completed_chunks`, `total_chunks`, and `per_destination_chunks` directly from `load_manifest(job.manifest_path)` instead of relying on cached `job.chunks_state`.

## 3. Local Demonstration Checklist (User & Admin Workspaces)

### Automated vs. Manual Status

- [x] **Secret hygiene:** `0` credential/URL patterns across 32 project files (`automated`).
- [x] **Empty states present:** `Queue empty`, `No activity yet`, `No chunks yet` (`automated`).
- [x] **Responsive CSS & long names:** `@media (max-width: 900px)`, `table-wrap`, `word-break` (`automated`).
- [x] **Workspace separation:** Experiment checkbox (`verifyRoundTrip`), dashboard, and storage cleanup live strictly in `#wsAdmin`, hidden by default (`automated`).
- [x] **Access-control honesty notice:** Explicitly states separate views do not provide account permissions (`automated`).
- [ ] **First-time user walkthrough (3 files → inspect results → locate 1 file → retrieve):** Select 3 files (Browse and drag-drop), verify 3 filename/size rows (no local paths), upload, inspect batch totals, switch to **Library**, click **Retrieve** on 1 row, verify SHA-256 success (`[MANUAL / UNRUN]`).
- [ ] **Keyboard-only walkthrough:** `Tab` → Skip link → Dropzone (`Enter`/`Space`) → tabs (`ArrowLeft`/`ArrowRight`/`Home`/`End`) → destinations (`Space`) → Upload → Library → Retrieve (`[MANUAL / UNRUN]`).
- [ ] **Narrow-screen visual check (`≤ 900px`):** Verify single-column stacking, readable Light/Dark themes, and no clipped long filenames (`[MANUAL / UNRUN]`).
- [ ] **Live disconnect/reconnect check:** Briefly stop/restart server during an upload to confirm SSE falls back cleanly without overlapping requests (`[MANUAL / UNRUN]`).
- [ ] **Live OS Reveal check:** Click **Reveal** on a verified file in Windows Explorer (`[MANUAL / UNRUN]`).
- [ ] **Live Telegram check:** Blocked from Pakistan (`api.telegram.org:443` unreachable); evaluated in mock mode only (`[BLOCKED]`).

## 4. Remaining Known Limitations

- Separate User/Admin views do **not** implement authentication or role-based access control (documented as a separate product decision).
- Discord and Telegram are chat platforms **not designed for storage** (no long-term retention or SLA guarantee).
- Real-time OS desktop notification popups and native file-picker cancellation depend on browser/OS permissions.
