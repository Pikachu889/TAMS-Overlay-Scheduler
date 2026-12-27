# TAMS Networking Improvements Report

## Summary & Scope

This report records the implementation, repeatable benchmarks, and verification of four networking improvements for **TAMS (Token-Aware Multipath Scheduling)**, executed strictly in order (`1 → 2 → 3 → 4`) with the Part 1 baseline captured **before** modifying download scheduling or placement behavior:

1. **Repeatable end-to-end baseline benchmark** (`src/tams/e2e_benchmark.py`, `spikes/run_networking_benchmarks.py`).
2. **Shared-bottleneck and relay-failure testing** (`src/tams/network_sim.py`, `src/tams/shared_bottleneck_eval.py`, `src/tams/ui_service.py`, `tests/test_shared_bottlenecks.py`).
3. **Adaptive download scheduling across existing replicas** (`src/tams/completion_scheduler.py`, `src/tams/multipath_scheduler.py`, `tests/test_adaptive_download_scheduling.py`).
4. **Failure-domain-aware replication and recovery testing** (`src/tams/replication.py`, `src/tams/multipath_scheduler.py`, `src/tams/transfer_planner.py`, `src/tams/batch_queue.py`, `src/tams/ui_service.py`, `src/tams/ui_static.html`, `tests/test_failure_domain_replication.py`).

**Safety & privacy boundaries preserved:** During the initial Items 1–4 pass no traffic was sent to live providers or the deployed Cloudflare Worker (`live WAN: UNRUN / PENDING AUTHORIZATION`). Follow-up Items 5, 7, and 8 — including the authorized live WAN verification, updated Cloudflare Worker deployment, `requirements-lock.txt` normalization, and rebuilt `dist/` bundle — are documented in [networking_improvements_5_7_8_report.md](networking_improvements_5_7_8_report.md). No credentials, webhook URLs, personal filesystem paths, or raw file contents appear in code, exported datasets, or this report.

---

## Verified Desktop Scheduler Configuration

Confirmed directly in `src/tams/ui_service.py`:

- **Upload path:** `schedule_upload_multipath(..., policy="rr" if job.policy == "rr" else "tams", num_workers=min(6, max(1, len(routes))), replication_factor=job.replication_factor, replication_policy=normalize_replication_policy(job.replication_policy))`
- **Download path:** `schedule_download_multipath(..., num_workers=min(6, max(1, len(routes))))` (defaults to `selection_strategy="adaptive"` after Part 3; `selection_strategy="reference_order"` retained for paired comparison and backward compatibility).
- **Pre-edit baseline test suite:** `Ran 233 tests in 90.635s — OK (skipped=5)` (5 skipped = frozen `TAMS.exe` tests requiring `TAMS_EXE_CANDIDATE`).
- **Post-change full test suite:** `Ran 247 tests in 110.359s — OK (skipped=5)`.

---

## Reproduction Commands & Experimental Methodology

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
# Benchmarks (synthetic payloads, deterministic seeds, paired trial order)
.\.venv\Scripts\python.exe spikes/run_networking_benchmarks.py --part 1 --repeats 10
.\.venv\Scripts\python.exe spikes/run_networking_benchmarks.py --part 2 --repeats 10
.\.venv\Scripts\python.exe spikes/run_networking_benchmarks.py --part 3 --repeats 10
.\.venv\Scripts\python.exe spikes/run_networking_benchmarks.py --part 4 --repeats 10

# Focused networking & relay test suite
.\.venv\Scripts\python.exe -m unittest tests.test_relay_architecture tests.test_multipath_scheduler tests.test_r2_collision_fix tests.test_phase25_retrieval_recovery tests.test_phase68_session_recovery tests.test_shared_bottlenecks tests.test_adaptive_download_scheduling tests.test_failure_domain_replication -v

# Full repository test suite
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

| Part | Base seed | Repetitions | Exported artifacts (`networking-eval-output/`) |
|---|---:|---:|---|
| 1 — E2E baseline | `7100` | `10` paired/scenario (`240` trials total, `0` failures) | `part1_baseline_trials.csv`, `part1_baseline_trials.json`, `part1_baseline_summary.json` |
| 2 — Bottlenecks & relay failures | `7200` | `10` sim/policy (`140` sim trials) + `5` local HTTP cases | `part2_bottleneck_trials.json`, `part2_bottleneck_summary.json` |
| 3 — Adaptive download comparison | `7300` | `10` paired/scenario (`40` trials) | `part3_download_comparison.csv`, `part3_download_comparison.json` |
| 4 — Failure-domain replication cost | `7400` | `10` paired (`20` trials) | `part4_replication_cost.csv`, `part4_replication_cost.json` |

### Single-Route Baseline Choice (Pre-Selected Before Trials)

- **Chosen single route:** `r2:tams-r2-1`
- **Rationale:** Highest nominal bandwidth and lowest base RTT in every candidate route set, with no 429 cap or injected outage.

### Metric Definitions & Observation Points

| Metric | Definition | Observation point |
|---|---|---|
| `upload_time_s` | Wall-clock seconds for `schedule_upload_multipath` | Client orchestrator |
| `verified_download_time_s` | Wall-clock seconds for `schedule_download_multipath` + streaming SHA-256 reassembly | Client orchestrator |
| `round_trip_time_s` | `upload_time_s + verified_download_time_s` | Client orchestrator |
| `useful_upload_goodput_mbps` | `(file_size_bytes * 8) / (upload_time_s * 1e6)` | Client orchestrator |
| `wire_bytes_sent` | Total raw payload bytes submitted to `adapter.upload` (incl. retries) | `InstrumentedAdapter` boundary |
| `retry_overhead_pct` | `100 * (wire_bytes_sent - file_size_bytes * R) / (file_size_bytes * R)` | `InstrumentedAdapter` boundary |
| `request_latency_p50_ms` / `p95_ms` | Median / 95th-percentile per-request duration | `InstrumentedAdapter` boundary |
| `retries` | Upload retry count reported by `schedule_upload_multipath` | Scheduler summary |
| `rate_limit_429_count` / `rate_limit_wait_s` | Observed HTTP 429 responses and mandatory wait | `InstrumentedAdapter` / scheduler |
| `recovery_time_s` | Seconds from first observed failure/429 to first subsequent successful request (upload or download phase) | `InstrumentedAdapter` boundary |
| Real WAN RTT / ISP shaping / TLS edge latency | Not measured in this local pass | `unavailable` (requires authorized live WAN run) |

---

## Part 1 — End-to-End Baseline Results (Captured Before Parts 3 & 4)

All 240/240 trials achieved exact byte and SHA-256 verification (`failure_rate_pct = 0.0%`). Trial order alternated across paired repetitions with recorded seed `7100`.

### Scenario Configurations

| Scenario | File size | Chunk size | Workers | Candidate routes (all nominal) |
|---|---:|---:|---:|---|
| `small_symmetric` | `192 KiB` (`3×64 KiB`) | `64 KiB` | `3` | `discord:tams-test-1/2` (`4.0 MB/s`, `15 ms`), `r2:tams-r2-1` (`4.0 MB/s`, `15 ms`) |
| `medium_asymmetric` | `768 KiB` (`12×64 KiB`) | `64 KiB` | `3` | `discord:tams-test-1/2` (`1.2 MB/s`, `45 ms`), `r2:tams-r2-1` (`10.0 MB/s`, `8 ms`) |
| `large_asymmetric` | `3 MiB` (`24×128 KiB`) | `128 KiB` | `3` | `discord:tams-test-1/2` (`1.5 MB/s`, `40 ms`), `r2:tams-r2-1` (`12.0 MB/s`, `8 ms`) |
| `constrained_failing` | `768 KiB` (`12×64 KiB`) | `64 KiB` | `3` | `discord:tams-test-1` (`2.0 MB/s`, `25 ms`, 429 cap `2 req/0.35s`, 503 `[0.15s, 0.45s]`), `discord:tams-test-2` (`2.0 MB/s`, `20 ms`), `r2:tams-r2-1` (`6.0 MB/s`, `10 ms`) |

### Mode: `actual_local_http_direct` (Loopback HTTP Providers Directly, `n=10`/policy)

| Scenario | Policy | Upload (s) mean ± CI95½ | Verified DL (s) mean | RTT (s) mean ± CI95½ | Goodput (Mbps) | Lat p50 / p95 (ms) | Retries / Overhead | 429 count |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `small_symmetric` | `single_route` | `0.1634 ± 0.0142` | `0.1853` | `0.3487 ± 0.0150` | `9.73` | `36.4 / 43.4` | `0.0 / 0.0%` | `0.0` |
| `small_symmetric` | `rr` | `0.1005 ± 0.0040` | `0.1161` | `0.2166 ± 0.0048` | `15.69` | `55.2 / 67.1` | `0.0 / 0.0%` | `0.0` |
| `small_symmetric` | `tams` | `0.0999 ± 0.0033` | `0.1179` | `0.2178 ± 0.0049` | `15.77` | `55.5 / 69.0` | `0.0 / 0.0%` | `0.0` |
| `medium_asymmetric` | `single_route` | `0.3872 ± 0.0187` | `0.4587` | `0.8459 ± 0.0351` | `16.31` | `19.3 / 20.4` | `0.0 / 0.0%` | `0.0` |
| `medium_asymmetric` | `rr` | `0.4572 ± 0.0153` | `0.5230` | `0.9802 ± 0.0317` | `13.79` | `105.3 / 134.3` | `0.0 / 0.0%` | `0.0` |
| `medium_asymmetric` | `tams` | `0.2978 ± 0.0323` | `0.3357` | `0.6335 ± 0.0471` | `21.46` | `29.2 / 133.5` | `0.0 / 0.0%` | `0.0` |
| `large_asymmetric` | `single_route` | `0.9448 ± 0.1492` | `1.0793` | `2.0240 ± 0.2951` | `27.49` | `23.9 / 25.0` | `0.0 / 0.0%` | `0.0` |
| `large_asymmetric` | `rr` | `1.0379 ± 0.0742` | `1.2310` | `2.2689 ± 0.2211` | `24.43` | `132.7 / 165.1` | `0.0 / 0.0%` | `0.0` |
| `large_asymmetric` | `tams` | `0.5627 ± 0.1434` | `0.6844` | `1.2471 ± 0.3077` | `47.92` | `31.2 / 143.8` | `0.0 / 0.0%` | `0.0` |
| `constrained_failing` | `single_route` | `0.4493 ± 0.0038` | `0.5229` | `0.9721 ± 0.0138` | `14.01` | `25.7 / 27.3` | `0.0 / 0.0%` | `0.0` |
| `constrained_failing` | `rr` | `0.5612 ± 0.0054` | `0.3775` | `0.9387 ± 0.0160` | `11.21` | `36.0 / 79.7` | `16.0 / 133.33%` | `0.0` |
| `constrained_failing` | `tams` | `0.2945 ± 0.0082` | `0.5133` | `0.8078 ± 0.0278` | `21.39` | `33.5 / 83.0` | `0.0 / 0.0%` | `0.0` |

Paired `actual_local_http_direct` verdicts (TAMS vs RR / single route):
- `small_symmetric`: Upload `+0.57%` vs RR (3W/3T/4L, **tie**), RTT `-0.55%` vs RR (3W/3T/4L, **tie**), RTT `+37.53%` vs `single_route` (10W/0T/0L, **better**).
- `medium_asymmetric`: Upload `+34.87%` vs RR (10W/0T/0L, **better**), RTT `+35.38%` vs RR, RTT `+25.11%` vs `single_route`.
- `large_asymmetric`: Upload `+45.79%` vs RR (10W/0T/0L, **better**), RTT `+45.04%` vs RR, RTT `+38.39%` vs `single_route`.
- `constrained_failing`: Upload `+47.52%` vs RR (10W/0T/0L, **better**), RTT `+13.94%` vs RR, RTT `+16.90%` vs `single_route`. Mean `recovery_time_s` (spanning upload + download at `InstrumentedAdapter`): RR `0.0210s`, TAMS `0.0221s` (`single_route` had no failure). Note that `rate_limit_429_count = 0.0` because the 503 outage window dominated before hitting the 2-req/0.35s 429 limit.

### Mode: `actual_local_http_relay` (Through Local `TAMSRelayServer`, `n=10`/policy)

| Scenario | Policy | Upload (s) mean ± CI95½ | Verified DL (s) mean | RTT (s) mean ± CI95½ | Goodput (Mbps) | Lat p50 / p95 (ms) | Retries / Overhead | 429 count |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `small_symmetric` | `single_route` | `0.2187 ± 0.0089` | `0.2419` | `0.4605 ± 0.0118` | `7.21` | `55.7 / 60.5` | `0.0 / 0.0%` | `0.0` |
| `small_symmetric` | `rr` | `0.1298 ± 0.0054` | `0.1616` | `0.2914 ± 0.0139` | `12.15` | `90.2 / 102.9` | `0.0 / 0.0%` | `0.0` |
| `small_symmetric` | `tams` | `0.1299 ± 0.0056` | `0.1501` | `0.2800 ± 0.0068` | `12.14` | `88.3 / 98.9` | `0.0 / 0.0%` | `0.0` |
| `medium_asymmetric` | `single_route` | `0.6378 ± 0.0205` | `0.7105` | `1.3483 ± 0.0374` | `9.88` | `39.0 / 46.4` | `0.0 / 0.0%` | `0.0` |
| `medium_asymmetric` | `rr` | `0.5711 ± 0.0470` | `0.6264` | `1.1975 ± 0.0523` | `11.12` | `130.7 / 171.1` | `0.0 / 0.0%` | `0.0` |
| `medium_asymmetric` | `tams` | `0.4652 ± 0.0225` | `0.5191` | `0.9843 ± 0.0473` | `13.58` | `59.9 / 165.6` | `0.0 / 0.0%` | `0.0` |
| `large_asymmetric` | `single_route` | `1.4161 ± 0.1452` | `1.5851` | `3.0012 ± 0.3054` | `18.03` | `43.4 / 49.6` | `0.0 / 0.0%` | `0.0` |
| `large_asymmetric` | `rr` | `1.1984 ± 0.0713` | `1.4172` | `2.6156 ± 0.2128` | `21.11` | `155.4 / 189.4` | `0.0 / 0.0%` | `0.0` |
| `large_asymmetric` | `tams` | `0.7844 ± 0.1226` | `0.9712` | `1.7556 ± 0.2629` | `33.08` | `56.8 / 182.5` | `0.0 / 0.0%` | `0.0` |
| `constrained_failing` | `single_route` | `0.6996 ± 0.0204` | `0.7647` | `1.4643 ± 0.0187` | `9.01` | `45.1 / 51.4` | `0.0 / 0.0%` | `0.0` |
| `constrained_failing` | `rr` | `0.5638 ± 0.0082` | `0.4854` | `1.0492 ± 0.0108` | `11.16` | `82.3 / 112.0` | `6.4 / 53.33%` | `0.0` |
| `constrained_failing` | `tams` | `0.4055 ± 0.0146` | `0.5004` | `0.9060 ± 0.0220` | `15.55` | `62.2 / 108.8` | `1.0 / 8.33%` | `0.0` |

Paired `actual_local_http_relay` verdicts:
- `small_symmetric`: Upload `-0.11%` vs RR (4W/2T/4L, **tie**), RTT `+3.89%` vs RR (8W/1T/1L, **better**, marginal), RTT `+39.19%` vs `single_route`.
- `medium_asymmetric`: Upload `+18.54%` vs RR (10W/0T/0L, **better**), RTT `+17.80%` vs RR, RTT `+27.00%` vs `single_route`.
- `large_asymmetric`: Upload `+34.55%` vs RR (10W/0T/0L, **better**), RTT `+32.88%` vs RR, RTT `+41.51%` vs `single_route`.
- `constrained_failing`: Upload `+28.07%` vs RR (10W/0T/0L, **better**), RTT `+13.65%` vs RR, RTT `+38.13%` vs `single_route`. Mean `recovery_time_s`: RR `0.0315s`, TAMS `0.0281s`.

**Mode: `live WAN`:** `UNRUN / PENDING AUTHORIZATION`.

---

## Part 2 — Shared Bottlenecks & Relay Failure Results

### Mode: `simulated` (`6 MiB`, `24×256 KiB`, `n=10`/policy, deterministic `std=0.0`, seed `7200`)

| Scenario | Policy | Completion (s) | Goodput (Mbps) | Retries | First ok after disruption (s) | Shared failure? | Route byte distribution (`r2` / `d1` / `d2`) |
|---|---|---:|---:|---:|---:|---|---|
| `independent_routes` | `rr` | `1.1540` | `43.62` | `0` | N/A | `False` | `2.10 MB / 2.10 MB / 2.10 MB` |
| `independent_routes` | `tams` | `0.9343` | `53.87` | `0` | N/A | `False` | `4.19 MB / 1.31 MB / 0.79 MB` |
| `shared_client_uplink` (`4.0 MB/s`) | `rr` | `1.6482` | `30.54` | `0` | N/A | `False` | `2.10 MB / 2.10 MB / 2.10 MB` |
| `shared_client_uplink` (`4.0 MB/s`) | `tams` | `1.5961` | `31.53` | `0` | N/A | `False` | `4.46 MB / 1.31 MB / 0.52 MB` |
| `shared_relay` (`4.0 MB/s`) | `rr` | `1.6482` | `30.54` | `0` | N/A | `False` | `2.10 MB / 2.10 MB / 2.10 MB` |
| `shared_relay` (`4.0 MB/s`) | `tams` | `1.5961` | `31.53` | `0` | N/A | `False` | `4.46 MB / 1.31 MB / 0.52 MB` |
| `relay_slowdown` (`[0.6s, 2.0s]`) | `rr` | `2.8411` | `17.72` | `0` | `0.8122` | `False` | `2.10 MB / 2.10 MB / 2.10 MB` |
| `relay_slowdown` (`[0.6s, 2.0s]`) | `tams` | `2.7929` | `18.02` | `0` | `0.8122` | `False` | `4.19 MB / 1.05 MB / 1.05 MB` |
| `single_upstream_outage` | `rr` | `3.3044` | `15.23` | `19` | `0.6318` | `False` | `2.10 MB / 2.10 MB / 2.10 MB` |
| `single_upstream_outage` | `tams` | `1.6564` | `30.39` | `1` | `0.6881` | `False` | `4.98 MB / 0.26 MB / 1.05 MB` |
| `complete_relay_outage_all_relayed` | `rr` | `3.0844` | `16.32` | `18` | `2.0429` | **`True`** | `2.10 MB / 2.10 MB / 2.10 MB` |
| `complete_relay_outage_all_relayed` | `tams` | `3.8777` | `12.98` | `11` | `2.4429` | **`True`** | `2.62 MB / 2.62 MB / 1.05 MB` |
| `complete_relay_outage_with_direct_fallback` | `rr` | `2.5796` | `19.51` | `18` | `2.0254` | `False` | `2.10 MB / 2.10 MB / 2.10 MB` |
| `complete_relay_outage_with_direct_fallback` | `tams` | `1.4252` | `35.32` | `4` | `0.6293` | `False` | `4.98 MB / 0.79 MB / 0.52 MB` |

*Notable honest loss:* In `complete_relay_outage_all_relayed`, **RR finishes faster (`3.0844s` vs TAMS `3.8777s`)** because TAMS places all shared-relay routes into cooldown backoff after outage errors and probes slightly after the outage lifts at `1.8s`, though TAMS cuts retries from `18` to `11`. Both detect the shared relay failure (`shared_failure_detected=True`).

### Mode: `actual_local_http` (`768 KiB`, `20.0 Mbps` Shared Relay Cap via `SharedCapacityRelayAdapter`)

| Case | Upload (s) | Aggregate goodput (Mbps) | Retries | Relay outage hits | Shared failure? | SHA-256 verified | Per-route useful bytes |
|---|---:|---:|---:|---:|---|---|---|
| `shared_relay_cap` | `0.5089` | `12.362` | `0` | `0` | `False` | `True` | `r2=393216, d2=262144, d1=131072` |
| `relay_slowdown` | `0.6891` | `9.129` | `0` | `0` | `False` | `True` | `r2=327680, d2=262144, d1=196608` |
| `single_upstream_outage` | `0.4649` | `13.532` | `5` | `0` | `False` | `True` | `r2=786432` |
| `all_relayed_outage` | `1.0125` | `6.214` | `7` | `7` | **`True`** | `True` | `r2=327680, d1=262144, d2=196608` |
| `hybrid_direct_fallback` | `0.2743` | `22.935` | `0` | `4` | `False` | `True` | `r2=655360, d2=65536, d1=65536` |

---

## Part 3 — Adaptive Download Scheduling Results

`schedule_download_multipath()` now supports `selection_strategy="adaptive"` (default) and `"reference_order"` (legacy baseline), reusing `CompletionTimePool` (`include_routes`, `exclude_providers`) with bounded `max_total_attempts_per_chunk=6`, `Retry-After` honoring per quota scope, and full SHA-256 + resume preservation.

### Mode: `actual_local_http` (`n=10` paired, seed `7300`)

| Scenario | `reference_order` (s) mean ± CI95½ | `adaptive` (s) mean ± CI95½ | Gain | Paired verdict (`t_stat`) | Retries (ref → adapt) |
|---|---:|---:|---:|---|---:|
| `slow_primary_replica` | `1.2981 ± 0.0468` | `0.4619 ± 0.0464` | **`+64.42%`** | `better` (10W/0T/0L, `t=313.43`, sig.) | `0.0 → 0.0` |
| `outage_primary_replica` | `0.8305 ± 0.0042` | `0.3750 ± 0.0220` | **`+54.85%`** | `better` (10W/0T/0L, `t=48.67`, sig.) | `3.8 → 2.0` |

Deterministic unit tests (`tests/test_adaptive_download_scheduling.py`) additionally verify: HTTP 429 skipping to a healthy alternate without sleeping, timeout/missing/corrupt replica failover, bounded failure reporting with no eligible alternate, mixed single-reference + replicated chunks, and resume skipping already-valid local chunks.

---

## Part 4 — Failure-Domain-Aware Replication & Cost

Policy guarantee (`replication_policy="provider_diverse"`, `R >= 2`): every chunk is placed on at least `R` distinct **storage providers** so the file remains reconstructable with any single participating provider unavailable. **Storage domains** (distinct `provider`) are tracked separately from **access-path domains** (`direct:<provider>` vs `relay:<url>`), surfacing `shared_relay_risk=True` when distinct providers share one relay.

End-to-end wiring completed across `src/tams/replication.py`, `src/tams/multipath_scheduler.py`, `src/tams/transfer_planner.py`, `src/tams/batch_queue.py` (with non-destructive `replication_policy` column migration), `src/tams/ui_service.py` (`/api/plan`, `/api/start`, `/api/batch/enqueue`, `/api/resume`, and read-only `diversity` in library items), and `src/tams/ui_static.html` (`#replicationPolicy` selector bound to planner + upload submission).

### Mode: `actual_local_http` (`768 KiB`, `12×64 KiB`, `n=10` paired, seed `7400`)

| Policy | Upload (s) mean ± CI95½ | Wire bytes sent | Requests | Survives any single provider outage |
|---|---:|---:|---:|---|
| `default` (`R=1`) | `0.3035 ± 0.0115` | `786,432` | `12` | `False` |
| `provider_diverse` (`R=2`) | `0.6497 ± 0.0100` (**`+114.07%`**) | `1,572,864` (**`2.0×`**) | `24` (**`2.0×`**) | **`True`** (10/10) |

---

## Answers to the Four Required Questions

1. **When does the current TAMS scheduler beat RR and a single route?**
   - On **asymmetric** and **constrained/failing** route sets in both direct and relayed local HTTP (`n=10` paired, all statistically significant): TAMS beats RR in upload time by **`+34.87%` to `+47.52%` (direct)** and **`+18.54%` to `+34.55%` (relay)**, and beats the pre-selected fastest single route (`r2:tams-r2-1`) in RTT by **`+16.90%` to `+38.39%` (direct)** and **`+27.00%` to `+41.51%` (relay)**.
   - On **symmetric small files** (`small_symmetric`, `192 KiB`), TAMS **ties RR** on upload time (`+0.57%` direct, `-0.11%` relay; not significant) while still beating `single_route` RTT by `+37.53%` (direct) / `+39.19%` (relay).
   - Under a **complete all-relayed outage** (simulated), TAMS **loses on completion time** (`3.8777s` vs RR `3.0844s`) because of cooldown backoff, though it cuts retries from `18` to `11`.

2. **How much of that gain survives a shared uplink or relay?**
   - In simulation, adding a **`4.0 MB/s` shared client uplink or shared relay** cuts TAMS's advantage over RR from **`+23.5%` goodput (`53.87` vs `43.62 Mbps`)** on independent routes down to **`+3.2%` (`31.53` vs `30.54 Mbps`)**, because aggregate throughput is capped by the shared bottleneck regardless of scheduling policy.
   - Real loopback HTTP confirms the cap: `shared_relay_cap` (`20.0 Mbps`) settles at `12.362 Mbps`, dropping to `9.129 Mbps` during slowdown and `6.214 Mbps` during `all_relayed_outage` (`shared_failure_detected=True`). Adding a **direct fallback route** (`hybrid_direct_fallback`) restores **`22.935 Mbps`** aggregate goodput and avoids a shared failure (`0` retries, `655,360 B` shifted to direct `r2:tams-r2-1`).
   - Adding relay hops in Part 1 also narrows TAMS's upload gain over RR from `+34.87% → +18.54%` (`medium_asymmetric`), `+45.79% → +34.55%` (`large_asymmetric`), and `+47.52% → +28.07%` (`constrained_failing`).

3. **Does adaptive replica choice improve verified download time under faults?**
   - **Yes.** Under real loopback HTTP (`n=10` paired, seed `7300`), `adaptive` reduces verified download time by **`+64.42%`** (`1.2981s → 0.4619s`, 10/0/0 wins) when the primary replica is slow, and by **`+54.85%`** (`0.8305s → 0.3750s`, 10/0/0 wins, retries `3.8 → 2.0`) when the primary replica is in outage. All outputs remain SHA-256 verified.

4. **Which outages can the new placement policy tolerate, and what does that protection cost?**
   - `provider_diverse` (`R=2`) tolerates **any single storage-provider outage** (e.g., all Discord aliases down, or R2 down) as long as a valid copy remains accessible on the surviving provider. Two aliases on the same provider are rejected before upload and do **not** satisfy diversity; legacy single-copy manifests remain readable with honest diversity reporting.
   - It does **not** eliminate a **shared-relay access-path outage** when both distinct providers are reached through the same relay — that risk is explicitly reported (`shared_relay_risk=True`).
   - **Measured cost (`n=10`, `768 KiB`):** **`2.0×` wire bytes sent**, **`2.0×` upload requests**, and **`+114.07%` upload time** (`0.3035s → 0.6497s`).

---

## Verification Matrix & Hygiene

| Check | Status | Actual result |
|---|---|---|
| Part 1 baseline E2E benchmark (`direct` + `relay`, `n=10`) | **PASS** | `240/240` verified trials, `0` failures, seed `7100` |
| Part 2 bottleneck & relay-failure sim + local HTTP | **PASS** | `14` sim summaries + `5/5` local HTTP cases SHA-256 verified |
| Part 3 adaptive download comparison (`n=10`) | **PASS** | `+64.42%` (slow primary), `+54.85%` (outage primary), all verified |
| Part 4 failure-domain replication cost (`n=10`) | **PASS** | `2.0×` wire bytes/requests, `+114.07%` time, `10/10` survive single provider outage |
| Regression fix (`CompletionRouteState.supports_size` missing `.capabilities`) | **PASS** | Fixed `AttributeError` on `_FlakyTimeoutAdapter` in `test_relay_architecture` |
| Focused networking & relay test suites (8 modules) | **PASS** | `Ran 36 tests in 30.923s — OK` |
| Full repository test suite | **PASS** | `Ran 247 tests in 110.359s — OK (skipped=5)` (5 frozen-exe skips) |
| Secret, personal-path, & raw-content hygiene scan | **PASS** | Scanned `13` code files + `9` output files: `0` secret hits, `0` personal paths |
| Frozen `TAMS.exe` tests (`test_windows_exe_packaging`) | **SKIPPED** | Requires `TAMS_EXE_CANDIDATE` (not rebuilt; `dist/` untouched) |
| Live WAN / deployed Cloudflare Worker traffic | **UNRUN / PENDING AUTHORIZATION** | Explicitly excluded pending user authorization |

---

## Files Added / Modified

- **Added:** `src/tams/e2e_benchmark.py`, `src/tams/shared_bottleneck_eval.py`, `src/tams/replication.py`, `spikes/run_networking_benchmarks.py`, `tests/test_shared_bottlenecks.py`, `tests/test_adaptive_download_scheduling.py`, `tests/test_failure_domain_replication.py`, `docs/networking_improvements_report.md`, and `networking-eval-output/*` (9 CSV/JSON artifacts).
- **Modified:** `src/tams/completion_scheduler.py` (`include_routes`, `exclude_providers`, safe `supports_size()`), `src/tams/multipath_scheduler.py` (adaptive download selection + `provider_diverse` upload placement), `src/tams/network_sim.py` (shared uplink/relay bottleneck & outage modeling), `src/tams/transfer_planner.py` (coverage evaluation), `src/tams/batch_queue.py` (`replication_policy` column migration & persistence), `src/tams/ui_service.py` (relay failure-domain status, `replication_policy` plumbing, library diversity), and `src/tams/ui_static.html` (`#replicationPolicy` selector wired to planner and upload requests).
