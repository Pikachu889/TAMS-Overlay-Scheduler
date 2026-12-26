# TAMS: Token-Aware Multipath Scheduling

TAMS is a Python application-layer multipath file-transfer prototype built for a Computer Networks course. It slices arbitrary files into indexed binary chunks, distributes them across multiple authorized destinations (**Discord**, **Cloudflare R2**, and **Telegram**), handles rate limits with cooldown and rerouting, supports crash-safe resumption via an authoritative local manifest, and verifies byte-for-byte reconstruction with SHA-256.

> [!WARNING]
> **Important Disclaimer — Academic Prototype, Third-Party Platforms & Unsigned Binary**
> - **Academic course project only ("AS IS"):** Built for a Computer Networks course with no warranty, privacy guarantee, retention guarantee, or SLA. Do not rely on it for critical backups or production data.
> - **Third-party platforms & Terms of Service:** Discord and Telegram are messaging platforms **not designed for file storage**. Use only team-owned, authorized test channels/buckets; you are solely responsible for ToS, rate-limit, and legal compliance.
> - **No payload encryption:** Chunks are SHA-256 verified for integrity, **not encrypted** at rest. Do not upload sensitive, private, or regulated files, and never commit real credentials (`config.json`, `.env`).
> - **Unsigned `TAMS.exe`:** Verify `SHA256SUMS.txt` before running; override the default Admin hash via `TAMS.exe --setup-admin` for non-demo use.
>
> Read the full [DISCLAIMER.md](DISCLAIMER.md), [LICENSE](LICENSE), and [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) before using or distributing this repository or release binaries.

## Architecture

```text
Local Two-Pane UI (ui_static.html)
  -> Local Transfer Service (ui_service.py + SQLite history)
       -> Streaming Chunk Store (local_store.py + SHA-256)
       -> Authoritative Local Manifest (manifest.py, schema v1.0)
       -> Multipath Scheduler (multipath_scheduler.py: TAMS / RR)
            -> DiscordWebhookAdapter   (tams-test-1..3, 8 MiB provisional)
            -> CloudflareR2Adapter     (SigV4 S3-compatible, 16 MiB)
            -> TelegramBotAdapter      (tams-test-1..3, 15 MiB provisional)
```

## Quick Install (Clean Environment)

- **Python:** 3.10+ (verified on Python 3.15 in `.venv`)
- **Dependencies:** locked in [requirements-lock.txt](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/requirements-lock.txt) (no extra packages needed for UI, R2 SigV4, or tests).

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-lock.txt
```

## Configuration & Secrets Hygiene

Copy [config.example.json](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/config.example.json) to `config.json` (gitignored) and fill in your team-owned credentials locally. Never commit or paste real tokens/URLs. See [config_and_secret_rotation.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/config_and_secret_rotation.md) for key details and secret-rotation steps.

## Launch the Local UI

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m tams.ui_service
```

Open `http://127.0.0.1:8765`:
1. Enter a local file path (any format: `.jpg`, `.pdf`, `.zip`, `.bin`, etc.) or click **Stage 1 MiB Sample**.
2. Select destinations (`mock:*` for offline, or `discord:tams-test-1..3` + `r2:tams-r2-1` for live; leave `telegram:*` unchecked where `api.telegram.org` is blocked).
3. Click **Start** (supports **Pause / Resume / Cancel**).
4. Reconstructed verified files are saved to `tams_ui_runs\<transfer_id>\verified_<filename>` only after exact size and whole-file SHA-256 verification.

## Verification & Evaluation Commands

```powershell
# All unit, scheduling, security, and report tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# Large-file local streaming round trips (256 MiB + 2.0 GiB)
.\.venv\Scripts\python.exe tests/bench_large_local.py

# Phase 8 full evaluation matrix (mock 6-route Discord+Telegram + live 12 MiB Discord+R2 interrupted/resumed headline run)
.\.venv\Scripts\python.exe spikes/phase8_eval_matrix.py

# Scheduling Research Track (Phases 63–65, offline simulated, n=10 repeats)
.\.venv\Scripts\python.exe spikes/phase63_controlled_simulations.py --repeats 10
.\.venv\Scripts\python.exe spikes/phase64_benchmark_ablation.py --repeats 10
.\.venv\Scripts\python.exe spikes/phase65_generate_charts.py
```

## Key Verified Results

- **Local streaming scale:** 256 MiB and 2.0 GiB round-trip SHA-256 verified.
- **Simulated 10-scenario suite (`mode="simulated"`, `n=10`, Phases 63–65):** `tams_adaptive` vs. `rr` achieved **8 wins, 2 ties, 0 losses** ($G_T$ **+8.78% to +72.04%**, $G_B$ **+9.62% to +257.64%** on asymmetric/fault/large workloads; ties on `equal_speeds` `0.00%` and `variable_latency` `-0.20%`). On 128 MiB `large_transfers`, `tams_adaptive` finished in `9.133 s` (`117.56 Mbps`) vs. `rr` `22.440 s` (`47.85 Mbps`) and `tams_original` `57.782 s` (`18.58 Mbps`, headerless R2 starvation). Honest tradeoffs vs. `tams_original` on step-drop/outage scenarios are documented in the CN final report.
- **Asymmetric 429 (`mock`, 6 routes, Phase 8):** Static RR `0.720 s` (3× 429s, 15.77 Mbps) vs. TAMS `0.277 s` (1× 429, 103.06 Mbps) — **61.5% faster**.
- **Live headline (`live`, Discord + R2, interrupted at 10/24 chunks & resumed, Phase 8):** `12,582,912 B` uploaded / downloaded / SHA-256 verified in `17.166 s` (`12.21 Mbps`).

*(Telegram live checks were blocked in Pakistan because `api.telegram.org:443` timed out; `TelegramBotAdapter` is implemented and mocked-tested. SeaweedFS is modeled in simulation only; a live adapter is future work.)*

## Scheduling Research Track (Phases 59–65)

- **CN Final Report:** [phase65_cn_final_report.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase65_cn_final_report.md)
- **Scheduler Audit & Baseline (Phase 59):** [phase59_scheduler_audit.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase59_scheduler_audit.md)
- **All 8 PNG Charts (`mode="simulated"`):** [phase65-output/charts/](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/charts/01_completion_time_by_scenario.png)
- **Reproducible CSV/JSON Exports & SHA-256 Manifest:** [phase65_chart_manifest.json](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/data/phase65_chart_manifest.json)

## Documentation Index

- Phase 0 — [phase0_spec.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase0_spec.md)
- Phase 3 — [phase3_capability_matrix.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase3_capability_matrix.md)
- Phase 7 — [phase7_security_and_limits.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase7_security_and_limits.md)
- Phase 8 — [phase8_evaluation_and_demo.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase8_evaluation_and_demo.md) & [phase8_summary.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase8-output/phase8_summary.png)
- Phase 9 — [phase9_report_section.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase9_report_section.md) & [config_and_secret_rotation.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/config_and_secret_rotation.md)
- Phases 59–65 — [phase59_scheduler_audit.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase59_scheduler_audit.md) & [phase65_cn_final_report.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase65_cn_final_report.md)
- Desktop UI & Usability — [tams_calm_workspace_design.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/tams_calm_workspace_design.md), [phase35_visual_system.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase35_visual_system.md), [phase38_desktop_usability_review.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase38_desktop_usability_review.md)
- Desktop Interface (Adaptive Studio, Phases 71–82) — [plan.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/plan.md), [phase82_visual_testing_and_final_review.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase82_visual_testing_and_final_review.md), [agent_handoff.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/agent_handoff.md) *(222/222 unit tests passing; 6 sanitized review screenshots in `docs/review_evidence/phase82/`)*
- Desktop Packaging & Release — [windows_packaging_and_release.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/windows_packaging_and_release.md)

## Desktop Packaging (Windows)

```powershell
# Build a secret-free standalone Windows x64 TAMS.exe candidate in %TEMP% (does not modify dist/)
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe scripts/build_windows_exe.py

# Run frozen TAMS.exe verification tests against the built candidate
$env:TAMS_EXE_CANDIDATE = "C:\path\to\candidate\TAMS.exe"
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m unittest tests.test_windows_exe_packaging -v

# Legacy portable ZIP builder (preserved alongside TAMS.exe)
.\.venv\Scripts\python.exe scripts/build_windows_package.py

# Run directly via the desktop launcher (isolated %LOCALAPPDATA%\TAMS data dir)
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m tams.launcher --version
```

The latest `v1.2.0` standalone `TAMS.exe` release bundle (with Backend Relay support and unified purple Adaptive Studio UI) is staged at `dist/tams-desktop-1.2.0-windows-exe-v2/` (alongside preserved `v1.0.0`, `v1.1.0`, and earlier running `v1.2.0` builds). `dist/` is gitignored so binaries can be uploaded directly to the GitHub Releases tab without bloating Git history. See [windows_packaging_and_release.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/windows_packaging_and_release.md) for checksums, flags, logs, migration, and the pass/fail/blocked/unrun matrix, and [relay_deployment_guide.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/relay_deployment_guide.md) to deploy the zero-secret Cloudflare Worker or Python Relay Server for Discord, Telegram, and Cloudflare R2.

## License, Third-Party Notices & Disclaimer

- **Project license:** [MIT License](LICENSE) — Copyright (c) 2026 Abdul Rafay and Ahmed Ibrahim (TAMS Course Project).
- **Third-party attribution:** [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) (all bundled libraries and Microsoft Edge WebView2 host-runtime note).
- **Usage & safety disclaimer:** [DISCLAIMER.md](DISCLAIMER.md) (academic prototype terms, third-party ToS responsibility, no payload encryption, unsigned executable and default Admin hash notes).

**Team:** Abdul Rafay (CMS 556064) and Ahmed Ibrahim (CMS 577476).
