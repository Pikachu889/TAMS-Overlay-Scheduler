# TAMS Phase 12 — Local Scheduling Analysis (TAMS vs. Round-Robin)

**Runner:** [phase12_scheduling_analysis.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/spikes/phase12_scheduling_analysis.py)  
**Artifacts:** [simulation_runs.csv](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase12-output/simulation_runs.csv), [simulation_summary.json](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase12-output/simulation_summary.json), [phase12_comparison.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase12-output/phase12_comparison.png)  
**Secrets policy:** Zero tokens, webhook URLs, S3 keys, or raw file contents appear in code or outputs.

## 1. Simulated Workload Comparison (`mode="simulated"`, `n=3` trials each)

All workloads use identical 1 MiB payloads (`8 × 128 KiB` chunks, `num_workers=3`, `base_upload_latency=15 ms`, `base_download_latency=10 ms`) executed directly through `src/tams/multipath_scheduler.py`. Every trial verified byte-for-byte SHA-256 (`sha_ok=True`).

| Workload | Policy | Upload Duration (mean ± SD) | Download Duration (mean ± SD) | Avg 429s | Avg Reroutes | Availability (%) | SHA OK |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| `balanced_no_429` | `rr` | **0.174 ± 0.023 s** | 0.114 ± 0.020 s | 0.0 | 0.0 | 100.0% | True |
| `balanced_no_429` | `tams` | 0.233 ± 0.068 s | 0.156 ± 0.058 s | 0.0 | 0.0 | 100.0% | True |
| `asymmetric_per_dest_429` | `rr` | 0.533 ± 0.037 s | 0.175 ± 0.062 s | 3.0 | 3.0 | 72.7% | True |
| `asymmetric_per_dest_429` | `tams` | **0.186 ± 0.032 s** | 0.147 ± 0.032 s | **1.0** | **1.0** | **88.9%** | True |
| `provider_global_cooldown` | `rr` | 0.425 ± 0.039 s | 0.134 ± 0.006 s | 3.0 | 3.0 | 72.7% | True |
| `provider_global_cooldown` | `tams` | **0.201 ± 0.027 s** | 0.170 ± 0.068 s | **1.0** | **1.0** | **88.9%** | True |
| `mixed_caps_and_headerless_r2` | `rr` | 0.239 ± 0.037 s | 0.173 ± 0.043 s | 0.0 | 0.0 | 100.0% | True |
| `mixed_caps_and_headerless_r2` | `tams` | 0.201 ± 0.013 s | 0.154 ± 0.035 s | 0.0 | 0.0 | 100.0% | True |

## 2. Saved Live Reference Baselines (`mode="live"` — distinct from simulation)

- **Phase 4 live Discord 10-run pilot** ([summary_comparison.csv](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase4-output/summary_comparison.csv), 25 MiB in 512 KiB chunks):
  - `baseline_rr`: `9.57 ± 0.53 Mbps`, `21.97 ± 1.39 s`, `0.00 ± 0.00%` 429 penalty rate.
  - `tams`: `9.51 ± 0.51 Mbps`, `22.11 ± 1.31 s`, `0.97 ± 1.64%` 429 penalty rate.
- **Phase 8 live headline** ([matrix_results.json](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase8-output/matrix_results.json)): `live_headline_12mib_resume` (Discord + R2, interrupted at 10/24 & resumed): `12,582,912 B` uploaded / downloaded / SHA-256 verified in `17.166 s` (`12.21 Mbps`, `0` 429s).

## 3. Objective Interpretation & Uncertainty

- **No universal winner:** When all destinations are healthy (`balanced_no_429`) or lightly loaded (Phase 4 live Discord 10-run pilot), Round-Robin performs as well as or slightly faster than TAMS because TAMS maintains lock-coordinated token state and probe ordering.
- **Clear benefit under rate-limit asymmetry:** When one destination throttles (`asymmetric_per_dest_429`) or a provider enforces a shared global cooldown (`provider_global_cooldown`), TAMS cuts upload duration roughly in half (`0.533 → 0.186 s` and `0.425 → 0.201 s`), reduces 429s from `3.0 → 1.0`, and raises observed route availability (`72.7% → 88.9%`).
- **Download durations:** Download variance is higher and largely overlapping across policies because retrieval follows recorded `remote_refs` rather than upload-time token state.
- **Simulation limitations:** Fixed synthetic sleep latencies do not capture real WAN jitter, TLS handshake overhead, or Discord CDN download asymmetry observed in Phase 3. Sample size `n=3` per cell provides basic SD/min/max spread; larger `n` would narrow confidence intervals.
