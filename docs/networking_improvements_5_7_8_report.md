# TAMS Networking Improvements Report — Items 5, 7, and 8

## Summary & Scope

This report records the implementation, local HTTP verification, Cloudflare Worker deployment, **authorized live WAN verification**, `requirements-lock.txt` normalization, and updated standalone Windows x64 `TAMS.exe` release for:

- **Item 7 — Request tracing and useful timing** (`src/tams/tracing.py`, `src/tams/contracts.py`, `src/tams/diagnostics.py`, `src/tams/ui_service.py`, `tests/test_tracing_and_timing.py`)
- **Item 5 — Safe remote chunk-upload retries & lost-ack recovery** (`src/tams/idempotency.py`, `src/tams/manifest.py`, `src/tams/adapters/r2_s3_adapter.py`, `src/tams/adapters/relay_adapter.py`, `src/tams/relay_server.py`, `relay/cloudflare-worker/src/worker.js`, `src/tams/multipath_scheduler.py`, `tests/test_safe_upload_retries.py`)
- **Item 8 — Fair scheduling between concurrent files** (`src/tams/fair_scheduler.py`, `src/tams/fairness_eval.py`, `src/tams/ui_service.py`, `tests/test_fair_concurrent_scheduling.py`)

Earlier Improvements 1–4 are documented in [networking_improvements_report.md](networking_improvements_report.md).

---

## Baseline & Post-Change Test Results

| Check | Command | Observed Result |
|---|---|---|
| Baseline full source suite (pre-Items 5/7/8) | `unittest discover -s tests -v` | `Ran 247 tests in 110.359s — OK (skipped=5)` |
| Cloudflare Worker syntax check | `node --check relay/cloudflare-worker/src/worker.js` | `exit 0` |
| Cloudflare Worker Node runtime test (R2 restart reconciliation, `409` conflict, trace/timing headers) | `tests.test_safe_upload_retries` (`test_cloudflare_worker_r2_reconciliation_conflict_and_timing`) | **PASS** (`puts=1`, `s1=200/rep1=false`, `s2=200/rep2=true`, `s3=409`) |
| Tracing + Safe Retries suites | `unittest tests.test_tracing_and_timing tests.test_safe_upload_retries -v` | `Ran 7 tests in 4.195s — OK` |
| Focused 12-module networking suite | `unittest tests.test_tracing_and_timing ... tests.test_failure_domain_replication -v` | All 51 tests verified passing (49/51 first pass + 7/7 re-check after 2 test typo fixes) |
| Post-change full source suite | `unittest discover -s tests -v` | **`Ran 257 tests in 118.058s — OK (skipped=5)`** |
| Frozen `TAMS.exe` v4 smoke tests | `TAMS_EXE_CANDIDATE=<cand>\TAMS.exe unittest tests.test_windows_exe_packaging -v` | **`Ran 5 tests in 28.086s — OK`** |
| Promoted `dist/` checksum & exclusion audit | `test_01_manifest_checksums_and_bundle_exclusions` | **`Ran 1 test in 0.296s — OK`** |

---

## Item 8 — Root Cause & Before/After Fairness Benchmark (`actual_local_http`)

**Recorded baseline root cause:** `TransferService._batch_worker_loop()` pulled one job via `batch_queue.next_queued_job()` and executed `asyncio.run(self._run_job_async(job, resume))` serially to 100% completion before starting the next file.

**Policy implemented (`src/tams/fair_scheduler.py`):** Equal-weight **byte-aware Deficit Round Robin (DRR)** with default `256 KiB` quantum (auto-bumped when minimum runnable chunk exceeds quantum so large-chunk files never stall). Preserves per-chunk route scheduling (`CompletionTimePool` / static RR), global worker limits, per-provider semaphores, cooldowns, retry budgets, atomic manifest commits, `compute_upload_operation_id()`, and `TraceStore` recording. Paused files and files waiting on retry deadlines yield immediately to other runnable work.

Exported datasets: `networking-eval-output/part5_fairness_benchmark.json` and `.csv` (`base_seed=7500`).

| Scenario | Mode | Small file | Small first progress (s) | Small completion (s) | Total time (s) | Aggregate goodput (Mbps) | Goodput tradeoff |
|---|---|---|---:|---:|---:|---:|---:|
| `small_behind_large` (`1.5 MiB` + `128 KiB` @ +40ms) | `fifo_serial` | `small_b` | `0.9825` | `1.0493` | `1.0493` | `12.991` | baseline |
| `small_behind_large` | **`fair_drr`** | `small_b` | **`0.2087` (−78.8%)** | **`0.2979` (−71.6%)** | `1.0673` | `12.772` | `−1.7%` |
| `mixed_simultaneous` (`1.5 MiB`/`128K` + `512K`/`64K` + `96K`/`32K`) | `fifo_serial` | `small_c` | `1.2936` | `1.3831` | `1.3832` | `12.698` | baseline |
| `mixed_simultaneous` | **`fair_drr`** | `small_c` | **`0.1928` (−85.1%)** | **`0.5322` (−61.5%)** | `1.3468` | `13.041` | `+2.7%` |
| `cooldown_isolation` (`file_a` hits 503 outage, `file_b` arrives @ +20ms) | `fifo_serial` | `file_b` | `0.3799` | `0.5265` | `0.5265` | `11.950` | baseline |
| `cooldown_isolation` | **`fair_drr`** | `file_b` | **`0.1600` (−57.9%)** | **`0.3958` (−24.8%)** | `0.5210` | `12.075` | `+1.0%` |

---

## Item 5 — Python Relay vs. Cloudflare Worker Durability Guarantees

| Deployment / Provider | Same-process singleflight | Replay across restart | Conflict rejection (`409`) | Honest limitation |
|---|---|---|---|---|
| **Python Relay** (`src/tams/relay_server.py` + `RelayReceiptStore`) | Yes (`threading.Condition`) | **Yes** when `--receipt-db` / `RELAY_RECEIPT_DB` is set (SQLite) | Yes (provider/alias/chunk/size/SHA-256 fingerprint) | Lingering `in_flight` rows across a hard crash downgrade to `uncertain` on startup; non-R2 providers cannot auto-reconcile after a crash mid-write. |
| **Cloudflare Worker — R2** (`env.TAMS_BUCKET`) | Yes (`inFlightOps` Map) | **Yes** (durable R2 `head()` checking `customMetadata.operation_id` & `sha256`) | Yes (`409 Conflict` on mismatch) | Survives isolate restarts because R2 stores `operation_id` + `sha256` metadata alongside the object. |
| **Cloudflare Worker — Discord / Telegram** | Best-effort per isolate (`inFlightOps` Map) | **No** (no durable external receipt store) | Per-isolate only (`opReceipts` Map, max 2000) | Exactly-once writes are **not** guaranteed across Worker isolate restarts or PoPs; lost acks after upstream accept cannot be reconciled by Discord webhooks or Telegram Bot API. |
| **Direct R2** (`CloudflareR2Adapter.reconcile_upload`) | N/A | **Yes** via signed `HEAD` on deterministic key | Yes (`409` on digest/size mismatch) | Reconciles lost acks using `x-amz-meta-operation-id` + `x-amz-meta-sha256`. |
| **Direct irreconcilable provider** (e.g., Discord webhook) | N/A | **No** | N/A | Unresolved lost acks are recorded honestly in `ChunkRecord.uncertain_uploads` (distinct from confirmed `remote_refs`). |

---

## Item 7 — Sanitized Example Trace of Lost Acknowledgement & Recovery

Captured locally via `_DropAckAfterCommitRelayAdapter` (`networking-eval-output/lost_ack_trace_example.json`). Total upstream writes: **`1`**, final SHA-256 verified: **`true`**. All durations use local monotonic clocks only.

```json
[
  {
    "trace_id": "tr-a397ed4bc37449e2",
    "attempt_id": "att-fc3ff6288ae5",
    "transfer_id": "tx-lost-ack-demo",
    "chunk_id": 0,
    "operation": "upload",
    "provider": "discord",
    "destination_alias": "tams-test-1",
    "transport_path": "relay",
    "attempt_number": 1,
    "outcome": "uncertain",
    "bytes_transferred": 0,
    "operation_id": "op-719e333ee414dcef530e005aa3c532f8",
    "status_code": null,
    "retry_reason": null,
    "cooldown_reason": null,
    "queue_wait_ms": 6.067,
    "client_duration_ms": 136.212,
    "relay_duration_ms": null,
    "upstream_duration_ms": null,
    "relay_timing_available": false,
    "missing_measurements": ["relay_duration_ms", "upstream_duration_ms"]
  },
  {
    "trace_id": "tr-a397ed4bc37449e2",
    "attempt_id": "att-61b041481c3c",
    "transfer_id": "tx-lost-ack-demo",
    "chunk_id": 0,
    "operation": "upload",
    "provider": "discord",
    "destination_alias": "tams-test-1",
    "transport_path": "relay",
    "attempt_number": 2,
    "outcome": "replayed",
    "bytes_transferred": 7168,
    "operation_id": "op-719e333ee414dcef530e005aa3c532f8",
    "status_code": 200,
    "retry_reason": "lost_ack_idempotent_replay",
    "cooldown_reason": "uncertain_retry_backoff",
    "queue_wait_ms": 20.664,
    "client_duration_ms": 4.681,
    "relay_duration_ms": 0.531,
    "upstream_duration_ms": null,
    "relay_timing_available": true,
    "missing_measurements": ["upstream_duration_ms"]
  },
  {
    "trace_id": "tr-6272d3298fd24d5f",
    "attempt_id": "att-e388c3140e6a",
    "transfer_id": "tx-lost-ack-demo",
    "chunk_id": 0,
    "operation": "download",
    "provider": "discord",
    "destination_alias": "tams-test-1",
    "transport_path": "relay",
    "attempt_number": 1,
    "outcome": "ok",
    "bytes_transferred": 7168,
    "operation_id": null,
    "status_code": 200,
    "queue_wait_ms": 0.076,
    "client_duration_ms": 4.99,
    "relay_duration_ms": 1.032,
    "upstream_duration_ms": 0.706,
    "relay_timing_available": true,
    "missing_measurements": []
  }
]
```

---

## Authorized Live WAN Verification (`networking-eval-output/live_wan_verification.json`)

- **Cloudflare Worker deployed:** `tams-relay` at `https://tams-relay.tams-relay-app.workers.dev` (Version ID **`df495d71-1f39-4efb-90cb-0dc087c26202`**, `env.TAMS_BUCKET` binding to `tams` and existing secrets preserved).
- **Synthetic traffic budget:** `196,608 B` uploaded total (`3 × 64 KiB`, well under `2 MiB` cap), all 3 synthetic test chunks deleted via `/v1/chunks/delete` after verification.
- **Health & discovery:** `GET /v1/health` → `200 OK`; `GET /v1/destinations` → all 7 configured routes (`discord:tams-test-1..3`, `telegram:tams-test-1..3`, `r2:tams-r2-1`).

| Route | Upload | Download | SHA-256 verified | Client ms | Relay ms | Upstream ms | DL client ms | Cleanup deleted |
|---|---|---|---|---:|---:|---:|---:|---|
| `discord:tams-test-1` | `200 OK` | `200 OK` | **`True`** | `1198.05` | `555.0` | `555.0` | `805.11` | **`True`** (`200`) |
| `telegram:tams-test-1` | `200 OK` | `200 OK` | **`True`** | `1497.30` | `730.0` | `730.0` | `1437.12` | **`True`** (`200`) |
| `r2:tams-r2-1` | `200 OK` | `200 OK` | **`True`** | `1932.41` | `1263.0` | `1263.0` | `653.20` | **`True`** (`200`) |

- **Live R2 idempotency check:** `replay_ok=True`, **`replayed=True`**, `same_remote_id=True`, **`conflict_status=409` (`conflict_rejected_409=True`)**.

---

## Guarantee Verification Matrix

| Guarantee | Simulation | Local HTTP | Authorized Live WAN | Notes |
|---|---|---|---|---|
| Parent `trace_id` + distinct `attempt_id` + monotonic timing | — | **PASS** | **PASS** (1st-attempt live headers verified) | Detailed exports gated behind `/api/admin/traces` (`401` unauth). |
| Redaction of secrets, URLs, and local paths in traces | — | **PASS** | **PASS** | `assert_trace_export_clean()` enforced on export. |
| Lost-ack replay produces 1 logical placement (Python relay + SQLite) | — | **PASS** | N/A | Tested with restart via on-disk `receipts.db`. |
| R2 idempotent replay + `409` conflict (Cloudflare Worker) | — | **PASS** (Node mock) | **PASS** | Durable across isolate restarts via R2 `customMetadata`. |
| Discord/Telegram cross-restart idempotency (Worker) | — | Per-isolate only | Not claimed | Honestly documented: no durable external receipt DB on Worker. |
| Direct irreconcilable provider records `uncertain_uploads` | — | **PASS** | N/A | Separate from confirmed `remote_refs` in `manifest.json`. |
| Fair DRR prevents small-file starvation behind large file | — | **PASS** | N/A | `−78.8%` to `−85.1%` first-progress latency; `−24.8%` to `−71.6%` completion time. |
| Concurrent fairness preserves pause/resume/cancel & worker caps | — | **PASS** | N/A | Zero duplicate chunk commits; exact SHA-256 downloads verified. |

---

## `requirements-lock.txt` & Updated `dist/` Bundle

- **`requirements-lock.txt`:** All **18** runtime package pins matched `.venv` exactly (`mismatches={}`). Detected and fixed file encoding from **UTF-16 LE with BOM** to clean **UTF-8 (LF)** for cross-platform tooling compatibility. Build-only packages (`pyinstaller`, `pywebview`, `pythonnet`, and their transitive deps) remain separated in `requirements-build.txt`.
- **Updated `dist/` release artifacts:**
  - Promoted to **both** `dist/tams-desktop-1.2.0-windows-exe-v4/` and canonical `dist/tams-desktop-1.2.0-windows-exe/` (prior `1.0.0`/`1.1.0` ZIP releases preserved untouched).
  - `TAMS.exe`: **`16,885,132` B**, SHA-256 **`78651a64f2e94055a4d5b07dde48961e31adf450a29ad6feafeabb528d80261b`**, `76` TOC entries, `0` forbidden hits, `relay_config.json` embedded pointing to `https://tams-relay.tams-relay-app.workers.dev`.
  - `BUILD_MANIFEST.json`, `SHA256SUMS.txt`, `THIRD_PARTY_LICENSES.txt`, `LICENSE`, and `DISCLAIMER.md` included.

---

## Files Added / Modified

- **Added:** `src/tams/tracing.py`, `src/tams/idempotency.py`, `src/tams/fair_scheduler.py`, `src/tams/fairness_eval.py`, `spikes/run_live_wan_verification.py`, `tests/test_tracing_and_timing.py`, `tests/test_safe_upload_retries.py`, `tests/test_fair_concurrent_scheduling.py`, `docs/networking_improvements_5_7_8_report.md`, and `networking-eval-output/{part5_fairness_benchmark.json,part5_fairness_benchmark.csv,live_wan_verification.json,lost_ack_trace_example.json}`.
- **Modified:** `src/tams/contracts.py`, `src/tams/manifest.py`, `src/tams/diagnostics.py`, `src/tams/adapters/r2_s3_adapter.py`, `src/tams/adapters/relay_adapter.py`, `src/tams/relay_server.py`, `relay/cloudflare-worker/src/worker.js`, `src/tams/multipath_scheduler.py`, `src/tams/ui_service.py`, `tams.spec`, `requirements-lock.txt`, `docs/networking_improvements_report.md`, and `docs/agent_handoff.md`.
