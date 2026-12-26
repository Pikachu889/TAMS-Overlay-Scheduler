# TAMS Phase 8 — End-to-End Evaluation & Live Demo Guide

**Runner:** [phase8_eval_matrix.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/spikes/phase8_eval_matrix.py)  
**Artifacts:** [matrix_results.csv](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase8-output/matrix_results.csv), [matrix_results.json](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase8-output/matrix_results.json), [phase8_summary.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase8-output/phase8_summary.png)  
**Secrets policy:** Zero tokens, webhook URLs, S3 keys, or raw file contents appear in logs, artifacts, or charts.

## 1. Evaluation Matrix Results

Every run separately reports **bytes uploaded**, **bytes downloaded**, and **hash-verified bytes**. Every `sha_verified=True` row passed both exact byte-length matching and whole-file SHA-256 verification.

| Case ID | Mode | Policy | File | Size (B) | Uploaded (B) | Downloaded (B) | Verified (B) | Time (s) | Upload (Mbps) | 429s | Reroutes | Resumed | SHA OK | Providers |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |
| `mock_tiny_0b` | `mock` | `tams` | `empty.bin` | 0 | 0 | 0 | 0 | 0.000 | 0.00 | 0 | 0 | No | **True** | `{}` |
| `mock_tiny_1b` | `mock` | `tams` | `one_byte.bin` | 1 | 1 | 1 | 1 | 0.097 | 0.00 | 0 | 0 | No | **True** | `{"discord": 1}` |
| `mock_boundary_1mib` | `mock` | `tams` | `boundary.bin` | 1,048,576 | 1,048,576 | 1,048,576 | 1,048,576 | 0.166 | 203.47 | 0 | 0 | No | **True** | `{"discord": 3, "telegram": 1}` |
| `mock_varied_jpg` | `mock` | `tams` | `sample.jpg` | 600,004 | 600,004 | 600,004 | 600,004 | 0.161 | 107.37 | 0 | 0 | No | **True** | `{"discord": 3, "telegram": 1}` |
| `mock_varied_zip` | `mock` | `tams` | `archive.zip` | 650,004 | 650,004 | 650,004 | 650,004 | 0.171 | 119.11 | 0 | 0 | No | **True** | `{"discord": 3, "telegram": 1}` |
| `mock_rr_429` | `mock` | `rr` | `throttle.bin` | 1,048,576 | 1,048,576 | 1,048,576 | 1,048,576 | 0.720 | 15.77 | 3 | 3 | No | **True** | `{"discord": 5, "telegram": 3}` |
| `mock_tams_429` | `mock` | `tams` | `throttle.bin` | 1,048,576 | 1,048,576 | 1,048,576 | 1,048,576 | 0.277 | 103.06 | 1 | 1 | No | **True** | `{"discord": 5, "telegram": 3}` |
| `mock_resume_6route` | `mock` | `tams` | `resume.bin` | 2,097,152 | 2,097,152 | 2,097,152 | 2,097,152 | 0.331 | 162.22 | 0 | 0 | **Yes** | **True** | `{"discord": 6, "telegram": 2}` |
| `live_small_txt` | `live` | `tams` | `notes.txt` | 62,900 | 62,900 | 62,900 | 62,900 | 3.160 | 0.31 | 0 | 0 | No | **True** | `{"discord": 2}` |
| `live_boundary_1mib` | `live` | `tams` | `boundary_1mib.bin` | 1,048,576 | 1,048,576 | 1,048,576 | 1,048,576 | 2.653 | 6.53 | 0 | 0 | No | **True** | `{"discord": 3, "r2": 1}` |
| **`live_headline_12mib_resume`** | **`live`** | **`tams`** | **`headline_demo_12mib.zip`** | **12,582,912** | **12,582,912** | **12,582,912** | **12,582,912** | **17.166** | **12.21** | **0** | **0** | **Yes** | **True** | **`{"discord": 22, "r2": 2}`** |

*Multi-GB local streaming note:* Phase 2 ([bench_large_local.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/tests/bench_large_local.py)) separately verified **256 MiB** (`18` chunks, `268,435,456 B`) and **2.0 GiB** (`137` chunks, `2,147,483,648 B`) streaming split/reassembly with exact SHA-256 match.

## 2. Key Findings for the Course Report

1. **Asymmetric rate-limit scheduling (`mock_rr_429` vs. `mock_tams_429`):** Under deterministic per-destination HTTP 429 throttling (`retry_after=0.25s`), TAMS cut transfer time by **61.5%** (`0.277 s` vs `0.720 s`), reduced 429 penalties from **3 → 1**, and increased upload goodput from **15.77 Mbps → 103.06 Mbps** by placing the throttled route into cooldown and rerouting immediately.
2. **Resumable live dual-provider headline run (`live_headline_12mib_resume`):** A **12 MiB** `.zip`-headed payload (24 × 512 KiB chunks) was split, uploaded across **Discord (`tams-test-1..3`) + Cloudflare R2 (`tams-r2-1`)**, **interrupted at 10/24 chunks**, **resumed without re-uploading completed chunks**, downloaded concurrently, reconstructed, and whole-file SHA-256 verified (`12,582,912 B` uploaded / downloaded / verified, `17.166 s`, `12.21 Mbps`). All 24 remote chunks were deleted afterward.
3. **Heterogeneous header insight:** Cloudflare R2 does not return `X-RateLimit-Remaining` on normal `200 OK` responses, so after its initial probe (once per phase of the resumed run = 2 chunks), TAMS favored Discord routes advertising known positive remaining tokens.

## 3. Honest Limitations

- **Telegram live leg blocked:** `api.telegram.org:443` is unreachable from Pakistan (`ConnectTimeout` / `TcpTestSucceeded: False`), so live dual-provider evaluation ran across **Discord + Cloudflare R2**, while the **Discord + Telegram 6-route** matrix ran in `mock` mode.
- **No storage/retention guarantee:** Discord and Telegram are chat platforms **not designed for storage** — no SLA, no long-term retention, and potential ToS ambiguity for automated bulk storage. TAMS demonstrates *transport, scheduling, reliability, and resumability*, with the local `manifest.json` as the authoritative catalog.
- **Live 429s not forced:** Live tests stayed well within normal educational API usage (`0` live 429s in Phase 8); 429 cooldown/reroute behavior is demonstrated deterministically in `mock_rr_429` vs `mock_tams_429`.

## 4. Short Live Demo Script (5 Minutes)

1. **Launch the local UI:**
   ```powershell
   $env:PYTHONPATH = "src"
   .\.venv\Scripts\python.exe -m tams.ui_service
   ```
   Open `http://127.0.0.1:8765`.
2. **Pick a file** (e.g., any `.jpg` / `.pdf` / `.zip`, or click **Stage 1 MiB Sample**).
3. **Select destinations:** check `discord:tams-test-1..3` + `r2:tams-r2-1` (leave `telegram:*` unchecked in Pakistan).
4. **Run TAMS transfer:** click **Start**, show live KPIs (state, Mbps, uploaded/downloaded vs. hash-verified bytes), per-destination chunk counts, and per-chunk state chips.
5. **Show verified output:** open `tams_ui_runs\<transfer_id>\verified_<filename>` to prove the reconstructed file opens normally and matches the original.
6. **Show evaluation chart:** display [phase8_summary.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase8-output/phase8_summary.png) and [matrix_results.csv](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase8-output/matrix_results.csv).
