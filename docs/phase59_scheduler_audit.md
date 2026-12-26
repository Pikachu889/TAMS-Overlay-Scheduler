# Phase 59 — Scheduler Audit and Baseline

**Mode note:** All numbers below are explicitly labeled `simulated` (offline mock / deterministic simulator) or `live` (previously recorded team runs). Zero credentials, tokens, webhook URLs, or S3 keys appear in this document.

## 1. Repository & Adapter State Verified

- **Completed baseline:** Phases **0–58** are complete and recorded in `TAMS_CONTINUATION_ROADMAP.md` (132 unit tests passing before Phase 59). Standalone desktop packaging remains the unnumbered final release milestone.
- **Concrete adapters present under `src/tams/adapters/`:**
  - `discord_adapter.py` (`DiscordWebhookAdapter`) — reports `X-RateLimit-*` / `Retry-After` headers; provisional 8 MiB chunk cap.
  - `telegram_adapter.py` (`TelegramBotAdapter`) — reports `retry_after` with `RateLimitScope.GLOBAL` on 429s; provisional 15 MiB chunk cap.
  - `r2_s3_adapter.py` (`CloudflareR2Adapter`) — S3-compatible SigV4 object storage; omits quota headers; 16 MiB default cap.
  - `LocalMockAdapter` (in `src/tams/ui_service.py`) — offline simulator adapter for tests and local demos.
- **SeaweedFS status:** Not yet implemented as a concrete adapter in `src/tams/adapters/`. Future SeaweedFS integration should implement the existing provider-neutral `StorageProviderAdapter` contract (`src/tams/contracts.py`).
- **Preserved benchmark policy:** Added `"tams_original"` to `SchedulerPolicy` in `src/tams/multipath_scheduler.py` (`Literal["tams", "tams_original", "rr"]`). Both `"tams"` and `"tams_original"` currently route through the exact existing Phase 5 token-bucket `MultipathPool.acquire_route()` path so Phases 60–62 can compare new algorithms directly against both `"rr"` and `"tams_original"`.

## 2. Current Scheduler Architecture & Algorithms

### 2.1 Legacy Single-Provider Webhook Schedulers (Phases 1–4)
- **Static Round-Robin (`src/tams/baseline_rr.py`, `run_baseline_rr`):**
  - Maps each chunk statically via `endpoints[chunk_id % len(endpoints)]`.
  - Ignores `X-RateLimit-*` headers. On HTTP 429, the worker retains its chunk and sleeps for `retry_after` (or `default_retry_delay = 1.0s`), reproducing Head-of-Line (HoL) blocking.
  - On status `0` or `>= 500`, uses linear backoff `min(default_retry_delay * attempt, 5.0)`.
- **Original Token-Aware Webhook Scheduler (`src/tams/tams_scheduler.py`, `run_tams`):**
  - Uses `DispatchDeque` (front-of-queue requeuing on 429) and `EndpointPool` guarded by an event-loop `asyncio.Lock`.
  - Ranks `eligible_known` endpoints by `max(remaining_tokens, -in_flight, -index)`, strictly ahead of `eligible_unknown` endpoints (`min(in_flight, index)`).
  - Logs per-request events to SQLite via `src/tams/telemetry.py` (`TelemetryLogger`).

### 2.2 Production Multi-Provider Scheduler (Phase 5+, `src/tams/multipath_scheduler.py`)
- **Upload (`schedule_upload_multipath`):**
  - Supports `policy` in `{"tams", "tams_original", "rr"}` (raises `ValueError` for unknown names).
  - Uses `_WorkDeque` (asyncio `deque` + `Condition` with front-of-queue requeue) and `MultipathPool`.
  - **Selection rule for `tams` / `tams_original`:**
    1. Filter routes: `not disabled`, `supports_size(size_bytes)`, not in `exclude_routes | reserved_routes_by_chunk[chunk_id]`.
    2. Refresh `remaining_tokens = limit` when `now >= reset_at_mono` and route is no longer dormant; skip routes with `now < max(dormant_until_mono, provider_dormant_until[provider])`.
    3. Probe `unprobed` headerless routes (`successes == 0 and in_flight == 0`) first via `min(errors, index)`.
    4. Otherwise pick from `eligible_known` via `max(remaining_tokens, -in_flight, -errors, -successes, -index)`.
    5. Otherwise pick from `eligible_unknown` via `min(in_flight, successes, errors, index)`.
    6. If none eligible, sleep `max(0.01, next_wake - now)`.
  - **Selection rule for `rr`:**
    - `capable[chunk_id % len(capable)]`; on 429, sleeps `retry_after` (or `default_retry_delay`) and requeues front.
- **Concurrency Controls:**
  - Global workers clamped by `clamp_workers(num_workers, hard_max=MAX_GLOBAL_WORKERS)` (`MAX_GLOBAL_WORKERS = 16`).
  - Per-provider `asyncio.Semaphore(MAX_PER_PROVIDER_WORKERS)` (`MAX_PER_PROVIDER_WORKERS = 6`).
  - Duplicate upload protection per chunk via `reserved_routes_by_chunk` and manifest `remote_refs` deduplication.
- **Retry & Error Handling:**
  - `max_attempts_per_chunk = 20`, `default_retry_delay = 0.5s`, `transient_backoff_s = 0.15s`.
  - `_is_retryable_failure()` retries 429s plus `TIMEOUT`, `NETWORK_ERROR`, `SERVER_ERROR`, `BAD_RESPONSE`, and `AUTH_ERROR` (excluding the failed route after `AUTH_ERROR`).
  - Non-429 terminal errors (`AUTH_ERROR`, `PAYLOAD_TOO_LARGE`, `UNSUPPORTED`) set `state.disabled = True`.
  - `src/tams/adapters/retry.py` provides `RetryPolicy` (`max_attempts=4`, `default_delay_s=1.0`, `max_delay_s=30.0`, `backoff_factor=2.0`) honoring `retry_after`, though `multipath_scheduler.py` manages its own retry loop.
- **Download (`schedule_download_multipath`):**
  - Verifies existing local chunks by SHA-256 before skipping.
  - Iterates `rec.remote_refs` sequentially per chunk with failure classification (`missing_object`, `checksum_mismatch`, `transport_failure`, `auth_error`, `provider_error`) and atomic temp-file replacement.

### 2.3 Telemetry Surface
- `src/tams/telemetry.py` (`TelemetryLogger`): SQLite table `request_events` + CSV export with 15 columns (`run_id`, `scheduler`, `chunk_id`, `endpoint_id`, `status_code`, `bytes_sent`, `dispatch_time`, `completion_time`, `latency_ms`, `retry_after`, `ratelimit_limit`, `ratelimit_remaining`, `ratelimit_reset_after`, `reroute_latency_ms`, `error`). Used by `run_experiment.py` (legacy schedulers only).
- `src/tams/multipath_scheduler.py` (`MultipathRunSummary`): aggregate metrics only (`completed_chunks`, `total_attempts`, `rate_limited_attempts`, `failed_attempts`, `rerouted_chunks`, separate `bytes_uploaded`/`bytes_downloaded`/`bytes_verified`, `elapsed_seconds`, `goodput_mbps`, `penalty_rate_pct`, `per_destination_chunks`, `per_provider_chunks`).

## 3. Documented Algorithmic & Telemetry Limitations

1. **No completion-time prediction model:** `RouteHealth` tracks token counts and coarse counters only. It does not estimate request latency (`L_i`), throughput (`B_i`), queued in-flight work (`Q_i`), or remaining mandatory wait (`W_i`).
2. **Headerless-provider starvation:** Once a headerless route completes a single chunk (`successes > 0`), `eligible_known` strictly outranks `eligible_unknown`. In the saved Phase 8 live 12 MiB dual-provider run, Discord received 22/24 chunks while faster headerless R2 received only 2/24 chunks.
3. **No EMA smoothing or reliability scoring:** Sudden slowdowns, jitter, or repeated transient failures are not smoothed via exponential moving averages or penalized via a bounded failure ratio `F_i`.
4. **No stale-route exploration:** Once a route becomes slower or headerless, it is never periodically re-probed to discover recovery or improved speed.
5. **Coarse recovery & retry coupling:** After cooldown expiration, routes return abruptly to full priority with no gradual restoration ramp. `AUTH_ERROR` permanently disables a route inside a transfer, and `BAD_RESPONSE` is retried indiscriminately inside `_is_retryable_failure()` (inconsistent with `adapters/retry.py`).
6. **Concurrent token-race under homogeneous limits:** In the saved Phase 4 live 10-run Discord test, `tams` experienced a `0.965%` penalty rate vs `0.0%` for `baseline_rr` (`9.51` vs `9.57 Mbps`, essentially tied) when all routes had identical capacity.
7. **Poor completion-time estimate accuracy:** Saved Phase 23 simulated runs recorded `32.96%` to `45.82%` mean estimate error for TAMS.
8. **Multipath telemetry gaps:** `schedule_upload_multipath()` does not record per-request latency, per-route bytes transferred, queue wait time, worker idle time, recovery duration, or scheduler decision overhead.

## 4. Existing Tests & Experimental Gaps

### 4.1 Existing Test Coverage
- `tests/test_multipath_scheduler.py`: multi-provider striping, global/per-destination 429 cooldowns, `AUTH_ERROR` failover, download failover, and SHA-256 verification.
- `tests/test_phase12_analysis.py`: repeatability, `simulated` labeling, uncertainty fields, and global cooldown enforcement (3 repeats, 4 scenarios).
- `tests/test_phase23_experiments.py`: outcome classification (`tams_win` / `tie` / `rr_win` at +/-5%) and metric keys (3 repeats, 4 scenarios).
- `tests/test_adapters.py` & `tests/test_r2_collision_fix.py`: retry policy, crash-resume skipping, and R2 key isolation.

### 4.2 Gaps to Address in Phases 60–65
1. **Simulation fidelity:** Existing `phase12` and `phase23` simulators sleep independently per coroutine (`asyncio.sleep(delay)`), giving every concurrent request uncontended full route bandwidth instead of modeling shared route bandwidth and queueing delay.
2. **Scenario breadth & sample size:** Current suites cover 4 scenarios with `n = 3` repeats. Phase 63 requires 10 scenarios (equal speeds, 1 fast + 2 slow, sudden slowdown, variable latency, temporary outage, rate-limit responses, route recovery, different chunk sizes, multiple concurrent files, large transfers) with `n >= 10` repetitions per scenario and deterministic independent network traces.
3. **Ablation ladder missing:** Existing scripts compare only `rr` vs `tams_original`; Phase 64 must compare `rr`, `tams_original`, completion-time (`E_i`), `E_i + EMA`, `EMA + reliability`, and full adaptive TAMS.
4. **Statistical rigor & metrics missing:** Need P50/P95 completion times, confidence intervals, paired comparisons, explicit zero-denominator handling for `G_T` and `G_B`, scheduling overhead, recovery time, per-route bytes, and sensitivity sweeps (`alpha`, `lambda`, exploration probability, chunk size, concurrency).
5. **No live alternating-order harness:** Live comparisons should alternate scheduler order (`RR -> TAMS`, `TAMS -> RR`) to control for time-varying network effects.

## 5. Reproducible Baseline Commands & Measured Results

### 5.1 Baseline Commands (Offline / Zero Secrets)
```powershell
.\.venv\Scripts\python.exe run_experiment.py --runs 3 --payload-mb 1 --chunk-kb 128 --workers 3 --output-dir tmp\phase59_baseline
.\.venv\Scripts\python.exe -m unittest tests.test_multipath_scheduler tests.test_phase12_analysis tests.test_phase23_experiments tests.test_phase59_baseline_audit -v
```

### 5.2 Measured Baseline Summary

| Source | Mode | Workload | Policy | n | Mean Time (s) | Goodput (Mbps) | 429 / Penalty | Notes |
|---|---|---|---|---:|---:|---:|---:|---|
| Phase 59 fresh `run_experiment.py` | `simulated` | 1 MiB, 128 KiB chunks, 3 endpoints, 3 workers (no sleep) | `baseline_rr` | 3 | 0.0033 | 2488.25 | 0 / 0.0% | Overhead sanity baseline (0.003–0.004s) |
| Phase 59 fresh `run_experiment.py` | `simulated` | 1 MiB, 128 KiB chunks, 3 endpoints, 3 workers (no sleep) | `tams` | 3 | 0.0033 | 2372.62 | 0 / 0.0% | Overhead sanity baseline (0.003–0.004s) |
| Saved `phase12-output` | `simulated` | `balanced_no_429` (1 MiB, 6 routes) | `rr` / `tams` | 3 | 0.2881 / 0.3894 | 48.85 / 37.84 | 0 / 0 | RR faster when no throttling & small `n=3` |
| Saved `phase12-output` | `simulated` | `asymmetric_per_dest_429` | `rr` / `tams` | 3 | 0.7080 / 0.3337 | 15.78 / 45.87 | 3.0 / 1.0 | TAMS avoids throttled dest |
| Saved `phase12-output` | `simulated` | `provider_global_cooldown` | `rr` / `tams` | 3 | 0.5589 / 0.3710 | 19.84 / 42.34 | 3.0 / 1.0 | TAMS enforces shared cooldown |
| Saved `phase12-output` | `simulated` | `mixed_caps_and_headerless_r2` | `rr` / `tams` | 3 | 0.4119 / 0.3556 | 35.68 / 41.78 | 0 / 0 | Small sample; independent sleep model |
| Saved `phase23-output` | `simulated` | `balanced_routes` | `rr` / `tams` | 3 | 0.1884 / 0.1989 | — | 0 / 0 | Verdict: `tie` (est err 45.82%) |
| Saved `phase23-output` | `simulated` | `unequal_latency` (120 vs 12 ms) | `rr` / `tams` | 3 | 0.3068 / 0.2212 | — | 0 / 0 | Verdict: `tams_win` (est err 32.96%) |
| Saved `phase23-output` | `simulated` | `variable_throughput` (8–65 ms) | `rr` / `tams` | 3 | 0.2507 / 0.2471 | — | 0 / 0 | Verdict: `tie` (est err 33.76%) |
| Saved `phase23-output` | `simulated` | `shared_provider_limits` | `rr` / `tams` | 3 | 0.3890 / 0.1863 | — | 3 / 1 retries | Verdict: `tams_win` (est err 43.03%) |
| Saved Phase 4 reference | `live` | Homogeneous Discord (10 runs) | `baseline_rr` / `tams` | 10 | 21.97 / 22.11 | 9.57 / 9.51 | 0.0% / 0.97% | Near-tie; TAMS had small 429 race |
| Saved Phase 8 reference | `live` | `live_headline_12mib_resume` (Discord+R2) | `tams` | 1 | 17.166 | 12.21 | 0 / 0 | 22/24 Discord, 2/24 R2 (starvation bias) |
