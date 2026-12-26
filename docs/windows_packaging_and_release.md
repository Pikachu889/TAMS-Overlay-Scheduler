# TAMS Desktop — Windows Packaging & Release Guide

## v1.2.0 Standalone Windows x64 Executable Release (`TAMS.exe`)

**Release Date:** 2026-12-27  
**Version:** `1.2.0` ([src/tams/__init__.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/__init__.py))  
**Packager:** [scripts/build_windows_exe.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/scripts/build_windows_exe.py) · **Spec:** [tams.spec](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/tams.spec)  
**Build Dependencies:** [requirements-build.txt](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/requirements-build.txt) *(separate from untouched [requirements-lock.txt](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/requirements-lock.txt))*  
**Launcher:** [src/tams/launcher.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/launcher.py) · **Window Host:** [src/tams/desktop_window.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/desktop_window.py)  
**Legal & Disclaimer:** [LICENSE](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/LICENSE) · [THIRD_PARTY_LICENSES.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/THIRD_PARTY_LICENSES.md) · [DISCLAIMER.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/DISCLAIMER.md) · **Relay Guide:** [relay_deployment_guide.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/relay_deployment_guide.md)

> [!IMPORTANT]
> **Updated release staged at `dist/tams-desktop-1.2.0-windows-exe-v2/` (includes Backend Relay client + unified purple Adaptive Studio UI).** The earlier `dist/tams-desktop-1.2.0-windows-exe/TAMS.exe` was running on the host (PIDs `18672`/`28484`) and left untouched with its matching manifest/checksums; close it and swap (or upload from `dist/tams-desktop-1.2.0-windows-exe-v2/`). Existing ZIP releases (`tams-desktop-1.0.0-windows*`, `tams-desktop-1.1.0-windows*`) were preserved unchanged. The binary is **unsigned**; verify `SHA256SUMS.txt` and read [DISCLAIMER.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/DISCLAIMER.md) before publishing or running.

### 1.1 Toolchain, Runtime Dependency & Offline Fallback

- **Freezer:** `PyInstaller 6.22.3` (`--onefile`, `console=True` with runtime hide when launching the GUI window so `--version`, `--help`, `--setup-admin`, and `--no-browser` keep clean stdout/stderr).
- **Desktop window host:** `pywebview 6.2.1` + `pythonnet 3.2.1` (`gui="edgechromium"`), backed by the **Microsoft Edge WebView2 Runtime (Evergreen)**.
  - Verified host runtime: `159.0.4402.78` on `Windows-10-10.0.19045-SP0` (`AMD64`, Python `3.15.2`).
  - **Offline fallback:** If WebView2 Runtime is missing or unavailable (also testable via `TAMS_SIMULATE_NO_WEBVIEW2=1`), `detect_webview2_runtime()` returns `available=False` and `launcher.py` falls back automatically to the default local browser offline without failing startup.
- **License notices:** Bundled in `THIRD_PARTY_LICENSES.txt` alongside the candidate executable.
- **Supported OS:** Windows 10/11 x64 (`AMD64`). Build verified on Windows 10 `10.0.19045` x64.

### 1.2 Promoted Release Artifacts, Checksums & PE Metadata

- **Updated release directory (staged):** `dist/tams-desktop-1.2.0-windows-exe-v2/` *(source candidate: `C:\Users\login\AppData\Local\Temp\tams_exe_candidate_1.2.0_20261226_210739`; embedded default relay URL: `https://tams-relay.tams-relay-app.workers.dev` — zero secrets bundled)*
- **Executable:** `TAMS.exe` (`16,806,999` bytes / `16.0 MiB`, **unsigned**)
- **PE VersionInfo:** `ProductName=TAMS Desktop`, `ProductVersion=1.2.0`, `FileVersion=1.2.0.0`, `FileDescription=TAMS Overlay Scheduler Desktop`, `OriginalFilename=TAMS.exe`
- **Archive audit (`CArchiveReader`):** `76` TOC entries (incl. `relay_config.json`), `0` forbidden hits, `0` missing required entries; `tams.adapters.relay_adapter` verified inside `PYZ.pyz`.
- **Included release files & SHA-256 (`SHA256SUMS.txt`):**
  - `BUILD_MANIFEST.json`: `0eb6f30ddd8df29c2132c63fab651e00d50309b9e0ccc96cb126f65b4264b9f5`
  - `DISCLAIMER.md`: `b3274b1f8f8480c2e9bb18b27a6b139470bae46689732acc406da8d4fb7abe33`
  - `LICENSE`: `fff6c92a4435c0ddf35c85799941dbd7c32fcd865410b718a8ebeee826b3a75b`
  - `TAMS.exe`: `d2b6d3aab7f5d7f5a7c768e3e1b63acff8339836e4855c974e15c6ece3dcac58`
  - `THIRD_PARTY_LICENSES.txt`: `1dc3cabde9c1fd9a9a94bcbe58bd354e792df50eec6bb2d37cb58e099878c86f`

### 1.3 Brand Assets & Startup Animation

- `src/tams/assets/tams.ico` (`47,568` B; sizes `16, 24, 32, 48, 64, 128, 256`) — Windows PE executable icon, WebView2 window icon, and served at `/assets/tams.ico` (`image/x-icon`).
- `src/tams/assets/tams_logo.png` (`30,404` B; `256×256` RGBA) — Sidebar `.brand-mark` image, HTML `<link rel="icon" type="image/png" href="/assets/tams_logo.png">`, and splash `<video poster>`.
- `src/tams/assets/startup_splash.mp4` (`1,384,663` B) — Served at `/assets/startup_splash.mp4` (`video/mp4`, HTTP `Range` `206 Partial Content`). Plays once per session (`sessionStorage['tams-splash-seen']`), offers a keyboard-accessible **Skip** button (`Escape`/`Enter`/`Space`), auto-dismisses on `ended`/`error`/6.5s timeout, and is bypassed when reduced motion is preferred or `?no_splash=1` is passed.

### 1.4 Build, CLI Flags, Exit Codes, Logs & Admin Auth

```powershell
# Build a fresh candidate in %TEMP% (does NOT modify dist/)
.\.venv\Scripts\python.exe scripts/build_windows_exe.py

# Run frozen executable verification suite
$env:TAMS_EXE_CANDIDATE = "C:\path\to\candidate\TAMS.exe"
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m unittest tests.test_windows_exe_packaging -v
```

- **CLI flags:** `--version`, `--help`, `--browser` (skip WebView2 window, open default browser), `--no-browser` (headless local service), `--no-splash`, `--port <N>`, `--data-dir <PATH>`, `--setup-admin` (`--admin-username`, `--admin-password`, `--force`).
- **Exit codes:** `0` (normal exit / `--version` / `--help` / existing running instance detected), `2` (port already occupied — no stale markers written), `3` (data directory not writable), `4` (unexpected startup failure).
- **Single-instance & persistence:** Data remains under `%LOCALAPPDATA%\TAMS` (or `--data-dir` / `TAMS_DATA_DIR`), verified via `<data_dir>\instance.json` + `tams.pid` matched against `GET /api/version` `instance_id`. Stale markers are cleaned on next start.
- **Sanitized logs:** `<data_dir>\logs\tams.log` (rotating, secret-redacted via `redact_secrets()`).
- **Admin authentication:** Built-in salted PBKDF2-SHA256 Admin hash remains active inside frozen `TAMS.exe` per explicit user choice (no plaintext password bundled). Operators can override credentials via `TAMS.exe --setup-admin` (writes salted hash to `<data_dir>\.env`) or env vars, and can force fail-closed behavior with `TAMS_ADMIN_USERNAME=`.

### 1.5 Upgrade, Migration & Rollback (`v1.1.0` ZIP → `v1.2.0` `TAMS.exe`)

- **Upgrade / migration:** `TAMS.exe` opens existing `%LOCALAPPDATA%\TAMS` directories (including `schema_version: 1` `tams_settings.json` and prior `tams_ui_history.db` schemas) non-destructively — verified via `test_05_prior_data_dir_missing_remote_and_no_webview2_fallback`.
- **Rollback:** Stop `TAMS.exe`, retain `%LOCALAPPDATA%\TAMS` intact (or restore from a prior catalog backup JSON), and launch the preserved `dist/tams-desktop-1.1.0-windows.zip` package.

### 1.6 Verification Matrix (`v1.2.0` Candidate)

| Check | Status | Evidence / Notes |
|---|---|---|
| Build, PE VersionInfo, `SHA256SUMS.txt`, `CArchiveReader` audit (`0` forbidden) | **PASS** | `BUILD_MANIFEST.json`, `test_01` (`75` TOC entries) |
| Full source unit/integration suite | **PASS** | `226 tests in 84.853s — OK (skipped=4 frozen tests)` |
| Focused suites (`test_desktop_packaging`, `test_admin_auth_guest_activity`, Phases 39–40, 52–58, 66–70, 75–81) | **PASS** | 23 modules, all `exit=0` |
| Frozen `TAMS.exe` end-to-end suite (`test_windows_exe_packaging.py`) | **PASS** | `Ran 5 tests in 20.951s — OK`: manifest/exclusions, CLI/non-ASCII paths/exit `2` & `3`/stale recovery/MIME/`Range 206`/logs, 3-file mock batch + `submission_id` dedupe + upload-only `0` down/verified + restart persistence + Download SHA-256 + local reuse + overwrite `409` + corrupted local re-fetch + Admin auth/Reports/Chunk Map/Visualizer/logout + diagnostics redaction, explicit fail-closed `TAMS_ADMIN_USERNAME=` (`503`/`401`), prior `v1.1.0`-style data dir migration + missing remote chunk safety + `TAMS_SIMULATE_NO_WEBVIEW2=1` fallback |
| Frozen `TAMS.exe` browser UI smoke (`http://127.0.0.1:8803/`) | **PASS** | Fresh load shows `#startupSplashOverlay` + MP4 (`206`) + **Skip** button; reload suppresses replay; `?no_splash=1` bypasses splash; sidebar `.brand-mark img.brand-logo-img` renders `/assets/tams_logo.png` (`200`, `30,404` B); `/assets/tams.ico` returns `200` (`image/x-icon`); `/api/version` reports `1.2.0` / `frozen: true`; `0` console errors, `0` HTTP `>= 400`. HTML `<link rel="icon">` uses `/assets/tams_logo.png` (`image/png`) rather than `/assets/tams.ico` (intentional PNG favicon; `.ico` is used for PE/window icon). |
| Host WebView2 Runtime detection | **PASS** | `detect_webview2_runtime()` → `available=True`, `version="159.0.4402.78"`, `pywebview_installed=True` |
| Interactive double-click / native WebView2 window chrome | **UNRUN / BLOCKED** | Non-interactive dev session cannot visually inspect native window frame, taskbar icon, or manual Explorer drag-and-drop |
| Clean bare offline Windows VM (no Python, no WebView2) | **UNRUN / BLOCKED** | No clean bare Windows VM available in this environment |
| Physical Windows `125%`/`150%` DPI & NVDA/Narrator screen-reader pass | **UNRUN / BLOCKED** | Only Chromium-emulated viewports/scaling were tested earlier in Phase 80/82 |
| Code signing / SmartScreen & Defender prompt | **UNRUN / BLOCKED** | Candidate is unsigned (`"signed": false`) pending signing decision & release approval |
| Live Telegram end-to-end check | **BLOCKED** | `api.telegram.org:443` unreachable from this network; mock mode verified only |

---

## v1.1.0 Portable ZIP Release (Preserved in `dist/`)

**Release Date:** 2026-12-25  
**Version:** `1.1.0` ([src/tams/__init__.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/__init__.py))  
**Packager:** [scripts/build_windows_package.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/scripts/build_windows_package.py)  
**Launcher:** [src/tams/launcher.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/launcher.py)

## 1. Approved Windows Packaging Approach

**Portable ZIP distribution with first-run `.venv` launcher and isolated user data directory.**
- Zero extra packaging dependencies (no PyInstaller/Electron bloat; uses Python stdlib `zipfile`, `venv`, `http.server`, and `sqlite3`).
- Keeps application code and user data strictly separate:
  - App bundle extracts anywhere writable (e.g., `C:\Apps\TAMS`).
  - User data (settings, SQLite catalog, manifests, chunks, verified outputs, optional `config.json`) lives under `%LOCALAPPDATA%\TAMS` (overridable via `TAMS_DATA_DIR` or `--data-dir`).
- Enables persistent local mock-provider blobs (`persist_mock=True` in `launcher.py`, stored under `<data_dir>\tams_ui_runs\_mock_remote`) so offline clean-install demos survive restarts cleanly, while unit tests keep `persist_mock=False` by default.

## 2. Output Paths & Distribution Contents

Built artifact summary (actual build output):
- **Directory:** `dist/tams-desktop-1.1.0-windows/` (`42` files)
- **Archive:** `dist/tams-desktop-1.1.0-windows.zip` (`147,134` bytes)
- **Archive SHA-256:** `6F3CB9A999F7857610B087FCDFF5EB8339B123461A39BDC23722D7B7C95EC72C`
- **Integrity manifest:** `dist/tams-desktop-1.1.0-windows/SHA256SUMS.txt`

Included contents:
- `src/tams/` — all Python core modules + `ui_static.html`, `ui_theme.css`, `ui_shared.js`, `locales.json` (no `__pycache__`, no `*.pyc`).
- `requirements-lock.txt` — pinned dependencies.
- `config.example.json` — placeholder-only template (real `config.json` is never bundled).
- `phase8-output/*.json`, `phase12-output/*.json`, `phase23-output/*.json` — read-only saved evaluation artifacts for the Admin workspace.
- `Launch-TAMS.bat`, `Launch-TAMS.ps1`, `Stop-TAMS.bat` — Windows startup and shutdown launchers.
- `VERSION.txt`, `INSTALL.md`, `RELEASE_NOTES.md`, `SHA256SUMS.txt`.

Strictly excluded (enforced by build gate): `config.json`, `.env`, `tams_settings.json`, `*.db`, `*.db-journal`, `tams_ui_runs/`, `__pycache__/`, `*.pyc`, and any secret pattern match.

## 3. Build, Install, Startup & Shutdown

### Rebuild the package
```powershell
.\.venv\Scripts\python.exe scripts/build_windows_package.py
```

### Install & Start (Windows 10/11)
1. Extract `dist/tams-desktop-1.1.0-windows.zip` to a writable folder (e.g., `C:\Apps\TAMS`).
2. Double-click `Launch-TAMS.bat` (or run `.\Launch-TAMS.ps1`).
   - First run creates `.venv` and installs locked packages from `requirements-lock.txt` if Python 3.10+ is installed.
   - Automatically opens `http://127.0.0.1:8765` in the default browser and displays `TAMS Desktop v1.1.0` in the sidebar.
3. Optional flags:
   - `.\Launch-TAMS.ps1 -Port 8790 -DataDir D:\TamsData -NoBrowser`
   - `python -m tams.launcher --version` -> `TAMS Desktop 1.1.0`

### Shutdown
- Press `Ctrl+C` in the launcher window, or
- Double-click `Stop-TAMS.bat` (reads `%LOCALAPPDATA%\TAMS\tams.pid` and stops that process cleanly).

## 4. Clean-Install Checklist & Verification Results

- [x] Archive builds cleanly with `42` allowlisted files and `0` forbidden files or secret matches (`automated`).
- [x] Extracted `SHA256SUMS.txt` matches every packaged file byte-for-byte (`automated`).
- [x] `python -m tams.launcher --version` prints `TAMS Desktop 1.1.0` (`automated`).
- [x] Clean extracted folder + fresh data dir launches `/api/version`, serves `/`, `/ui_theme.css`, `/ui_shared.js`, and writes `tams.pid` (`automated` — [test_desktop_packaging.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/tests/test_desktop_packaging.py)).
- [x] Custom settings (`theme: "light"`, `default_scheduler: "rr"`) and a `256 KiB` simulated `uploaded` transfer survive process restart against the same data directory (`automated`).
- [x] On-demand `POST /api/retrieve` after restart finishes as `verified` with exact whole-file SHA-256 match (`automated`).
- [ ] Bare Windows VM test (machine without preinstalled `.venv`, testing `Launch-TAMS.bat` first-run creation and `Stop-TAMS.bat` double-click) (`[MANUAL / UNRUN]`).
- [ ] Physical Windows display scaling (`100%`–`175%`), OS reduced-motion toggle, and Windows Explorer **Reveal** check (`[MANUAL / UNRUN]`).
- [ ] Live Telegram testing remains **blocked** in Pakistan (`api.telegram.org:443` unreachable); evaluated in mock mode only.

## 5. Release Notes Summary (`v1.1.0`)

- Complete **Calm Workspace** UI across User (`Upload`, `Library`, `Activity`, `Settings`) and Admin (`Overview`, `Providers`, `Experiments`, `Reports`) workspaces with Light/Dark themes, breadcrumbs, brand mark, consistent stroke icons, calm toasts, skeleton placeholders, and Windows DPI-friendly `rem` scaling.
- **Phases 39–40:** One-click `Download` with local verified-copy reuse, overwrite protection, duplicate guard, per-file `.tx-card` progress cards, aggregate batch progress bar, live speed/ETA, retry controls, and cross-page sidebar live indicator.
- **Phase 41:** Refined File Library with persisted List/Grid views (`minmax(250px, 1fr)`), quick filters (`All files`, `Recent`, `Favorites`, `Ready locally`, `Stored remotely`), favorites, unclipped fixed-position `⋯` context menus, local image thumbnails, and plain-language File Details with collapsible technical metadata.
- **Phases 43–44:** Dismissible/replayable welcome guide with **Try Guided Sample Upload**, plain-language destination guidance, remembered download folder chips, purpose-grouped Settings with non-clobbering theme/locale endpoints, confirmation dialog on **Reset to Defaults**, `GET /api/admin/summary`, separate Uploaded/Downloaded/Hash-Verified byte accounting, TAMS vs Round-Robin comparison cards, synced Reports filters, and grouped byte-comparison SVG chart.
- **R2 Chunk-Key Collision Fix:** Scoped Cloudflare R2 keys to `transfers/<transfer_id>/chunk_XXXXXXXX.bin` (backward compatible with legacy manifests) and improved retrieval error reporting with chunk index, provider alias, and failure category.
- Honest scope limits: Discord and Telegram are chat platforms **not designed for storage**; User/Admin view separation does not provide account authentication or role-based access control.
