# Phase 65 — TAMS Computer Networks Final Report

**Project:** TAMS (Token-Aware Multipath Scheduling) — Application-Layer Multipath File Transfer Prototype  
**Team:** Abdul Rafay (CMS 556064) and Ahmed Ibrahim (CMS 577476)  
**Track Completed:** Scheduling Research Track (Phases 59–65) on top of completed desktop/core Phases 0–58  
**Standalone Packaging:** Unnumbered final release milestone (`dist/` artifacts kept separate and untouched)

> **Mode Separation & Secrets Hygiene Notice**  
> This report strictly separates **`simulated`** measurements (deterministic shared-bandwidth discrete-event simulator, `n = 10` paired repetitions, reproducible seeds) from **`live`** measurements (previously executed team test runs). No new live benchmark traffic was generated in Phase 65. Zero credentials, webhook URLs, S3 keys, or raw file contents appear in this document, the exported datasets, or the charts.

---

## 1. Executive Summary

TAMS slices arbitrary files into indexed binary chunks, persists an authoritative crash-safe local manifest with per-chunk and whole-file SHA-256 digests, and distributes chunks across heterogeneous authorized destinations (**Discord**, **Cloudflare R2**, **Telegram**, and modeled **SeaweedFS** routes).

In the **simulated** 10-scenario evaluation (`mode="simulated"`, `n = 10` paired repetitions per scenario, **100% SHA-256 integrity verified** across all 600 ablation runs and 340 tuning runs):

- **`tams_adaptive` vs. Static Round-Robin (`rr`):** **8 wins, 2 ties, 0 losses**. On asymmetric, throttled, mixed-chunk, concurrent-file, and 128 MiB scale-out workloads, completion-time improvement $G_T$ ranges from **+8.78% to +72.04%** and useful goodput improvement $G_B$ ranges from **+9.62% to +257.64%**. On homogeneous `equal_speeds` (`0.00%`) and symmetric-jitter `variable_latency` (`-0.20%` $G_T$, `-0.24%` $G_B$), `tams_adaptive` ties `rr`.
- **Fixing Headerless-Provider Starvation (`tams_original` → `tams_adaptive`):** In `large_transfers` (128 MiB across Discord, headerless R2, and headerless SeaweedFS), `tams_original` starves headerless routes after their first chunk, sending **110.00 MiB / 128 MiB** through rate-limited `discord:tams-test-1` (`57.782 s`, `18.58 Mbps`, **$G_T = -157.50\%$** vs. `rr`). `tams_adaptive` shifts **86.00 MiB** to R2 and **36.00 MiB** to SeaweedFS, finishing in **`9.133 s` (`117.56 Mbps`, $G_T = +59.30\%$ vs. `rr`)**.
- **Honest Tradeoffs vs. `tams_original`:** On three step-change/outage scenarios (`sudden_slowdown`, `temporary_outage`, `route_recovery`), `tams_adaptive` still beats `rr` (**+29.27%**, **+8.78%**, **+13.93%** $G_T$) but trails `tams_original` (`5.960 s` vs. `3.246 s`, `3.185 s` vs. `3.084 s`, `3.684 s` vs. `3.071 s`). Two factors explain this honestly: (1) `tams_original`'s headerless-R2 avoidance accidentally keeps R2 lightly loaded before R2 degrades, and (2) EMA smoothing ($\alpha = 0.25$) reacts more gradually than instantaneous observations during abrupt step drops.
- **Saved `live` Reference Runs (strictly separate from simulation):** Previously executed Phase 4 10-run homogeneous Discord tests showed a near-tie (`rr`: `21.97 s`, `9.57 Mbps`, `0.0%` penalty vs. `tams_original`: `22.11 s`, `9.51 Mbps`, `0.97%` penalty). The saved Phase 8 12 MiB dual-provider Discord + R2 interrupted/resumed run (`17.166 s`, `12.21 Mbps`, 0 HTTP 429s, whole-file SHA-256 verified) routed **22/24 chunks** to Discord and **2/24** to R2, empirically confirming headerless-provider starvation under `tams_original`.

---

## 2. Algorithm Design and Mathematical Formulation

Implementation files: [completion_scheduler.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/completion_scheduler.py) and [multipath_scheduler.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/multipath_scheduler.py).

### 2.1 Predicted Completion-Time Model

For each eligible route $i$ and next chunk of size $C$ bytes, `compute_completion_time()` estimates completion time:

$$
E_i = L_i + \frac{C}{\max(B_i, \epsilon)} + Q_i + W_i
$$

where:
- $L_i$ is estimated per-request fixed latency (seconds, handshake/RTT/API overhead).
- $B_i$ is estimated effective route throughput (bytes/second), floored by $\epsilon$ to prevent division by zero.
- $Q_i$ is predicted queued/in-flight work ahead of the new request (seconds).
- $W_i$ is remaining mandatory cooldown or rate-limit wait time (seconds, from `Retry-After` / `retry_after` or backoff).

The scheduler selects the eligible route minimizing the risk-adjusted score $R_i$ (Section 2.4).

### 2.2 Zero Double-Counting Decomposition

A common flaw in transfer predictors is counting fixed RTT inside both $L_i$ and $B_i$, or counting mandatory cooldown $W_i$ inside both $Q_i$ and $W_i$. TAMS prevents both in `decompose_transfer_observation()`:

- **Two distinct chunk sizes observed:** solves the linear model $D = L_i + C / B_i$ from two observations to separate $L_i$ and $B_i$ cleanly without double-counting latency inside throughput.
- **Single chunk size observed:** enforces exact conservation $L_i + C / B_i = D$ against the prior latency estimate.
- **Net queued work:** subtracts any overlapping mandatory wait window before adding queued time:

$$
Q_i = \max\!\bigl(0,\; Q_{i,\text{raw}} - W_i\bigr)
$$

In-flight bytes and concurrent request counts are tracked atomically per route under `CompletionTimePool` so parallel workers immediately see work already dispatched.

### 2.3 Exponential Moving Average (EMA) Smoothing

When enabled (`tams_ema`, `tams_reliability`, `tams_adaptive`), route latency and throughput observations update smoothly via:

$$
\hat{x}_{i,t} = \alpha\, x_{i,t} + (1 - \alpha)\, \hat{x}_{i,t-1}
$$

with default $\alpha = 0.25$ (selected from the disjoint tuning set; see Section 7.3). Cold-start routes receive peer/default priors and are probed before normal exploitation; stale observations decay over time so old measurements do not freeze routing indefinitely.

### 2.4 Reliability Scoring, Exploration, and Failure Recovery

To penalize flaky or repeatedly failing routes without discarding them permanently:

$$
R_i = E_i \cdot (1 + \lambda\, F_i)
$$

where $\lambda = 1.5$ (default) and $F_i \in [0, 1]$ is the bounded EMA failure ratio (`failure_rate_ema`).

Additional resilience mechanisms implemented in Phases 61–62:
- **Eligible-only stale exploration:** with probability $p = 0.05$ (deterministic seeded RNG in tests/simulations), an eligible route that has gone stale is selected to re-measure current speed and detect recovery.
- **Failure classification (`classify_failure()`):** separates `none`, `temporary` (HTTP 429, timeout, transient transport/5xx), `permanent_route` (auth/capability refusal on that route), and `permanent_payload` (oversized/unaccepted payload).
- **Bounded exponential backoff:** transient errors honor provider `Retry-After` / `retry_after` delays and apply bounded backoff (`backoff_factor = 2.0`, `max_backoff_s = 30.0`).
- **Gradual post-cooldown restoration:** recovering routes start capped at `recovery_max_in_flight = 1` and return to full concurrency only after `recovery_ramp_successes = 2` clean completions.
- **Exception-safe cleanup & integrity:** adapter exceptions always release in-flight counters via `abort_in_flight()`; duplicate chunk commits are blocked under the manifest lock; files are never marked verified without matching size and whole-file SHA-256.

### 2.5 Relative Evaluation Metrics

$$
G_T = \frac{T_{\text{RR}} - T_{\text{TAMS}}}{T_{\text{RR}}} \times 100\%, \qquad G_B = \frac{B_{\text{TAMS}} - B_{\text{RR}}}{B_{\text{RR}}} \times 100\%
$$

Positive $G_T$ means shorter completion time than RR; positive $G_B$ means higher useful verified goodput (Mbps) than RR. In `benchmark_stats.py`, zero denominators explicitly return `None` rather than dividing by zero or fabricating percentages.

---

## 3. Comparison: Round-Robin vs. `tams_original` vs. `tams_adaptive`

| Dimension | Static RR (`rr`) | `tams_original` (Phase 5) | `tams_adaptive` (Phases 60–62) |
|---|---|---|---|
| **Selection rule** | `capable[chunk_id % len(capable)]` | Token-aware ranking: `max(remaining, -in_flight, -errors, -successes, -index)` | Min risk-adjusted predicted completion time $R_i = E_i(1 + \lambda F_i)$ |
| **Headerless providers (e.g., R2, SeaweedFS)** | Equal share regardless of speed | `eligible_known` strictly beats `eligible_unknown` → **starves faster headerless routes** after 1 chunk | Measured directly via $L_i, B_i$; receives traffic proportional to actual capacity |
| **In-flight & queue accounting** | None | Coarse in-flight request count | Exact `in_flight` count + `in_flight_bytes` + net $Q_i = \max(0, Q_{i,\text{raw}} - W_i)$ |
| **Rate-limit handling (HTTP 429)** | Worker sleeps on chunk (HoL blocking) | Per-dest and global cooldown, requeue front | Same cooldown enforcement + $W_i$ included in $E_i$ + avoids throttled routes proactively |
| **Adaptation to jitter / slowdown** | None | None | EMA smoothing ($\alpha = 0.25$) + stale-route decay + 5% exploration |
| **Failure & recovery model** | Linear retry sleep | Coarse error counter; abrupt return after cooldown | `FailureKind` classification, bounded backoff, gradual restoration ramp (`1` in-flight → `2` successes) |
| **Mean decision overhead (simulated)** | `1.45 – 5.93 ms` / transfer | `1.57 – 6.33 ms` / transfer | `2.19 – 9.13 ms` / transfer |

---

## 4. Experimental Methodology

1. **Shared-Bandwidth Discrete-Event Simulator ([network_sim.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/network_sim.py)):**
   - Earlier Phase 12/23 simulators used independent `asyncio.sleep(delay)` calls that granted uncontended bandwidth to every concurrent request. Phase 63 replaced that with a **processor-sharing link model** where $n_{\text{tx}}$ simultaneous transmissions on route $i$ share capacity $B_i(t) / n_{\text{tx}}$.
   - Network conditions (latency jitter on a 0.1 s grid, step bandwidth shifts, outage windows) are pre-indexed by `(scenario, seed, route, t)` so **every scheduler experiences the exact same underlying network trace**.
   - Per-destination and provider-global token-bucket quotas emit HTTP 429 responses with `Retry-After` delays.
   - An identical virtual monotonic clock is injected into both `MultipathPool` (`rr`, `tams_original`) and `CompletionTimePool` (`tams_*`).
2. **10 Evaluation Scenarios (`SCENARIO_IDS`):** `equal_speeds`, `one_fast_two_slow`, `sudden_slowdown`, `variable_latency`, `temporary_outage`, `rate_limit_responses`, `route_recovery`, `different_chunk_sizes`, `multiple_concurrent_files`, and `large_transfers` (128 MiB).
3. **6-Policy Ablation Ladder ([benchmark_stats.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/benchmark_stats.py)):** `rr`, `tams_original`, `tams_completion` ($E_i$ only), `tams_ema` ($E_i$ + EMA), `tams_reliability` ($E_i$ + EMA + $R_i$), and `tams_adaptive` (full Phase 62 policy with exploration and recovery ramp).
4. **Disjoint Tuning vs. Evaluation Sets:** Parameter sensitivity sweeps (`ema_alpha`, `reliability_lambda`, `exploration_prob`, `chunk_size_bytes`, `num_workers`) run exclusively on **`TUNING_SCENARIOS = ("tune_dynamic_shift", "tune_flaky_limits")`**, strictly disjoint from all 10 evaluation scenarios to prevent overfitting.
5. **Statistical Rigor:** `n = 10` paired repetitions per scenario/policy (`base_seed = 6400` for ablation, `64900` for sensitivity). Reports mean, std, min, max, P50, P95, Student-$t$ 95% confidence intervals, paired `t`-statistic, win/tie/loss counts, and verdict (`better`, `tie`, `worse`).
6. **Live Alternating-Order Utility:** `build_live_alternating_order()` alternates `RR → TAMS` and `TAMS → RR` across repeated live trials to control for time-varying WAN congestion when running live experiments.

---

## 5. Hardware, Software & Network Assumptions

- **Verified Execution Environment:** Windows workstation running Python 3.15 (`.venv\Scripts\python.exe`), Python stdlib (`asyncio`, `hashlib`, `sqlite3`, `csv`, `json`), and `matplotlib 3.11.2` (`Agg` headless backend). Zero new packages were added in Phase 65.
- **Modeled Route & Provider Assumptions:**
  - **Discord (`discord:tams-test-1..2`):** provisional 8 MiB chunk cap, emits `X-RateLimit-*` / `Retry-After` headers, per-destination quota scope.
  - **Telegram (`telegram:tams-test-1..2`):** provisional 15 MiB chunk cap, omits proactive quota headers, **shared provider-global quota scope** on 429s.
  - **Cloudflare R2 (`r2:tams-r2-1`):** 16 MiB default cap, S3-compatible SigV4 adapter, omits quota headers.
  - **SeaweedFS (`seaweedfs:sw-1`):** modeled in simulation as a headerless high-capacity S3-compatible peer (16 MiB cap). A live SeaweedFS adapter class is **not** yet implemented under `src/tams/adapters/` (future plugin behind `StorageProviderAdapter`).
- **Regional Reachability Constraint:** Live Telegram endpoints (`api.telegram.org:443`) timed out from Pakistan during Phase 3 live checks, so `TelegramBotAdapter` is verified via mocks and simulation while live checks run on Discord + Cloudflare R2.
- **Deterministic Trace Variance Note:** Nine of the ten simulated scenarios have zero random jitter (`std = 0.000 s` across repeats), giving exact repeatable numbers; `variable_latency` injects seeded time-indexed RTT jitter (`0–180 ms` on Discord, `0–20 ms` on R2), producing non-zero CIs reported below.

---

## 6. Exact Reproduction Commands

Run from the repository root (`c:\Users\login\Desktop\TAMS-Overlay-Scheduler`) in Windows PowerShell 5.1:

```powershell
# 1. Phase 59 scheduler overhead baseline (offline, simulated)
.\.venv\Scripts\python.exe run_experiment.py --runs 3 --payload-mb 1 --chunk-kb 128 --workers 3 --output-dir tmp\phase59_baseline

# 2. Phase 63 controlled 10-scenario shared-bandwidth simulations (n=10 repeats)
.\.venv\Scripts\python.exe spikes\phase63_controlled_simulations.py --repeats 10

# 3. Phase 64 6-policy ablation, disjoint tuning sensitivity sweeps, and recovery timelines (n=10 repeats)
.\.venv\Scripts\python.exe spikes\phase64_benchmark_ablation.py --repeats 10

# 4. Phase 65 reproducible CSV/JSON export manifest + all 8 PNG charts
.\.venv\Scripts\python.exe spikes\phase65_generate_charts.py

# 5. Full unit, integration, security, and Phase 65 deliverable verification suite
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
```

All exported CSV/JSON datasets and their SHA-256 checksums are stored in [phase65-output/data/](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/data/phase65_chart_manifest.json).

---

## 7. Measured Simulated Results (`mode="simulated"`, `n = 10`)

Every row below is copied verbatim from [ablation_summary.json](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/data/ablation_summary.json) (600 total runs, **100% SHA-256 verified**).

### 7.1 Primary 10-Scenario Comparison: `rr` vs. `tams_original` vs. `tams_adaptive`

| Scenario | Policy | Mean Time ± 95% CI (s) | P50 / P95 (s) | Goodput (Mbps) | Retries / 429s | Overhead (ms) | $G_T$ vs. RR | $G_B$ vs. RR | Verdict vs. RR / vs. Orig |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| `equal_speeds` | `rr` | 2.417 ± 0.000 | 2.417 / 2.417 | 41.65 | 0.0 / 0.0 | 2.04 | +0.00% | +0.00% | tie / tie |
| `equal_speeds` | `tams_original` | 2.417 ± 0.000 | 2.417 / 2.417 | 41.65 | 0.0 / 0.0 | 2.17 | +0.00% | +0.00% | tie / tie |
| `equal_speeds` | `tams_adaptive` | 2.417 ± 0.000 | 2.417 / 2.417 | 41.65 | 0.0 / 0.0 | 3.14 | +0.00% | +0.00% | **tie** / tie |
| `one_fast_two_slow` | `rr` | 5.693 ± 0.000 | 5.693 / 5.693 | 17.68 | 0.0 / 0.0 | 2.26 | +0.00% | +0.00% | tie / worse |
| `one_fast_two_slow` | `tams_original` | 2.236 ± 0.000 | 2.236 / 2.236 | 45.02 | 0.0 / 0.0 | 2.29 | +60.72% | +154.59% | better / tie |
| `one_fast_two_slow` | `tams_adaptive` | 1.592 ± 0.000 | 1.592 / 1.592 | 63.24 | 0.0 / 0.0 | 3.16 | **+72.04%** | **+257.64%** | **better** / better |
| `sudden_slowdown` | `rr` | 8.426 ± 0.000 | 8.426 / 8.426 | 14.93 | 0.0 / 0.0 | 2.65 | +0.00% | +0.00% | tie / worse |
| `sudden_slowdown` | `tams_original` | 3.246 ± 0.000 | 3.246 / 3.246 | 38.76 | 0.0 / 0.0 | 3.08 | +61.47% | +159.54% | better / tie |
| `sudden_slowdown` | `tams_adaptive` | 5.960 ± 0.000 | 5.960 / 5.960 | 21.11 | 0.0 / 0.0 | 4.39 | +29.27% | +41.38% | **better** / **worse** |
| `variable_latency` | `rr` | 2.580 ± 0.080 | 2.562 / 2.763 | 39.08 ± 1.16 | 0.0 / 0.0 | 2.18 | +0.00% | +0.00% | tie / tie |
| `variable_latency` | `tams_original` | 2.593 ± 0.065 | 2.560 / 2.760 | 38.87 ± 0.92 | 0.0 / 0.0 | 2.40 | -0.50% | -0.56% | tie / tie |
| `variable_latency` | `tams_adaptive` | 2.585 ± 0.069 | 2.574 / 2.721 | 38.99 ± 1.03 | 0.0 / 0.0 | 3.30 | **-0.20%** | **-0.24%** | **tie** / tie |
| `temporary_outage` | `rr` | 3.491 ± 0.000 | 3.491 / 3.491 | 33.64 | 13.0 / 0.0 | 3.51 | +0.00% | +0.00% | tie / worse |
| `temporary_outage` | `tams_original` | 3.084 ± 0.000 | 3.084 / 3.084 | 38.09 | 3.0 / 0.0 | 2.88 | +11.68% | +13.23% | better / tie |
| `temporary_outage` | `tams_adaptive` | 3.185 ± 0.000 | 3.185 / 3.185 | 36.87 | 3.0 / 0.0 | 4.02 | +8.78% | +9.62% | **better** / **worse** |
| `rate_limit_responses` | `rr` | 3.489 ± 0.000 | 3.489 / 3.489 | 28.85 | 13.0 / 13.0 | 3.32 | +0.00% | +0.00% | tie / worse |
| `rate_limit_responses` | `tams_original` | 2.748 ± 0.000 | 2.748 / 2.748 | 36.63 | 3.0 / 3.0 | 2.64 | +21.24% | +26.97% | better / tie |
| `rate_limit_responses` | `tams_adaptive` | 2.712 ± 0.000 | 2.712 / 2.712 | 37.11 | **2.0 / 2.0** | 3.77 | **+22.27%** | **+28.65%** | **better** / better |
| `route_recovery` | `rr` | 4.280 ± 0.000 | 4.280 / 4.280 | 39.19 | 0.0 / 0.0 | 3.54 | +0.00% | +0.00% | tie / worse |
| `route_recovery` | `tams_original` | 3.071 ± 0.000 | 3.071 / 3.071 | 54.62 | 0.0 / 0.0 | 3.77 | +28.25% | +39.36% | better / tie |
| `route_recovery` | `tams_adaptive` | 3.684 ± 0.000 | 3.684 / 3.684 | 45.54 | 0.0 / 0.0 | 5.23 | +13.93% | +16.19% | **better** / **worse** |
| `different_chunk_sizes` | `rr` | 6.970 ± 0.000 | 6.970 / 6.970 | 28.66 | 0.0 / 0.0 | 1.45 | +0.00% | +0.00% | tie / worse |
| `different_chunk_sizes` | `tams_original` | 3.791 ± 0.000 | 3.791 / 3.791 | 52.69 | 0.0 / 0.0 | 1.57 | +45.61% | +83.84% | better / tie |
| `different_chunk_sizes` | `tams_adaptive` | 3.249 ± 0.000 | 3.249 / 3.249 | 61.47 | 0.0 / 0.0 | 2.19 | **+53.38%** | **+114.51%** | **better** / better |
| `multiple_concurrent_files` | `rr` | 4.095 ± 0.000 | 4.095 / 4.095 | 23.56 | 0.0 / 0.0 | 2.54 | +0.00% | +0.00% | tie / worse |
| `multiple_concurrent_files` | `tams_original` | 1.973 ± 0.000 | 1.973 / 1.973 | 48.90 | 0.0 / 0.0 | 2.73 | +51.82% | +107.56% | better / tie |
| `multiple_concurrent_files` | `tams_adaptive` | 1.552 ± 0.000 | 1.552 / 1.552 | 62.16 | 0.0 / 0.0 | 3.99 | **+62.10%** | **+163.87%** | **better** / better |
| `large_transfers` (128 MiB) | `rr` | 22.440 ± 0.000 | 22.440 / 22.440 | 47.85 | 0.0 / 0.0 | 5.93 | +0.00% | +0.00% | tie / better |
| `large_transfers` (128 MiB) | `tams_original` | 57.782 ± 0.000 | 57.782 / 57.782 | 18.58 | 0.0 / 0.0 | 6.33 | **-157.50%** | **-61.16%** | **worse** / tie |
| `large_transfers` (128 MiB) | `tams_adaptive` | 9.133 ± 0.000 | 9.133 / 9.133 | 117.56 | 0.0 / 0.0 | 9.13 | **+59.30%** | **+145.69%** | **better** / better |

Notable telemetry observations:
- In `rate_limit_responses`, `rr` suffered **6.936 s** cumulative worker wait time (`13.0` HTTP 429s) due to HoL blocking; both `tams_original` (`3.0` 429s) and `tams_adaptive` (`2.0` 429s) dropped cumulative wait time to `0.000 s` by rerouting proactively.
- In `temporary_outage` and `rate_limit_responses`, `tams_adaptive` logged explicit gradual-restoration recovery times of `2.087 s` and `1.139 s`, respectively (`route_changes_mean = 3.0` and `2.0`).
- **Route workload distribution on asymmetric scenarios (`per_route_bytes_mean`):**
  - `one_fast_two_slow` (12 MiB): `rr` `4.00 / 4.00 / 4.00 MiB`; `tams_original` `1.50 / 1.00 / 9.50 MiB`; `tams_adaptive` `0.50 / 0.50 / 11.00 MiB` (R2).
  - `different_chunk_sizes` (23.8 MiB): `rr` Discord `9.62`, Telegram `8.31`, R2 `5.88`; `tams_original` Discord `4.12`, Telegram `8.56`, R2 `11.12`; `tams_adaptive` Discord `0.81`, Telegram `4.75`, R2 **`18.25 MiB`**.
  - `large_transfers` (128 MiB): `rr` `32.00 MiB` each; `tams_original` **`discord:tams-test-1 = 110.00 MiB`**, `discord:tams-test-2 = 2.00`, `r2 = 10.00`, `seaweedfs = 6.00`; `tams_adaptive` `discord:tams-test-1 = 4.00`, `discord:tams-test-2 = 2.00`, **`r2 = 86.00`**, **`seaweedfs = 36.00 MiB`**.

### 7.2 Full 6-Policy Ablation Ladder (Mean Time in Seconds, $G_T$ vs. RR)

| Scenario | `rr` | `tams_original` | `tams_completion` | `tams_ema` | `tams_reliability` | `tams_adaptive` |
|---|---:|---:|---:|---:|---:|---:|
| `equal_speeds` | 2.417 (+0.00%) | 2.417 (+0.00%) | 2.417 (+0.00%) | 2.417 (+0.00%) | 2.417 (+0.00%) | 2.417 (+0.00%) |
| `one_fast_two_slow` | 5.693 (+0.00%) | 2.236 (+60.72%) | 1.592 (+72.04%) | 1.592 (+72.04%) | 1.592 (+72.04%) | 1.592 (+72.04%) |
| `sudden_slowdown` | 8.426 (+0.00%) | 3.246 (+61.47%) | 3.460 (+58.93%) | 5.960 (+29.27%) | 5.960 (+29.27%) | 5.960 (+29.27%) |
| `variable_latency` | 2.580 (+0.00%) | 2.593 (-0.50%) | 2.617 (-1.44%) | 2.585 (-0.20%) | 2.585 (-0.20%) | 2.585 (-0.20%) |
| `temporary_outage` | 3.491 (+0.00%) | 3.084 (+11.68%) | 3.185 (+8.78%) | 3.386 (+3.03%) | 3.185 (+8.78%) | 3.185 (+8.78%) |
| `rate_limit_responses` | 3.489 (+0.00%) | 2.748 (+21.24%) | 2.712 (+22.27%) | 2.712 (+22.27%) | 2.712 (+22.27%) | 2.712 (+22.27%) |
| `route_recovery` | 4.280 (+0.00%) | 3.071 (+28.25%) | 3.800 (+11.21%) | 3.684 (+13.93%) | 3.684 (+13.93%) | 3.684 (+13.93%) |
| `different_chunk_sizes` | 6.970 (+0.00%) | 3.791 (+45.61%) | 2.853 (+59.08%) | 3.249 (+53.38%) | 3.249 (+53.38%) | 3.249 (+53.38%) |
| `multiple_concurrent_files` | 4.095 (+0.00%) | 1.973 (+51.82%) | 1.735 (+57.64%) | 1.552 (+62.10%) | 1.552 (+62.10%) | 1.552 (+62.10%) |
| `large_transfers` | 22.440 (+0.00%) | 57.782 (-157.50%) | 9.265 (+58.71%) | 9.133 (+59.30%) | 9.133 (+59.30%) | 9.133 (+59.30%) |

Ablation takeaways:
- **Completion-time modeling ($E_i$)** delivers the largest jump, eliminating headerless starvation (`57.782 s` → `9.265 s` on `large_transfers`) and lifting `one_fast_two_slow` to `+72.04%`.
- **EMA smoothing ($\alpha = 0.25$)** improves noisy/multi-file/large scenarios (`variable_latency`, `route_recovery`, `multiple_concurrent_files`, `large_transfers`), but **costs speed on step-change `sudden_slowdown`** (`3.460 s` → `5.960 s`) because smoothing lags an abrupt 15× capacity drop.
- **Reliability penalty ($\lambda = 1.5$)** recovers the `temporary_outage` dip introduced by EMA alone (`3.386 s` → `3.185 s`, `+3.03%` → `+8.78%` vs. RR).

### 7.3 Parameter Sensitivity Sweeps (Disjoint Tuning Dataset, `n = 10`)

Values copied verbatim from [sensitivity_summary.json](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/data/sensitivity_summary.json) (`base_seed = 64900`, tuning scenarios never used in Section 7.1):

| Parameter | Tuning Scenario | Value | Mean Time ± 95% CI (s) | RR Mean (s) | $G_T$ vs. RR | $G_B$ vs. RR |
|---|---|---:|---:|---:|---:|---:|
| `ema_alpha` | `tune_dynamic_shift` | 0.1 | 2.888 ± 0.105 | 2.878 | -0.33% | -0.12% |
| `ema_alpha` | `tune_dynamic_shift` | **0.25** | 2.893 ± 0.115 | 2.896 | +0.10% | +0.37% |
| `ema_alpha` | `tune_dynamic_shift` | 0.5 | 3.232 ± 0.229 | 2.889 | **-11.85%** | **-9.69%** |
| `ema_alpha` | `tune_dynamic_shift` | 0.75 | 3.152 ± 0.249 | 2.926 | **-7.72%** | **-6.13%** |
| `reliability_lambda` | `tune_flaky_limits` | 0.0 | 2.821 ± 0.000 | 3.504 | +19.48% | +24.19% |
| `reliability_lambda` | `tune_flaky_limits` | 0.5 | 2.821 ± 0.000 | 3.504 | +19.48% | +24.19% |
| `reliability_lambda` | `tune_flaky_limits` | **1.5** | 2.872 ± 0.000 | 3.504 | +18.03% | +21.99% |
| `reliability_lambda` | `tune_flaky_limits` | 3.0 | 2.872 ± 0.000 | 3.504 | +18.03% | +21.99% |
| `exploration_prob` | `tune_dynamic_shift` | 0.0 | 2.882 ± 0.070 | 2.884 | +0.07% | +0.15% |
| `exploration_prob` | `tune_dynamic_shift` | 0.02 | 2.823 ± 0.126 | 2.912 | +3.08% | +3.54% |
| `exploration_prob` | `tune_dynamic_shift` | **0.05** | 2.840 ± 0.065 | 2.879 | +1.37% | +1.47% |
| `exploration_prob` | `tune_dynamic_shift` | 0.15 | 2.834 ± 0.085 | 2.915 | +2.78% | +3.01% |
| `chunk_size_bytes` | `tune_dynamic_shift` | 128 KiB | 3.729 ± 0.058 | 4.171 | +10.59% | +11.89% |
| `chunk_size_bytes` | `tune_dynamic_shift` | **512 KiB** | 2.823 ± 0.093 | 2.899 | +2.64% | +2.89% |
| `chunk_size_bytes` | `tune_dynamic_shift` | 2 MiB | 2.608 ± 0.118 | 2.470 | **-5.59%** | **-4.92%** |
| `num_workers` | `tune_flaky_limits` | 2 | 3.240 ± 0.000 | 3.798 | +14.70% | +17.24% |
| `num_workers` | `tune_flaky_limits` | **4** | 2.872 ± 0.000 | 3.504 | +18.03% | +21.99% |
| `num_workers` | `tune_flaky_limits` | 8 | 2.900 ± 0.000 | 3.336 | +13.08% | +15.05% |

*(Bold values mark the defaults retained for the evaluation suite.)*

### 7.4 Generated Charts (`phase65-output/charts/`, all `Mode: Simulated`)

1. **Completion Time by Scenario:** [01_completion_time_by_scenario.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/charts/01_completion_time_by_scenario.png) — 9 standard scenarios plus separate scale panel for 128 MiB `large_transfers`.
2. **Goodput by Scenario:** [02_goodput_by_scenario.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/charts/02_goodput_by_scenario.png) — Useful verified goodput (Mbps) with 95% Student-$t$ CIs.
3. **Route Workload Distribution:** [03_route_workload_distribution.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/charts/03_route_workload_distribution.png) — Mean MiB per route across `one_fast_two_slow`, `different_chunk_sizes`, and `large_transfers`.
4. **Recovery After Slowdown / Outage / Restoration:** [04_recovery_after_slowdown.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/charts/04_recovery_after_slowdown.png) — Cumulative goodput timelines over virtual time with event markers (`seed = 6401`).
5. **Retry & HTTP 429 Counts:** [05_retry_counts.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/charts/05_retry_counts.png) — Non-zero fault/rate-limit scenarios (`temporary_outage`, `rate_limit_responses`).
6. **Improvement Percentages ($G_T$, $G_B$):** [06_improvement_percentages.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/charts/06_improvement_percentages.png) — Relative improvement vs. `rr` across all 10 scenarios with zero reference line.
7. **6-Policy Ablation Results:** [07_ablation_results.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/charts/07_ablation_results.png) — Normalized speedup ratio vs. `rr` ($1.0\times$) across 7 representative scenarios.
8. **Parameter Sensitivity Sweeps:** [08_parameter_sensitivity.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase65-output/charts/08_parameter_sensitivity.png) — All 5 swept parameters on the disjoint tuning set.

---

## 8. Separate Saved Live Reference Results (`mode="live"`)

The table below cites **only previously executed live runs** recorded in [simulation_summary.json](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase12-output/simulation_summary.json) and [phase8_evaluation_and_demo.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase8_evaluation_and_demo.md). **No new live network benchmarks were executed in Phase 65**, and these rows must never be merged with the simulated numbers in Section 7.

| Source | Mode | Workload | Policy | n | Duration (s) | Goodput (Mbps) | 429 / Penalty | Observed Behavior |
|---|---|---|---|---:|---:|---:|---:|---|
| Phase 4 live reference | `live` | Homogeneous Discord | `baseline_rr` | 10 | 21.975 ± 1.387 | 9.57 ± 0.53 | 0.00% | Zero penalty on equal-quota routes |
| Phase 4 live reference | `live` | Homogeneous Discord | `tams` (`tams_original`) | 10 | 22.108 ± 1.307 | 9.51 ± 0.51 | 0.97% | Near-tie; minor concurrent token race |
| Phase 8 `live_small_txt` | `live` | `notes.txt` (62,900 B, 2 chunks) | `tams_original` | 1 | 3.160 | 0.31 | 0 | Discord: 2/2; SHA-256 verified |
| Phase 8 `live_boundary_1mib` | `live` | `boundary_1mib.bin` (1 MiB, 4 chunks) | `tams_original` | 1 | 2.653 | 6.53 | 0 | Discord: 3/4, R2: 1/4; SHA-256 verified |
| Phase 8 `live_headline_12mib_resume` | `live` | `headline_demo_12mib.zip` (12 MiB, 24 chunks, paused at 10/24 & resumed) | `tams_original` | 1 | 17.166 | 12.21 | 0 | **Discord: 22/24, R2: 2/24**; SHA-256 verified — live evidence of headerless R2 starvation |

*Note:* Live comparative runs for `tams_adaptive` vs. `rr` across Discord + R2 are left as an optional team-credentialed run using `build_live_alternating_order()` from `src/tams/network_sim.py`.

---

## 9. Honest Limitations and Where TAMS Ties or Underperforms

1. **Equal-speed routes (`equal_speeds`, $G_T = +0.00\%$):** When all routes share identical speed, latency, and reliability with zero faults, Round-Robin is already optimal; `tams_adaptive` matches it exactly with ~1.1 ms extra scheduling overhead (`3.14 ms` vs. `2.04 ms`).
2. **Symmetric high-frequency latency jitter (`variable_latency`, $G_T = -0.20\%$, $G_B = -0.24\%$):** Zero-persistence RTT jitter at identical throughput leaves little signal to exploit; `tams_adaptive` statistically ties `rr` (95% CIs overlap).
3. **Abrupt step slowdowns & outages vs. `tams_original`:**
   - `sudden_slowdown`: `tams_adaptive` (`5.960 s`) beats `rr` (`8.426 s`) by `+29.27%`, but trails `tams_original` (`3.246 s`).
   - `temporary_outage`: `tams_adaptive` (`3.185 s`) beats `rr` (`3.491 s`) by `+8.78%`, but trails `tams_original` (`3.084 s`).
   - `route_recovery`: `tams_adaptive` (`3.684 s`) beats `rr` (`4.280 s`) by `+13.93%`, but trails `tams_original` (`3.071 s`).
   - Root cause: `tams_original` avoids headerless R2 early, which accidentally shields it when R2 degrades; meanwhile `tams_adaptive`'s EMA ($\alpha = 0.25$) smooths across the step drop and takes multiple chunks to shift load away from R2.
4. **High EMA $\alpha$ and oversized chunks on short transfers (disjoint tuning set):** On `tune_dynamic_shift`, $\alpha = 0.50$ (`-11.85%`) and $\alpha = 0.75$ (`-7.72%`) over-react to transient shifts, and `2 MiB` chunks (`-5.59%` vs. `rr`) leave too few chunks for probing/adaptation to amortize.
5. **Minor Phase 4 live penalty race:** In homogeneous live Discord runs (`tams_original`), concurrent dispatch briefly exceeded remaining tokens (`0.97%` penalty vs. `0.0%` for `rr`).
6. **Platform, Storage & Legal Limitations:** Discord and Telegram are chat platforms **not designed for bulk or durable file storage** — TAMS makes no guarantee of long-term retention, SLA uptime, or platform ToS suitability. Telegram live calls are blocked regionally in Pakistan (`api.telegram.org:443`). SeaweedFS is modeled in simulation only; a live concrete adapter is future work behind `StorageProviderAdapter`.
