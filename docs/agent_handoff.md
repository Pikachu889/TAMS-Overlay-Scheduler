# TAMS Agent Handoff

- **Android companion (`v1.2.0` v5):** `dist/tams-mobile-1.2.0-android-v5/TAMS-Mobile-1.2.0-v5.apk` (`8,783,218` B, SHA-256 `cf67ad6841d0a558535e5738a4bd42cabffbe3625f51e68f5a8b25efddff9787`, `io.tams.mobile`, `minSdk=26`, `targetSdk=36`, APK Signature Scheme v2, RSA-3072 PKCS12 cert SHA-256 `5f1d555cc5c558ccb00164781efd0491cffd891e5fff7fa15f0f38a54ad379b1`; local keystore `android/tams-release.keystore` & `android/keystore.properties` verified gitignored and excluded from `dist/`). Built & verified with `.\gradlew.bat testDebugUnitTest assembleRelease --no-daemon` (`BUILD SUCCESSFUL in 25s`) and `apksigner verify`.
- **Current status:** Released **`TAMS.exe` v5** (`16,907,720` B, SHA-256 `c8c42e6a3b9b48567b994bc7245783b1d4448a2b816cd2afe8be5a2b3df115d5`, Sectigo RFC 3161 timestamp, non-exportable cert thumbprint `BE49E1896210C569E7AFA11E6C8EF2D8E24D8B1B`) in **`dist/tams-desktop-1.2.0-windows-exe-v5/`** (mirrored to `dist/tams-desktop-1.2.0-windows-exe/`), with previous **v4** preserved intact in `dist/tams-desktop-1.2.0-windows-exe-v4/` (`16,895,264` B, SHA-256 `fbfae629fb152dfd3265fbff3f8200629020f8afe48367c8a34de15d1e00141c`). Live Cloudflare Worker `tams-relay` deployed at **`Version ID: cec132d9-89eb-4b49-a830-c38b00455a20`** (`https://tams-relay.tams-relay-app.workers.dev`).
- **Latest completed pass (v1.2.0 v5 — Shared Relay Guest Telemetry, Upload Metadata Log & ARM64/WebView2 Drag-and-Drop):**
  - **Shared relay guest sessions & read-only upload metadata log:** `relay/cloudflare-worker/src/worker.js` and `src/tams/relay_server.py` store coarse guest sessions (`_telemetry/sessions/<hash>.json`, lazy `execCtx.waitUntil`) and basename/extension/size-only upload metadata (`_telemetry/uploads/<rev_ts>_<tid>.json`), block reserved `_telemetry/` keys with `403` on chunk endpoints, and expose `POST /v1/admin/login` (PBKDF2-SHA256 `100,000` iter + HMAC-SHA256 Bearer token) + `GET /v1/admin/activity`. Cloudflare secrets `ADMIN_USERNAME`, `ADMIN_PASSWORD_HASH`, and `ADMIN_SIGNING_KEY` configured via stdin.
  - **Client reporting & Admin UI:** `src/tams/adapters/relay_adapter.py` sends pure-ASCII `X-TAMS-Client-Device` (e.g. `Windows 11 (ARM64) - TAMS Desktop`), adds `report_relay_upload_metadata`, `relay_admin_login`, and `fetch_relay_admin_activity`. `src/tams/admin_auth.py` adds separate `GuestUploadLogStore` (`guest_upload_logs`, bounded 200 rows; `GuestActivityStore` unchanged). `src/tams/ui_service.py` adds Admin-gated `GET /api/admin/guest_uploads`, exchanges/clears in-memory relay admin tokens on login/logout, and merges local + remote sessions/uploads (excluded from `/api/diagnostics` and exports). `src/tams/ui_static.html` adds read-only `#adminGuestUploadsCard` / `#adminGuestUploadsTable` (no view/preview/download/reveal buttons).
  - **ARM64/WebView2 drag-and-drop hardening:** `src/tams/desktop.py` adds `is_running_elevated()` (`running_elevated` capability); `src/tams/desktop_window.py` sets `ALLOW_DOWNLOADS=True` and registers a native `pywebview` DOM `drop` fallback using `pywebviewFullPath`; `src/tams/ui_theme.css` adds `.dropzone > * { pointer-events: none; }` and `body.is-file-dragging`; `src/tams/ui_static.html` replaces modal-only handlers with window-level `dragenter`/`dragover`/`drop` (`dropEffect='copy'`, `dataTransfer.items` fallback, `_tamsAcceptNativeDrop` 400 ms dedupe, `#uploadElevatedNote`). `Launch-TAMS.bat` notes not to run as Administrator.
  - **Verification:** `node --check relay/cloudflare-worker/src/worker.js` exit `0`; `tests.test_relay_telemetry_and_dnd` + `test_safe_upload_retries` + `test_relay_architecture` + `test_phase75_transfer_center` (`17/17 OK` in `9.129s`); earlier full suite `265` tests (`5 skipped`, 2 fixed/transient items verified green on rerun); live Worker `httpx` smoke test (`/v1/health 200`, `/v1/admin/activity 401`, bad login `401`, `_telemetry/` `403`, valid login `200`, authed `/v1/admin/activity 200`); `v5` `tests.test_windows_exe_packaging` (`5/5 OK` in `23.103s`); `v5` live-relay smoke check (`7` live destinations default-selected, `0` mock, `LOCAL_ADMIN_LOGIN 200`, `GUEST_ACTIVITY 200 relay_connected=True sessions=3`, `GUEST_UPLOADS 200 relay_connected=True`).
- **Prior pass (v1.2.0 v4 Bugfixes + Default Live Destinations):**
  - **Bug 1 (Reveal in Explorer):** `src/tams/ui_service.py` invokes `explorer.exe /select,"<normpath>"` as a raw string with `shell=False` (preventing `list2cmdline` from breaking `/select,` on paths with spaces) and adds `default_downloads_dir` to allowed reveal/preview roots.
  - **Bug 2 (Deleted verified file hides Download):** `get_library()` and `get_library_item()` now set `can_retrieve_remote=True` for `"verified"` transfers when `has_local_output` is `False` and the manifest exists; `_availability_summary()` returns `("ok", "Stored remotely")` when `availability_state == "unknown"` (`"Available remotely"` when `"available"`).
  - **Bug 3 (Default download directory):** `src/tams/desktop.py` adds `default_user_downloads_dir()` (`TAMS_DEFAULT_DOWNLOADS_DIR` override, Windows `SHGetKnownFolderPath(FOLDERID_Downloads)`, `Path.home() / "Downloads"` fallback), wired into `launcher.py`, `run_server()`, folder shortcuts, and `download_transfer()` (leaving `TransferService.__init__()` defaulting to `None` for test isolation). UI placeholder and toast updated in `ui_static.html`.
  - **Default destinations (7 live over mock):** `inspect_available_destinations()` marks configured non-mock destinations `default_selected=True` when any live destination is ready (falling back to `mock` when offline/unconfigured); `loadDestinations()` sorts live routes first and preserves manual toggles via `_userModifiedDests`.
  - **Relay `413` race fix:** `src/tams/relay_server.py` drains small oversized bodies (`<= 65536 B`) before closing with `413` to prevent Windows Winsock TCP RST (`WinError 10054`) during `httpx` tests.
  - **Verification:** `tests/test_v12_v4_bugfixes.py` (`4/4 OK`); `tests.test_relay_architecture` + `tests.test_v12_v4_bugfixes` (`10/10 OK`); full source suite (`Ran 261 tests`, `5 skipped`, 1 transient `WinError 32` cleanup race in `test_phase75_transfer_center` passed `3/3 OK` on rerun); rebuilt & re-signed `TAMS.exe` v4 `tests.test_windows_exe_packaging` (`5/5 OK` in `20.115s`); live-relay headless smoke check confirmed all 7 `discord`/`telegram`/`r2` routes default-selected (`[]` mock), blank `output_dir` download saved to `TAMS_DEFAULT_DOWNLOADS_DIR`, deleting it exposed `can_retrieve_remote=True`, and re-download matched SHA-256.
- **Latest completed pass (Networking Improvements 5, 7, 8 + Live WAN + `dist/`):**
  - **Item 7 (tracing & timing):** `src/tams/tracing.py` (`TraceStore` bounded ring buffer, monotonic durations, sanitization), `GET /api/admin/traces` (Admin-gated `401`), `trace_summary` in `diagnostics.py`.
  - **Item 5 (safe retries & lost-ack recovery):** `src/tams/idempotency.py` (`compute_upload_operation_id`, SQLite `RelayReceiptStore`), `manifest.py` (`uncertain_uploads`), `r2_s3_adapter.py` (`reconcile_upload`), `relay_adapter.py`, `relay_server.py`, `relay/cloudflare-worker/src/worker.js` (deployed live; R2 HEAD metadata survives isolate restarts; Discord/Telegram per-isolate only), `multipath_scheduler.py` (`_invoke_with_supported_kwargs` checks explicit params).
  - **Item 8 (fair concurrent scheduling):** `src/tams/fair_scheduler.py` (equal-weight byte-aware DRR), `src/tams/fairness_eval.py`, integrated into `TransferService._batch_worker_loop()` (`_run_fair_batch_wave`). Benchmark (`networking-eval-output/part5_fairness_benchmark.{json,csv}`): small-file first progress `−78.8%` (`small_behind_large`), `−85.1%` (`mixed_simultaneous`), `−57.9%` (`cooldown_isolation`).
  - **Live WAN verification (`networking-eval-output/live_wan_verification.json`):** `196,608 B` synthetic payload (`3 × 64 KiB`), Discord/Telegram/R2 all `200 OK` + SHA-256 verified + cleaned up (`200 OK`); R2 live replay `replayed=True`, `conflict_status=409`.
  - **Verification:** `node --check worker.js` exit `0`; focused tests `51/51` OK; full source suite `Ran 257 tests in 118.058s — OK (skipped=5)`; frozen `TAMS.exe` v4 `Ran 5 tests in 28.086s — OK`; promoted `dist/` `test_01` `0.296s — OK`.

- **Prior pass (Networking Improvements 1–4):**
  - **Part 1 (baseline, before Parts 3 & 4):** `src/tams/e2e_benchmark.py`, `spikes/run_networking_benchmarks.py` → `networking-eval-output/part1_baseline_{trials.csv,trials.json,summary.json}` (`seed=7100`, `240/240` verified, `0` failures; `r2:tams-r2-1` pre-selected single route). Direct upload gains vs RR: `+34.87%` (`medium_asymmetric`), `+45.79%` (`large_asymmetric`), `+47.52%` (`constrained_failing`), tie on `small_symmetric` (`+0.57%`). Relay gains vs RR: `+18.54%`, `+34.55%`, `+28.07%`, tie on `small_symmetric` (`-0.11%`).
  - **Part 2 (shared bottlenecks & relay failures):** `src/tams/network_sim.py`, `src/tams/shared_bottleneck_eval.py`, `tests/test_shared_bottlenecks.py`, `shared_relay_failure_domain` in `ui_service.py` → `networking-eval-output/part2_bottleneck_{trials,summary}.json` (`seed=7200`). `4.0 MB/s` shared cap compresses TAMS vs RR from `53.87 vs 43.62 Mbps` to `31.53 vs 30.54 Mbps`; `complete_relay_outage_all_relayed` sets `shared_failure_detected=True` (RR faster `3.084s` vs TAMS `3.878s`, TAMS fewer retries `11` vs `18`); direct fallback restores `22.94 Mbps` (local HTTP) / `35.32 Mbps` (sim).
  - **Part 3 (adaptive download scheduling):** `src/tams/completion_scheduler.py` (`include_routes`, `exclude_providers`, safe `supports_size()` for adapters lacking `.capabilities`), `src/tams/multipath_scheduler.py` (`selection_strategy="adaptive"|"reference_order"`), `tests/test_adaptive_download_scheduling.py` → `networking-eval-output/part3_download_comparison.{csv,json}` (`seed=7300`, `n=10`: `+64.42%` slow primary, `+54.85%` outage primary).
  - **Part 4 (failure-domain-aware replication):** `src/tams/replication.py`, `multipath_scheduler.py`, `transfer_planner.py`, `batch_queue.py` (`replication_policy` column migration + digest), `ui_service.py`, `ui_static.html` (`#replicationPolicy` wired to `/api/plan`, `/api/start`, `/api/batch/enqueue`, `/api/resume`), `tests/test_failure_domain_replication.py` → `networking-eval-output/part4_replication_cost.{csv,json}` (`seed=7400`, `n=10`: `2.0×` wire bytes/requests, `+114.07%` upload time, `10/10` survive any single provider outage).
  - **Verification:** Focused 8 modules `36 tests in 30.923s — OK`; full suite `247 tests in 110.359s — OK (skipped=5)`; secret/path hygiene scan `13` code + `9` output files `HYGIENE_OK`. Live WAN: `UNRUN / PENDING AUTHORIZATION`. `dist/`, `requirements-lock.txt`, and Git history untouched.

- **Prior phase:** Unnumbered standalone Windows x64 `TAMS.exe` `v1.2.0` release with **Backend Relay / Proxy architecture** (`Cloudflare Worker` + `Python Relay Server`) and **unified purple Adaptive Studio UI** (**Updated bundle staged at `dist/tams-desktop-1.2.0-windows-exe-v2/`** because the earlier `dist/tams-desktop-1.2.0-windows-exe/TAMS.exe` was running on the host).
- **Added in Backend Relay & UI Unification pass:**
  - `src/tams/adapters/relay_adapter.py`, `src/tams/relay_server.py`, `relay/cloudflare-worker/` (`wrangler.toml`, `src/worker.js`, `README.md`), `relay/python-server/` (`Dockerfile`, `README.md`), `docs/relay_deployment_guide.md`, `tests/test_relay_architecture.py`.
  - Updated `src/tams/adapters/__init__.py`, `src/tams/settings.py` (`relay_url`), `src/tams/ui_service.py` (`GET /api/relay/status`, relay fallback in `_build_routes()` and `_delete_remote_chunks_async()`, always-visible Discord/Telegram/R2 destinations), `src/tams/ui_static.html` (`<body data-design="adaptive">`, `#setRelayUrl` `type="text" inputmode="url"`, `Check Relay`), `tams.spec`, `scripts/build_windows_exe.py` (`--relay-url`).
  - **Live Cloudflare Worker deployed:** `https://tams-relay.tams-relay-app.workers.dev` (R2 bucket `tams` bound as `TAMS_BUCKET`; `/v1/health` verified `{"ok":true,"service":"tams-relay","protocol":"v1","auth_required":false}`). Discord & Telegram secrets must be uploaded locally via `npx -y wrangler login` + `scripts/deploy_cloudflare_relay.py --relay-url https://tams-relay.tams-relay-app.workers.dev` so secrets never enter chat/logs.
  - **Relay `ReadTimeout` & retry fix:** Increased `RelayProviderAdapter` read/write timeout from `60s` to `180s` (`connect=15s, pool=30s`) and added bounded transient download retries (`max_attempts_per_ref=3`) in `schedule_download_multipath()`. Verified via `test_relay_architecture` (`6 tests in 2.764s — OK`), `test_multipath_scheduler`, `test_r2_collision_fix`, and `test_phase25_retrieval_recovery`.
  - **Staged updated bundle:** `dist/tams-desktop-1.2.0-windows-exe-v3/` (`TAMS.exe` `16,808,557` B, SHA-256 `e3589ff117bf83352e87f4e6807ad55a2485c616514f5745f22c8195a5f5361f`, `76` TOC entries incl. `relay_config.json`, `0` forbidden hits; `test_01` `0.241s — OK`). `-v2` was running on the host and left untouched.
  - **Verified:** `node --check relay/cloudflare-worker/src/worker.js` exit `0`; full suite `232 tests in 89.140s — OK (skipped=5)`; relay + visual contrast rerun `8 tests in 3.229s — OK`; frozen `tests.test_windows_exe_packaging` `5 tests` passing; browser visual check confirmed purple unification, Backend Relay URL field, and visible Discord/Telegram/R2 entries (`0` console errors, `0` HTTP `>= 400`).
- **Track:** Phases **0–82**, Admin Auth, License/Disclaimer, Backend Relay Architecture, and Purple UI Unification are complete.
- **Zero secrets policy:** Never store tokens, webhook URLs, S3 keys, or raw file contents in this file.

## Completed in Standalone Windows Executable Release (`v1.2.0`)

- **License & disclaimer files:** Created root `LICENSE` (MIT), `THIRD_PARTY_LICENSES.md`, and `DISCLAIMER.md`; emphasized the `> [!WARNING]` disclaimer at the top of `README.md` and added a License & Third-Party Notices section.
- **Build & packaging files:** `requirements-build.txt` (`pyinstaller==6.22.3`, `pywebview==6.2.1`, `pythonnet==3.2.1`; `requirements-lock.txt` untouched), `tams.spec`, `scripts/build_windows_exe.py`, `src/tams/runtime_paths.py`, `src/tams/desktop_window.py`, `tests/test_windows_exe_packaging.py`.
- **Brand assets & version:** `src/tams/assets/tams.ico` (`47,568` B), `src/tams/assets/tams_logo.png` (`30,404` B), `src/tams/assets/startup_splash.mp4` (`1,384,663` B); bumped `src/tams/__init__.py` to `1.2.0` (`2026-12-27`).
- **Frozen runtime & UI wiring:** Updated `dashboard.py`, `network_visualizer.py`, `ui_service.py` (asset routes + MP4 `Range 206` + `demo-workspace` under `work_dir` + `instance_id`/`window_mode` in `/api/version`), `desktop.py`, `launcher.py` (rotating secret-redacted logs, exit `2`/`3`/`4`, verified single-instance markers, `--browser`/`--no-splash`/`--setup-admin`, built-in PBKDF2-SHA256 Admin hash retained with `--setup-admin` and `TAMS_ADMIN_USERNAME=` fail-closed overrides), `ui_static.html` (logo in `.brand-mark`, PNG `<link rel="icon">`, skippable `#startupSplashOverlay` with `sessionStorage` + `?no_splash=1` + reduced-motion bypass), and `ui_theme.css`.
- **Promoted release folder:** `dist/tams-desktop-1.2.0-windows-exe/` containing `TAMS.exe` (`16,786,236` B, SHA-256 `b556c82ca7c3129c370866fddda869d18053a4f389eb333f9b33abaafe6e627d`, unsigned, `75` TOC entries, `0` forbidden hits, `0` missing required), `BUILD_MANIFEST.json`, `DISCLAIMER.md`, `LICENSE`, `THIRD_PARTY_LICENSES.txt`, and `SHA256SUMS.txt`. Prior `dist/tams-desktop-1.0.0-windows*` and `dist/tams-desktop-1.1.0-windows*` preserved untouched.
- **Verification:**
  - Full source suite: `226 tests in 84.853s — OK (skipped=4 frozen tests)`.
  - Focused suites (`test_desktop_packaging`, `test_admin_auth_guest_activity`, Phases 39–40, 52–58, 66–70, 75–81): 23 modules, all `exit=0`.
  - Frozen `tests.test_windows_exe_packaging -v`: `Ran 5 tests in 20.951s — OK`; `test_01_manifest_checksums_and_bundle_exclusions` re-verified against promoted `dist/tams-desktop-1.2.0-windows-exe/TAMS.exe`.
  - Browser smoke check against `TAMS.exe --port 8803 --no-browser` (stopped cleanly): splash MP4 (`206`) + **Skip** dismissal + reload suppression + `?no_splash=1` bypass + sidebar logo (`200`) + `/assets/tams.ico` (`200`) + `/api/version` (`1.2.0`, `frozen: true`) + `0` console errors / `0` HTTP `>= 400`.
  - Host WebView2 Runtime: `detect_webview2_runtime()` → `available=True`, `version="159.0.4402.78"`.
- **Unrun / Blocked:** Bare clean offline Windows VM (no Python/WebView2), native WebView2 window chrome visual check, physical DPI/NVDA/Narrator pass, SmartScreen/code signing, and live Telegram (`api.telegram.org:443` unreachable).
- **Next action:** User commits repo (noting `dist/`, `.env`, `config.json`, `tams_settings.json`, `*.db`, `tams_ui_runs/` are gitignored) and uploads the contents of `dist/tams-desktop-1.2.0-windows-exe/` to the GitHub Releases tab.

## Completed in Phase 82

- Executed full regression suite: `222 tests in 84.552s — OK` (`test_desktop_packaging.py` ran cleanly inside a temp dir; repository `dist/` untouched).
- Completed isolated mock/simulated final review walkthrough (`http://127.0.0.1:8802/`, now stopped): verified Guest journey (theme cycling, Upload dialog live planner + upload-only completion, 3-file batch progress + failed `Next:` hint, `paused_report.bin` resume to `2/2`, Library reload persistence, favorite persistence, `Ctrl+K` search & no-matches, verified Download handoff), Admin journey (login gate, Overview + separate byte strip, Visual Chunk Map 6-state inspector + Table + 160-chunk buckets, Network Visualizer `temporary_outage` synchronized RR vs TAMS playback & snapshot-only `LOCAL MOCK ACTIVITY` badge with `0` `.viz-packet` dots, Activity Summary segregation, logout cleanup), and `Ctrl+,` / `reduced-motion` / emulated `683×384` (zero overflow). `0` console errors and `0` HTTP `>= 400` responses across 50 requests.
- Captured, copied, and visually inspected 6 sanitized screenshots (`1366×768`) in `docs/review_evidence/phase82/` (`01_library.png` through `06_network_visualizer.png`).
- Created `docs/phase82_visual_testing_and_final_review.md` with the complete pass/fail/unrun matrix, screenshot evidence table, minor observation log (OBS-01..05), and **Conditional Go** release-readiness recommendation.
- Reconciled `docs/tams_calm_workspace_design.md` with Adaptive Studio (Phases 71–82), and updated `README.md`, `docs/plan.md`, and `TAMS_CONTINUATION_ROADMAP.md`.

## Completed in Phase 81

- `src/tams/desktop.py` adds honest browser-host capability fields (`custom_title_bar=False`, `remembered_window_bounds=False`, `title_bar_note`, `window_bounds_note`) across `win32`, `darwin`, and `linux`, explicitly documenting no imitation window controls and host-browser-managed geometry.
- `src/tams/launcher.py` prints a concise, secret-free readiness line (`[TAMS] Ready at http://<host>:<port> (data: <dir>)`) while preserving all existing CLI flags, PID handling, `.env` loading, and `--tray` support.
- `src/tams/ui_service.py` adds `_shutting_down` guard in `_batch_worker_loop()` and `TransferService.prepare_shutdown()` (called from `run_server()` `finally:`), which stops the availability monitor, signals pause/cancel on active single-file and batch jobs, persists them cleanly as `paused` with a resumable activity note (never stuck `running`), and drains briefly before closing the socket.
- `src/tams/ui_static.html` adds dynamic browser title sync (`_syncDocumentTitle()`), gentle `beforeunload` warning strictly during browser-to-staging upload submission (`_uploadSubmitting`), conflict-safe shortcuts (`Ctrl+K`/`/`, `Ctrl+Shift+U`/`Alt+1`, `Ctrl+,`/`Alt+6`, `Space` previewing selected Library file when focus is outside interactive controls/inputs) while leaving browser-reserved keys (`Ctrl+1`/`Ctrl+2`, `Ctrl+U`, `Ctrl+J`) untouched, updates `_SHORTCUT_DEFS` and `#shortcutsModal` / `#settingsGroupShortcuts` notes, adds honest `Window frame / title bar` and `Remembered window bounds` capability rows, and improves denied/unsupported browser notification messaging.
- `tests/test_phase81_desktop_polish.py` covers honest host capabilities, `prepare_shutdown()` active & batch job pausing, launcher readiness + PID cleanup, shortcut conflict-safety markers, and `redact_secrets()` cleanliness.

### Verification

| Command | Observed result |
|---|---|
| Focused `unittest` (Phases 52, 53, 80, 81, `test_desktop_packaging`) | 15/17 passed initially (2 fixture kwarg mismatches in new test fixed immediately) |
| `unittest tests.test_phase81_desktop_polish -v` | 4 tests in 1.505s, OK |
| Full `unittest discover -s tests -q` | 222 tests in 84.816s, OK |

### Browser walkthrough

- In isolated mock-only Chrome (`http://127.0.0.1:8801`, 1 verified synthetic `.txt` file, now stopped):
  - Verified dynamic `document.title` (`Upload · TAMS`, `Library · TAMS`, `Transfers · TAMS`, `Preferences · TAMS`, `Admin · Sign in · TAMS`, `Admin · Overview · TAMS`).
  - Verified `Ctrl+K` (`#searchExpandDialog`), `Ctrl+Shift+U` (`#uploadDialog`), `Ctrl+,` (Preferences), `Alt+2` (Library), `Space` opening `#previewModal` on `desktop_notes.txt` when focused outside interactive controls, and `Space` NOT hijacking `#libSearch`.
  - Verified `?` (`#shortcutsModal`) lists only working shortcuts with the browser-reserved note.
  - Verified Preferences → Desktop Integration renders all 6 honest capability rows, 3 folder shortcut buttons (`Downloads Folder`, `Transfers Workspace`, `App Data Folder`), and clean browser alert status (`Browser alerts: granted`).
  - Zero console errors and zero HTTP `>= 400` responses across 50 tracked requests.
  - **Unsupported / pending host notes:** Custom OS title bar and remembered window bounds are explicitly unsupported in the browser-hosted desktop shell; physical Explorer drag-and-drop and OS-level notification denial dialog remain manual host checks.

## Completed in Phase 80

- `src/tams/ui_static.html` deduplicates and coalesces `announceSr(msg, opts = {})` (`_srLastMsg`, `_srLastAt`, `_srTimer`, 1500ms repeat suppression, 20ms burst coalescing), removes `aria-live="polite"` from high-frequency/whole-tree containers (`#vizEventsFeed`, `#sessionRecoveryList`, `.avail-stats-grid`), announces explicit Visualizer `Play`/`Pause` actions once via `announceSr()`, adds Tab focus containment + focus restoration on `#uploadDialog` (`_uploadDialogReturnFocus`), adds Tab focus containment on `#searchExpandDialog`, and guards `#tamsDialog` focus restoration (`prevFocus.isConnected && prevFocus.offsetParent !== null`) with `_mainContent` fallback while preserving Phase 37's `prevFocus.focus()` contract.
- `src/tams/ui_shared.js` adds non-color symbol cues (`<span class="badge-cue" aria-hidden="true">`: `✓`, `!`, `…`, `•`) alongside `.badge-dot` in `renderStatusBadge()`.
- `src/tams/ui_theme.css` styles `.badge-cue` plus distinct `.badge.warn` (dashed border) and `.badge.err` (1.5px border) differentiation, adds `:focus-visible` outlines for `.cmap-view-btn`, `.cmap-row-btn`, `.breadcrumb-link`, `.hold-confirm-btn`, and `.studio-toggle input:focus-visible + .studio-toggle-track`, adds `forced-colors: active` contrast for `.viz-mode-badge` and new interactive controls, stacks `.viz-split-grid` below `1120px`, adds `overflow-wrap: anywhere` / `min-width: 0` wrapping for long `ur-Latn` translations and filenames, wraps `#vizSavedBench` and toolbars below `900px`, and ensures horizontal table wrappers stay contained.
- `tests/test_phase80_accessibility_responsive.py` verifies live-region hygiene, `announceSr` coalescing, dialog focus containment/restoration, `badge-cue` non-color cues, focus rings, `@media (max-width: 1120px)`, `en`/`ur-Latn` locale key parity, and `redact_secrets()` cleanliness.

### Verification

| Command | Observed result |
|---|---|
| Focused `unittest` (Phases 18, 35, 57, 76, 78, 79, 80) | 21 tests in 4.533s, OK |
| Full `unittest discover -s tests -q` | 217/218 passed initially (1 Phase 37 literal check `'prevFocus.focus()'` fixed immediately) |
| Post-fix `unittest` (Phases 37, 80) | 5 tests in 0.693s, OK |

### Browser walkthrough (all viewports/DPI/zoom **emulated** in Chromium)

- Isolated mock-only Chrome (`http://127.0.0.1:8800`, 2 synthetic Library files including a 72-char filename, now stopped):
  - **Keyboard-only guest journey:** `#shellSearch` -> Tab trapped inside `#searchExpandDialog` -> `Escape` restored focus to `#shellSearch`; `Upload files` -> Tab trapped inside `#uploadDialog` (15 steps) -> `Escape` restored focus to `Upload files`; Library `.ctx-trigger` -> `ArrowDown`/`ArrowUp` -> `Escape` restored focus; long-filename `#libDetails` wrapped cleanly (`307.9×48px`) -> `Escape` restored focus; Preferences switched via keyboard to `ur-Latn` + `reduce` motion with zero overflow, then restored to `en` + `system`.
  - **Keyboard-only Admin journey:** Signed in via keyboard, traversed `#adminTabs` (`Home`/`ArrowDown`/`End`/`ArrowUp`/`Enter`) across `Overview`, `Providers`, `Network Visualizer`, and `Activity Summary`; verified `#vizEventsFeed` has no `aria-live`, `.badge-cue` glyphs present (`8` on Providers / `7` on Visualizer), and keyboard `Log Out` returned to `#adminLoginGate`.
  - **Emulated viewport, scaling & 200% zoom matrix (zero horizontal overflow across all 24 checks, both Dark & Light, both Guest Library & Admin Network Visualizer):**
    - `1024×768` (emulated 100%) — PASS (`.viz-split-grid` stacked to 1 column)
    - `1366×768` (emulated 100%) — PASS (2 columns)
    - `1920×1080` (emulated 100%) — PASS (2 columns)
    - `1093×614` (emulated 125% Windows scaling) — PASS (stacked)
    - `911×512` (emulated 150% Windows scaling) — PASS (stacked)
    - `683×384` (emulated 200% browser zoom) — PASS (stacked, `#vizSavedBench` wrapped, `Play`/`Replay`/`Download` reachable)
  - Zero console errors and zero HTTP `>= 400` responses across 50 tracked requests.
  - **Pending host checks (not run in sandbox):** Physical monitor `125%`/`150%` Windows OS DPI scaling, physical screen-reader pass (NVDA/Narrator), and physical `200%` browser zoom.

## Completed in Phase 79

- `src/tams/network_visualizer.py` enriches `_summarize_side()` with explicit `recovery` milestones (when a disrupted route succeeds again after a 429/timeout), downsampled cumulative-goodput `timeline` series (`timeline`, `timeline_total`, `timeline_sampled`), `avg_latency_ms`, `recovery_time_available`, and per-side `missing_metrics`. `build_simulated_comparison_trace()` adds `snapshot_only=False`, `is_packet_capture=False`, shared `chart_scales` (`time_max_s`, `goodput_max_mbps`, `bytes_max`, `units`), and top-level `missing_metrics`. `build_live_telemetry_snapshot()` adds distinct `mode_class` (`idle` / `mock` / `live`), `snapshot_only=True`, `is_packet_capture=False`, `has_configured_routes`, `configured_providers` (Discord, Telegram, R2, SeaweedFS, Local Simulator), and explicit `missing_metrics`.
- `src/tams/ui_static.html` and `src/tams/ui_theme.css` refine `#adminViewVisualizer` with `#vizErrorBanner` (Retry action), `#vizSampledBanner`, `#vizReducedNote`, shared-scale RR vs TAMS SVG chart (`#vizTimelineChart`) with disruption/recovery lines and synchronized playhead, semantic static comparison table (`#vizComparisonTable`) with comparable units and explicit `N/A (no disruption)` / `Unavailable` handling, filterable event list (`#vizEventScope`: All / Network faults / TAMS / Round-Robin + `Show full trace`), reduced-motion discrete 0.25s step playback (`_vizReducedTimer`), request sequence guards (`_vizTraceReqSeq`, `_vizLiveReqSeq`), `visibilitychange` stop, complete cleanup in `_clearProtectedAdminUi()`, distinct `.viz-mode-badge` styles (`is-sim`, `is-live`, `is-mock`, `is-idle`), and snapshot-only live provider pills with zero moving packets.
- `tests/test_phase79_network_visualizer.py` verifies exact replay-to-source determinism parity, shared chart scales & timeline boundaries, disruption/recovery markers, `equal_speeds` missing-metric honesty, `large_transfers` sampling preserving full totals (`64` chunks / `128 MiB`), `idle`/`mock`/`live` separation, `401` gating on `/api/visualizer/*`, UI/CSS markers, and `redact_secrets()` cleanliness.

### Verification

| Command | Observed result |
|---|---|
| `unittest` Phases 63, 65, 69, 70, 77, 79, Admin Auth | 39/40 passed initially (1 scenario-name typo in new test fixed: `balanced_routes` → `equal_speeds`) |
| `unittest tests.test_phase79_network_visualizer -v` | 5 tests in 0.787s, OK |
| Full `unittest discover -s tests -q` | 214 tests in 82.631s, OK |

### Browser walkthrough

- In isolated mock-only Chrome (`http://127.0.0.1:8799`, now stopped):
  - Verified `SIMULATED EXPERIMENT` mode controls, `#vizTimelineChart` shared-scale dashed RR / solid TAMS curves with disruption/recovery markers and axes, scrubber playhead & time updates on `temporary_outage`, Play/Pause/Replay, static `Show full trace` (23 events) and scope filtering (`Network faults` 2, `TAMS` 7, `Round-Robin` 14), and 9-row comparable-unit `#vizComparisonTable`.
  - Verified `equal_speeds` shows `N/A (no disruption)` and lists `recovery_time_seconds` in `#vizMissingMetricsNote`; `large_transfers` stayed under `max_events=240` cap so `#vizSampledBanner` remained hidden (sampled case covered in unit tests with `max_events=40`).
  - Verified `Live Telemetry` mode shows `IDLE (LIVE VIEW)`, configured provider pills (`Local Simulator: 3 ready`, external providers `not configured`), static SVG topology with `0` moving `.viz-packet` dots, separate Up/Down/Verified counters, and explicit snapshot-only unavailable-metrics notice.
  - Verified Dark and Light theme contrast, playback stopping cleanly when navigating to `Overview`, logout clearing `#vizTimelineChart`/`#vizPaneRR`/`#vizPaneTams`/`#vizLiveBody`/`#vizComparisonTableBody`, `0` console errors, and `0` HTTP `>= 400` responses across 50 tracked requests.

## Completed in Phase 78

- `src/tams/chunk_map.py` adds explicit `unknown` state (`STATE_LABELS["unknown"] = "Unknown"`) and `STATE_SYMBOLS` (`uploaded: ↑`, `retrieved: ↓`, `verified: ✓`, `failed: !`, `pending: …`, `unknown: ?`). `normalize_chunk_display_state()` maps empty, `None`, unrecognized raw states, and `UPLOADED` without `remote_refs` explicitly to `"unknown"`. `build_chunk_map(..., include_technical=True)` detects missing chunk index gaps across `0..expected_count-1` (`is_missing_record=True`, `size_known=False`, `state="unknown"`), preserves exact totals across grouped buckets (`has_unknown`, `dominant_short`), omits admin-only technical fields (`raw_state`, `attempts`, `sha256_prefix`, `updated_at`, `availability_message`) when `include_technical=False`, and pairs with `build_missing_manifest_chunk_map()` when manifests are missing or unreadable on disk.
- `src/tams/ui_service.py` passes `include_technical=False` on guest `get_library_item()` `chunk_map_preview`, returns `build_missing_manifest_chunk_map()` when manifests are absent or unreadable in `get_library_item()` and `get_chunk_map()`, enforces `_require_admin()` (`401` when unauthenticated) on `GET /api/library/chunk_map?scope=admin` while keeping unscoped requests Phase 69 compatible without admin technical fields, and defaults `limit` query param to `"0"` so grouped loads default to bucket size.
- `src/tams/ui_shared.js` exports `CHUNK_STATE_META` and `handleChunkMapKeydown()` (arrow/`Home`/`End` roving grid focus). Upgrades `renderChunkMap()` with `.cmap-dist-bar` stacked distribution bar, provider share percentages, all 6 state labels and symbols, `.cmap-missing-banner` alerts, grouped bucket navigation (`Viewing #first–#last (N ch)`, Prev/Next), Grid/Table mode toggle, semantic keyboard-accessible `<table>`, and scoped inspector (admin technical fields only when `mode === 'detailed' && include_technical !== false`).
- `src/tams/ui_static.html` and `src/tams/ui_theme.css` add `Unassigned` and `Unknown` filters, Grid/Table toggles for guest File Details and Admin inspector, guest bucket drill-down (`selectDetailsChunkGroup`), `_adminFetch()` + `scope: 'admin'` gating, logout cleanup in `_clearProtectedAdminUi()`, and Adaptive Studio `.cmap-*` styles including Light/Dark contrast and hover guards.
- `tests/test_phase78_visual_chunk_map.py` verifies `0`/`1`/`160`-chunk totals, mixed states and symbols, missing chunk record gaps (`chunk_count > len(chunks)`), missing manifest on disk, guest vs admin field boundaries (`401` on unauthenticated `scope=admin`), UI markers, and `redact_secrets()` cleanliness.

### Verification

| Command | Observed result |
|---|---|
| `unittest` Phase 78 (`test_phase78_visual_chunk_map -v`) | 4 tests in 0.718s, OK |
| Full `unittest discover -s tests -q` | 209 tests in 82.893s, OK *(prior to the 3 small walkthrough polish edits below)* |
| Post-fix `unittest` (Phases 69, 77, 78) | 9 tests in 2.630s, OK |

### Browser walkthrough

- In isolated mock-only Chrome (`http://127.0.0.1:8798`, synthetic 0-ch, 1-ch, mixed all-6-states 6-ch, missing-manifest 4-ch, and grouped 160-ch fixtures, now stopped):
  - Verified guest File Details compact distribution bar, all 6 state labels/symbols, guest inspector omitting admin technical fields, Grid/Table toggle, and explicit `Manifest unavailable` alert.
  - Verified Admin Studio (`Providers` -> `#adminChunkMapCard`) across all 5 files, admin technical fields (`Byte range`, `Replicas`, `Raw state / Attempts`, `SHA-256 prefix`), Table view row inspection, `Unknown` filter narrowing to chunk `#2`, `grouped_160_chunks.iso` bucket markers (`!` and `?`) and drill-down, logout clearing `#adminChunkMapBody`, and zero console/network errors.
  - Follow-up fixes applied after initial walkthrough and re-verified cleanly in both Dark and Light themes: (a) `.cmap-state-chip.is-uploaded` switched from `--accent-ink` to `--accent` for crisp contrast in both themes, (b) `loadAdminChunkMap()` sends `limit=0` (`ui_service.py` defaults `limit` to `"0"`) and `ui_shared.js` displays the actual visible range so initial 160-chunk load renders 8 tiles matching `Viewing #0–7 (8 ch)`, and (c) explicit `:hover`/`:focus-visible` rules on `.cmap-group-tile`, `.cmap-view-btn`, and `.cmap-tile` prevent global `button:hover` wash.

## Completed in Phase 77

- `src/tams/ui_service.py` adds protected `GET /api/admin/activity_summary` (`TransferService.get_admin_activity_summary()`) returning strictly anonymous aggregate counts, outcomes, separate byte totals, and up to 14 UTC daily buckets (never querying `guest_sessions` or returning filenames, transfer IDs, error text, IPs, devices, or locations). Updated `/api/admin/guest_activity` privacy note to state explicitly that guest records are restricted, identifiable, not anonymous, and excluded from exports.
- `src/tams/ui_shared.js` adds `visualizer`, `scheduler`, `availability`, and `diagnostics` outline icons.
- `src/tams/ui_static.html` and `src/tams/ui_theme.css` expand Admin Studio (`#wsAdmin hidden data-design="adaptive"`) into 9 dedicated destinations: `Overview` (8 concise summary cards + byte strip), `Providers` (availability table, expandable chunk telemetry, `#adminChunkMapCard`, Local Storage & Cache), `Network Visualizer`, `Scheduler Lab` (`#verifyRoundTrip` `.studio-toggle` switch), `Experiments`, `Availability`, `Diagnostics` (`#adminDiagnosticsCard`), `Activity Summary` (separate **Anonymous Aggregate** `#adminActivitySummaryCard` vs **Restricted · Identifiable · Not Anonymous** `#adminGuestActivityCard`), and `Reports`.
- Added `_adminAbortCtrl`, `_clearProtectedAdminUi()`, `_handleAdminUnauthorized()`, and `_adminFetch()` so 401 session expiry, logout, and switching back to User Workspace abort in-flight protected requests, clear protected DOM content, stop visualizer playback, and return to `#adminLoginGate`.
- `tests/test_phase77_admin_studio.py` verifies `401` gating, anonymous aggregate privacy, export isolation across `/api/diagnostics`, `/api/dashboard/export`, and `/api/demo/report`, session expiry with Guest workspace staying open, all 9 view tabs/panels, and `redact_secrets()` cleanliness.

### Verification

| Command | Observed result |
|---|---|
| `unittest` Phases 24, 44, 69, 77 (after `#adminViewProviders` restore) | 8 tests in 3.601s, OK |
| `unittest` Phases 27, 77 | 3 tests in 1.620s, OK |
| Full `unittest discover -s tests -q` (final) | 205 tests in 78.736s, OK |

### Browser walkthrough

- In isolated mock-only Chrome (`http://127.0.0.1:8797`, test-only `demo-admin` fixture, now stopped):
  - Initial run caught missing `</section>` + dropped `#adminChunkMapCard` / Local Storage & Cache cards inside `#adminViewProviders` (matching the first full suite's `adminChunkMapCard` failure). Restored both cards and closing `</section>`.
  - Re-verification pass confirmed **all 9 destinations visible and functional**: Guest Library open without login; `#adminLoginGate` hides all protected data pre-auth; `Overview` has all 8 links + byte strip (no guest table); `Providers` shows table + `#adminChunkMapCard` + Local Storage & Cache; `Network Visualizer`, `Scheduler Lab`, `Experiments`, `Availability`, `Diagnostics` (preview verified zero `198.51.100.42`), `Activity Summary` (`Anonymous Aggregate` without filenames/IP vs `Restricted · Identifiable · Not Anonymous` showing `198.51.100.42`), and `Reports` all rendered cleanly in both Dark and Light themes; `Log Out` returned to `#adminLoginGate` and hid protected content/tabs; zero console/page errors.

## Completed in Phase 76

- `src/tams/ui_shared.js` adds `prefersReducedMotion()`, `bindToggleSquash()`, `bindHoldToConfirm()` (SVG ring over 1 s, cancel on early release/leave/cancel/blur/Escape with abort-click suppression when held >= 180 ms, accessible confirmation-dialog fallback on short click/Enter), `syncPillGlide()` / `bindPillGlide()` (hooked into `bindSegmentedTabs`), `setButtonProgressState()` (locked width across `indeterminate`/`determinate`/`success`/`retry`), `animateFlipReorder()`, and `renderHeartIcon()`.
- `src/tams/ui_theme.css` adds keyframes and reduced-motion overrides for all 8 interactions (`tamsToggleSquashOn`/`Off`, `.hold-confirm-btn`, `.pill-glide-indicator` with `--selected-ink` active text contrast, `tamsHandoffFade`, `button[data-btn-state]`, `tamsMenuPop`, `tamsSearchExpand`, `tamsHeartFill`/`tamsHeartRipple`, `tamsPanelSlideIn`, `tamsSuccessPulse`, and restrained `.lib-card`/`.overview-card` hover lift).
- `src/tams/ui_static.html` wraps `#setKeyboardShortcuts` and `#setDesktopNotif` in `.studio-toggle` switches, binds hold-to-confirm on `#btnEmptyTrash` and Recycle Bin delete buttons (sharing `_executePermanentDelete`/`_executeEmptyTrash`), adds pill glide to `#tcFilterPills` and Library pills/view toggle, delays skeleton handoff in `loadLibrary`/`loadTransferCenter`, upgrades `setButtonLoading`/`downloadItem` to width-locked progress states, computes pointer/keyboard `--menu-origin-x`/`--menu-origin-y` in `_positionCtxPopover`, adds centered `#searchExpandDialog` (`#shellSearch`, stale-query `AbortController` + `_searchExpandSeq`, keyboard nav, focus restore), upgrades `toggleFavorite` to optimistic SVG heart + ripple with revert on error, and runs FLIP reordering in `reconcileLibraryEntries`.
- `tests/test_phase76_motion_interactions.py` checks all shared JS exports, CSS keyframes/reduced-motion rules, HTML wiring markers, zero `source_path` leakage, zero native `prompt(`/`confirm(`, and `redact_secrets()` cleanliness.

### Verification

| Command | Observed result |
|---|---|
| Focused `unittest` (Phases 35, 37, 41, 49, 53, 55, 57, 75, 76) | 22 tests in 10.011s, OK |
| Full `unittest discover -s tests -q` | 203 tests in 83.004s, OK *(prior to two walkthrough-driven fixes below)* |
| Post-fix `unittest` (Phases 35, 37, 57, 76) | 7 tests in 2.964s, OK |

### Browser walkthrough

- In isolated mock-only Chrome (`http://127.0.0.1:8796`, 3 Library files + 1 Recycle Bin file, now stopped):
  - Verified Light/Dark/System theme cycling, SVG heart + `.fav-ripple` favorite toggle persistence, `.pill-glide-indicator` sliding cleanly on `lib-pills`, `view-toggle`, and `#tcFilterPills`, origin-aware `.ctx-popover` (`--menu-origin-x`/`--menu-origin-y`, clamped, `Escape` focus restore, `ArrowDown` open), `#searchExpandDialog` filtering/Escape focus restore/Enter selection, Download handoff + layout stability (`gamma_notes.md`, verified SHA-256), `.studio-toggle` squash (`data-toggle-motion="on"`/`"off"`), Hold-to-confirm ring progress (`0.258` -> reset `0` on early release; short click opened `#tamsDialogBackdrop`; 1.15 s hold deleted `old_temp_trash.bin` once with 2/2 remote mock chunks deleted), and `data-reduced-motion="reduce"` hiding `.fav-ripple` cleanly. Zero uncaught page or console errors.
  - Follow-up fixes applied after walkthrough/screenshot review: suppressed trailing synthetic `click` on aborted holds >= 180 ms in `bindHoldToConfirm()`, and fixed light-mode active text contrast (`color: var(--selected-ink); border-color: transparent;`) on `.has-pill-glide` active pills and `.col-nav-btn[aria-current="true"]` hover state.
  - Sandbox note: `page.route()` HTTP 500 interception (for live favorite-revert simulation) and direct `page.evaluate()` were unavailable in the browser sandbox; failed-persistence revert is implemented and covered by code/contract checks.

## Completed in Phase 75

- `src/tams/batch_queue.py` adds non-destructive `batch_id` migration, persists `batch_id` per submission in `enqueue_many()`, supports `size_bytes` updates on `update_job()`, and adds `group_batches()` returning per-batch counts, bytes, chunks, speed/ETA, and per-destination breakdowns separate from per-file and queue totals.
- `src/tams/ui_service.py` adds `_extract_job_chunk_snapshot()` returning confirmed chunks, `chunk_count`, destination counts, and confirmed bytes across completion/pause/cancel/failure (fixing resumed `bytes_uploaded` totals when confirmed chunks are skipped). `get_batch_status()` overlays live confirmed chunk/destination counts, returns `batches` and `updated_at`, and omits `source_path` from public `jobs` responses. `resume_batch_job()` and `retry_batch_job()` refresh `size_bytes` and `total_chunks` for restored files.
- `src/tams/ui_shared.js` upgrades `renderTransferCard()` with distinct `File:` bytes and chunk metrics, indeterminate progress when active with unknown size, `formatActionableError()` failure boxes with `Next:` hints, `tcJobAction()` buttons carrying `data-tc-focus-key`, and `<details data-tc-details-key>` persisting open state without ever exposing `source_path`.
- `src/tams/ui_static.html` and `src/tams/ui_theme.css` apply Adaptive Studio styling (`data-design="adaptive"`) to `#viewTransfers`, group multi-file batches inside `.tc-batch-group` with expandable batch-scoped destination counts, add `#tcStatusNotice` for stale/disconnected snapshots, coalesce refreshes via `_tcReqSeq`/`_tcInFlight`/`_tcPendingReload`/`_tcStale` and `_recReqSeq`/`_recInFlight`, skip DOM replacement when rendered HTML is unchanged (`_tcLastRenderHtml`), refresh the Session Recovery banner after queue/job actions, keep 250ms polling active while queued/running batch jobs remain, and synchronize `#transferFooter` across active uploads, downloads, paused, failed, and stale states.
- `tests/test_phase75_transfer_center.py` covers 3-file batch grouping with partial failure + restore/retry + zero `source_path` leakage, mid-transfer pause/restart recovery preserving `batch_id`, confirmed chunks, and resumed total `bytes_uploaded`, and UI/secret contracts.

### Verification

| Command | Observed result |
|---|---|
| `unittest tests.test_phase75_transfer_center -v` | 3 tests in 1.671s, OK |
| Full `unittest discover -s tests -q` | 202 tests in 79.362s, OK *(prior to the 2 post-walkthrough UI polish lines)* |
| Post-walkthrough `unittest` (Phases 31, 32, 40, 49, 75) | 9 tests in 6.046s, OK |

### Browser walkthrough

- In isolated mock-only Chrome (`http://127.0.0.1:8795`) with a 3-file batch (2 uploaded multi-chunk files + 1 missing failed file) and 1 paused job (1/2 confirmed chunks):
  - Verified `data-design="adaptive"`, KPI strip (`0/1/1/2`), filter pill counts (`All (4)`, `Active (0)`, `Paused (1)`, `Failed (1)`, `Completed (2)`), distinct `.tc-batch-group` batch totals vs per-file `File:` rows, actionable `Next:` error text, zero local paths in cards, and footer sync (`Library` <-> `Transfers`).
  - Verified both `Batch destination counts` and per-file `Destination & chunk details` `<details>` stayed open across 3s polling, status filters worked cleanly, `Resume` transitioned `paused_notes_draft.txt` to `uploaded` (`8,192 B / 8,192 B`, `2/2 chunks`), both Dark and Light palettes were readable, and `390×844` stacked cleanly with zero horizontal overflow. Zero console/page errors.
  - Follow-up fixes applied after walkthrough observations: added `_tcLastRenderHtml` guard so unchanged poll snapshots never swallow button clicks, and triggered `loadRecoverySessions()` after `tcJobAction()` and bulk queue actions so the Session Recovery banner clears promptly.

## Completed in Phase 74

- `src/tams/ui_static.html` and `src/tams/ui_theme.css` add the focused Upload dialog, shared Browse and drop selection, removable filenames and sizes, total size, and planner estimates. Browser files stay in the draft until submission. Selected destinations are filtered using the reviewed plan. Upload options, local paths, and scheduling details are collapsed initially.
- Ordinary uploads, including single files, use the persistent queue. The dialog follows each job's server state and uploaded bytes, reports one completion summary per submission, and exposes retry for failed files. Closing the dialog leaves work in progress and the Transfer Center keeps the per-file records. The separate Admin single-file experiment can explicitly request immediate round-trip verification.
- `src/tams/batch_queue.py` and `src/tams/ui_service.py` commit a submission and its receipt together. Replaying the same submission returns the same jobs, and a different selection using that ID is rejected. Browser staging preserves the filename in a unique directory, allowing duplicate names without collisions. Partial staging is rejected.
- Download and Save to folder use the same verified endpoint and in-flight guard. Messages distinguish verified browser handoff from a confirmed save to a selected folder. Cancelling folder selection or declining overwrite leaves the existing file intact. Cached output must have an integrity check, and a copy to another folder is checked before replacing a destination.
- `tests/test_phase28_selection.py` checks staged names, replayed job IDs, mismatched submission rejection, and upload-only completion. `tests/test_phase39_simplified_download.py` checks that a failed copy verification preserves an existing destination.

### Verification

Set `$env:PYTHONPATH = (Resolve-Path .\src).Path` from the repository root. Run focused tests with `.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_phase<N>_*.py" -v`.

| Phase | Observed result |
|---|---|
| 10 · Browser staging | 2 tests, OK |
| 27 · Workspaces | 1 test, OK |
| 28 · File selection | 1 test, OK |
| 30 · Direct retrieval | 1 test, OK |
| 39 · Simplified download | 2 tests, OK |
| 40 · Transfer experience | 1 test, OK |
| 43 · Onboarding and settings | 2 tests, OK |
| 57 · Accessibility | 2 tests, OK |
| 67 · Transfer planning | 5 tests, OK |
| 68 · Session recovery | 5 tests, OK |
| Full `-m unittest discover -s tests -v` | 199 tests in 76.119s, OK |

### Browser walkthrough

- In isolated mock-only Chrome, enter Upload from Library. Choose three files via the Browse input, then repeat with drop. Remove a file from each selection and confirm the planner falls from three chunks to two, totals recalculate, and removed files are never queued. Dark and Light desktop and the 390 px narrow layout were reviewed. In Light, the empty-draft Upload action stayed disabled until the plan was ready.
- Inject a staging error and retry. The already staged file is reused. Lose the queue response after it reaches the server and retry the submission. The receipt returns the same two jobs. Close the dialog during progress and confirm the queue and Transfer Center retain the files. Ordinary jobs finish with zero downloaded and verified bytes.
- Reload and use Library Download. Compare the browser file byte-for-byte with the source. Inject an unsuccessful verification result to confirm the browser receives no handoff. Cancel the folder picker, then decline overwrite for a file that already exists. Confirm the existing bytes remain. Accept overwrite on a fresh attempt, confirm disk bytes, and check the local reuse message. No extra Check or Retrieve action was needed. No uncaught page exceptions were observed.
- The uploader tracks the current submission in the open tab. The persistent per-file records remain available in Transfer Center after reload. Once a browser handoff occurs, save completion or cancellation belongs to the browser.

## Completed in Phase 73

- `src/tams/ui_static.html` opens Library after onboarding and keeps the original Upload view reachable from the Library heading. It preserves existing search, sort, filters, collections, Recycle Bin, previews and eligible Download actions.
- File entries and multi-selection use transfer IDs. List and grid reuse stable nodes for unchanged entries, distinguish displayed duplicates, and keep selections across sorting, filtering and collection moves. The selection bar counts hidden selections. Batch move and recycle call the existing per-file endpoints. Partial success leaves only failed files selected for retry.
- Library reads cancel superseded requests. Slow fetches show a delayed loading message. Refresh failures keep the last results for the same query, and a failed new query or collection read offers its own retry. Menu placement flips or clamps to the viewport, and details and preview restore focus to the initiating file control where possible.
- `src/tams/ui_theme.css` applies Adaptive Studio styling to the Library and details using the Phase 71 tokens. Grid image thumbnails fall back to a format icon. `src/tams/locales.json` uses the concise File Library heading. The direct retrieval and usability checks follow the escaped row IDs and the Reveal action in the per-file menu.

### Focused verification

Run with `.\.venv\Scripts\python.exe` and `$env:PYTHONPATH = (Resolve-Path .\src).Path` from the repository root. The pattern in each run was `-m unittest discover -s tests -p "test_phase<N>_*.py" -v`.

| Phase | Observed result |
|---|---|
| 30 · Direct retrieval | 1 test, OK |
| 38 · Usability review | 1 test, OK |
| 39 · Simplified download | 2 tests, OK |
| 41 · Refined Library | 2 tests, OK |
| 42 · Navigation polish | 1 test, OK |
| 43 · Onboarding and settings | 2 tests, OK |
| 46 · Previews | 5 tests, OK |
| 47 · Collections | 3 tests, OK |
| 48 · Search and filters | 3 tests, OK |
| 54 · File Details | 2 tests, OK |
| 55 · Recycle Bin | 4 tests, OK |
| 57 · Accessibility | 2 tests, OK |
| 66 · Availability monitor | 5 tests, OK |

The full `-m unittest discover -s tests -v` run completed on the final files with `Ran 199 tests in 76.409s` and `OK`. The initial full run identified markup checks for escaped IDs and the relocated Reveal control, and caught the missing delayed skeleton. After migrating the assertions and restoring the skeletons, the focused reruns and full suite passed.

### Browser walkthrough

- Use a mock-only instance with six synthetic file entries. Confirm first-run Upload onboarding and returning-guest Library. In Library, test the Upload button, duplicate filenames, a long filename, real and invalid image thumbnails, recent and favorite controls, and the grid/list preference. Chrome verified independent preview and favorite controls and favorite persistence after reload.
- Select duplicate names by their separate controls. Sort, filter to no results, switch layouts, and clear the search. Confirm stable IDs, selection counts and node reuse. Move the files to a collection with one injected failure, retry the retained selection, move both to the Recycle Bin and restore one. The restored file retained its ID, and a subsequent browser download matched the original fixture bytes.
- Open File Details to check metadata and verification independently. A real mock availability check updated the last-check timestamp and left the uploaded file unverified. At 390 px, open the file action menu by keyboard, check bounds and Escape focus, and verify dismissal of the details overlay. Desktop List and Grid and the narrow menu were captured at 1440×900 and 390×844, with both palettes exercised.
- Inject a delayed read followed by a newer query, a successful empty catalog response, a failed same-query refresh, a failed new query and a failed collection read. Chrome verified the delayed skeleton, empty, loading, no-match, partial and retry states, including rejection of a superseded response. The narrow menu stayed visible and interactive after scrolling settled. No page exceptions were observed.

## Completed in Phase 72

- `src/tams/ui_static.html` adds workspace context and Library search in the top bar, collapsible desktop navigation, a modal drawer on narrow windows, per-view scroll restoration, and a bottom transfer indicator driven by the existing batch and active-file feed. Upload remains the default entry. Preferences includes the existing backup and restore controls. Library retains collections and the Recycle Bin.
- The existing Admin Studio session check now runs before guest-side links and the top bar can open Admin views. Returning to the User Workspace restores the previous guest view. A pending session response cannot pull a user back into Admin Studio.
- `src/tams/ui_theme.css` applies Adaptive Studio styling to the shell and docks the existing File Details panel at 1320 px and above. Narrow windows use a dismissible modal overlay. Navigation switches to the drawer at 900 px and below. The desktop sidebar setting is stored per browser. Toasts clear the transfer footer.
- `src/tams/ui_shared.js` adds the menu and search icons. `src/tams/locales.json` updates the Preferences heading. `tests/test_phase54_file_details.py` and `tests/test_phase57_accessibility.py` follow the updated details and accessible workspace controls.

### Verification

Run these arguments with `.\.venv\Scripts\python.exe` and `$env:PYTHONPATH = (Resolve-Path .\src).Path` from the repository root.

| Command arguments | Observed result |
|---|---|
| `-m unittest discover -s tests -p "test_phase35_visual_system.py" -v` | 3 tests in 0.684s, OK |
| `-m unittest discover -s tests -p "test_phase36_navigation_layout.py" -v` | 1 test in 0.671s, OK |
| `-m unittest discover -s tests -p "test_phase42_navigation_polish.py" -v` | 1 test in 0.644s, OK |
| `-m unittest discover -s tests -p "test_phase43_onboarding_settings.py" -v` | 2 tests in 1.199s, OK |
| `-m unittest discover -s tests -p "test_phase44_admin_workspace.py" -v` | 1 test in 1.089s, OK |
| `-m unittest discover -s tests -p "test_phase54_*.py" -v` | 2 tests in 1.064s, OK |
| `-m unittest discover -s tests -p "test_phase57_*.py" -v` | 2 tests in 1.237s, OK |
| `-m unittest discover -s tests -p "test_admin_auth_guest_activity.py" -v` | 17 tests in 3.448s, OK |
| `-m unittest discover -s tests -v` | 199 tests in 77.191s, OK |

### Browser walkthrough

- In an isolated mock-only Chrome session at 1440×900, collapse Navigation, reload and reopen it. Use Arrow Down and Home to visit the guest tabs. Scroll Upload, open Activity, and return to verify its scroll position. Preferences backup controls and the first-run Upload card remain reachable.
- Select three synthetic files in Upload, leave and return to verify selection, then start the queue. Follow the active footer into Transfers and Activity. Search for the results with the top bar and download one file. The saved browser download matched all 196,608 original bytes. The footer mirrors the existing batch queue totals, including completed queue entries, and notifications stay above it.
- Open a Library preview and choose Details. Resize from 1440 px to 390 px to switch from docked details to the overlay. Escape closes the overlay and restores focus. At 390 px, open the navigation drawer, move between tabs by arrow key, and use Escape or select a destination. Widen the window to restore the desktop sidebar preference. Both palettes rendered in Chrome.
- Enter Admin Studio from guest Storage cleanup and from the top bar. Chrome recorded zero protected requests before sign-in. Return to the User Workspace during a delayed session check and confirm the response leaves the guest screen active. Sign in with a test fixture, navigate Overview, Providers, Experiments and Reports, return and re-enter, then log out. Protected content is hidden on logout. No page exceptions were observed.

An earlier multi-chunk fixture run encountered intermittent Windows access-denied errors while replacing transfer manifests. The walkthrough subsequently completed with three single-chunk files. Physical display scaling and native desktop checks remain for later phases.

## Completed in Phase 71

- `src/tams/ui_theme.css` adds the opt-in Adaptive Studio palette, compatibility aliases, typography and timing tokens, and reusable component styles. Existing screens retain their current styling pending their migration phases.
- `src/tams/ui_shared.js` adds shared theme resolution and segmented-tab keyboard behavior. `src/tams/ui_static.html`, `src/tams/locales.json` and `src/tams/settings.py` add System, Light and Dark controls, pre-render cache handling and persistence through the existing Settings routes. The default remains Dark. The sidebar and Alt+T cycle Dark → Light → System.
- [Development preview](phase71_component_preview.html) exercises components and a synthetic Library. [Design foundations](phase71_adaptive_studio.md) documents the tokens, component patterns and review steps. `docs/plan.md` and `TAMS_CONTINUATION_ROADMAP.md` record the phase boundary.
- `tests/test_phase35_visual_system.py` checks Adaptive Studio contrast. `tests/test_phase53_preferences.py` checks System persistence, rejection of invalid values and preservation of unrelated preferences.

### Verification

Set `$env:PYTHONPATH = (Resolve-Path .\src).Path` from the repository root. Commands ran with `.\.venv\Scripts\python.exe`.

| Command arguments | Observed result |
|---|---|
| `-m unittest discover -s tests -p "test_phase35_visual_system.py" -v` | 3 tests in 0.610s, OK |
| `-m unittest discover -s tests -p "test_phase37_interaction_feedback.py" -v` | 1 test in 0.645s, OK |
| `-m unittest discover -s tests -p "test_phase53_preferences.py" -v` | 3 tests in 0.793s, OK |
| `-m unittest discover -s tests -p "test_admin_auth_guest_activity.py" -v` | 17 tests in 3.530s, OK |
| `-m unittest discover -s tests -v` | 199 tests in 77.046s, OK |

The focused Preferences run and full suite printed a Python `ResourceWarning` from a test HTTP 400 response. The first contrast run found a 2.99:1 light control border against the raised surface. The corrected token passed the focused and full reruns.

Chrome with an isolated profile verified both palettes and captured 1160×790 synthetic screenshots. The browser walkthrough also verified visible keyboard focus, tablist arrow/Home navigation, Escape and modal focus restoration, menu selection, Empty/Loading/Partial/Failed/Recovered Library states, the compact switch, emulated reduced motion, and no overflow at a 390 px viewport. The mock-only app used an isolated settings file and database. Saving System in Settings, emulating an OS theme change, reloading and reading back the API all passed. Explicit themes ignored OS theme changes. No page exceptions were observed.

The browser review emulated OS media preferences. Physical Windows scaling, assistive technology and native desktop verification remain for their later phases.

## Completed in Admin Auth & Minimal Guest Activity Logging

- **`src/tams/admin_auth.py` (new, stdlib-only):** Fail-closed env-backed `AdminAuthManager` (`TAMS_ADMIN_USERNAME`, `TAMS_ADMIN_PASSWORD_HASH` preferred PBKDF2-SHA256, `TAMS_ADMIN_PASSWORD` fallback, `TAMS_ADMIN_SESSION_TTL_SECONDS`, `TAMS_TRUST_PROXY_HEADERS`), constant-time comparisons, random in-memory session tokens, offline `ipaddress`-based `derive_coarse_location()`, coarse `parse_device_name()` (never raw `User-Agent`), and strictly minimal `GuestActivityStore` (`ip`, `device_name`, `location`, `last_seen_at`).
- **`src/tams/ui_service.py`:** Keeps User workspace routes open without login; gates `PROTECTED_ADMIN_GET_PATHS` and `PROTECTED_ADMIN_POST_PATHS` behind server-verified `tams_admin_session` (`HttpOnly; SameSite=Strict`) cookie auth; adds `GET /api/admin/auth/status`, `POST /api/admin/auth/login`, `POST /api/admin/auth/logout`, and protected `GET /api/admin/guest_activity`; records guest visits on unauthenticated `GET /` / `/index.html` only.
- **`src/tams/ui_theme.css` & `src/tams/ui_static.html`:** Adds `#adminLoginGate`, `#adminProtectedContent` (`hidden` until authenticated), `#adminSessionBar` / `#btnAdminLogout`, and `#adminGuestActivityCard` (`#adminGuestTable`) inside Admin Overview; removes unauthenticated `loadStorage()` / `loadDashboard()` calls on initial page load.
- **Tests:** Added `tests/_admin_test_helper.py` and `tests/test_admin_auth_guest_activity.py`; updated 7 existing Admin HTTP test modules to authenticate via the test-only helper.
- **Docs:** Updated `docs/config_and_secret_rotation.md` and `TAMS_CONTINUATION_ROADMAP.md` with placeholder-only env var configuration and privacy scope.

## Completed in Phase 70

- **`src/tams/network_sim.py`:** Added optional `trace_events` field on `SimRunResult` and `record_trace: bool = False` on `run_simulated_transfer()` (exact Phase 63–65 determinism preserved).
- **`src/tams/network_visualizer.py` (new, stdlib-only):**
  - Reuses Phase 63–65 scenarios (`SCENARIOS`) and saved `ablation_summary.json` benchmarks plus Phase 69 `provider_style()`.
  - `build_simulated_comparison_trace()` outputs synchronized RR vs. TAMS traces with route metrics, milestones (429/timeout/reroute), network shift/outage events, and large-workload event sampling (`events_sampled`). Strictly labeled `mode="simulated"`, `is_live=False`.
  - `build_live_telemetry_snapshot()` outputs strictly separated live/mock transfer telemetry without inventing fake packets.
- **`src/tams/ui_service.py`:** Added `TransferService.get_visualizer_live_snapshot()` and GET routes `/api/visualizer/scenarios`, `/api/visualizer/trace`, and `/api/visualizer/live`.
- **Admin Workspace UI (`ui_theme.css`, `ui_static.html`):** Added `#adminNetworkVisualizerCard` inside **Admin Workspace → Scheduling Experiments** (User Workspace untouched) with Simulated vs. Live mode toggle/badges, scenario & policy selectors, Play/Pause/Replay/Speed/Scrubber, synchronized side-by-side RR vs. TAMS SVG topology + route tables, chronological route-change/recovery event feed, and reduced-motion CSS support.
- **`tests/test_phase70_network_visualizer.py`:** Covers `record_trace` determinism, fault/large scenario traces & sampling, live vs. simulated separation, HTTP API round-trip, UI markers, reduced motion, Admin-only placement, and secret hygiene.

## Next Action

- Wait for explicit confirmation before starting **Phase 78 — Visual Chunk Map**. Resume from its section in [the plan](plan.md). Release packaging requires separate authorization.
