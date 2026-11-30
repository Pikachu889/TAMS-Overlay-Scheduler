# TAMS: Token-Aware Multipath Scheduling for Rate-Limited Overlay Networks

## Project Purpose

Modern distributed applications often tunnel data through third-party HTTP/REST APIs (such as Discord webhooks), effectively building Application-Layer Overlay Networks. Standard Transport Layer (L4) schedulers are "application-blind" to Layer 7 (L7) server-side rate limits. When concurrent data chunks exhaust an endpoint's token quota, the server returns `HTTP 429 Too Many Requests`. Naive multipath schedulers stall on these blocked routes, causing severe **Head-of-Line (HoL) blocking** and leaving healthy API paths idle.

**TAMS** is an L7 scheduler designed to solve this. It actively tracks virtual token buckets via HTTP response headers (`X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset-After`), predictively dispatches binary chunks to the healthiest endpoints, and immediately reroutes `429`-blocked chunks to active parallel endpoints.

## Security & Configuration Note

**Webhook URLs are strictly confidential.** They grant direct posting access to the associated Discord channels.

- Store webhook URLs locally in `config.json` (excluded via `.gitignore`).
- Use `config.example.json` as the template for required fields (`{"webhooks": [...]}`).
- `endpoints.py` restricts all logs, `repr()` output, and telemetry rows to safe labels (`endpoint-1`, `endpoint-2`, ...).

## Project Status

- **Phase 1: Infrastructure & Endpoint Setup — Complete**
  - [x] Isolated Discord channels and webhook URLs configured in local `config.json`.
  - [x] `.gitignore` configured to exclude `config.json`, `.venv/`, `.env`, `*.db`, and `results_*.csv`.
- **Phase 2: Modular Python Software Pipeline — Complete**
  - [x] `src/tams/chunker.py`: In-memory payload generation (deterministic or `os.urandom`) and fixed-size segmentation with lossless reconstruction checks.
  - [x] `src/tams/endpoints.py`: Reusable `httpx.AsyncClient` multipart adapter with rate-limit header & 429 `retry_after` parsing.
  - [x] `src/tams/baseline_rr.py`: Static Round-Robin baseline (`chunk_id % num_endpoints`) reproducing HoL blocking on `429`.
  - [x] `src/tams/tams_scheduler.py`: `EndpointPool` (`asyncio.Lock`) + `DispatchDeque` (`collections.deque` + `asyncio.Condition`) for predictive dispatch and front-of-queue `429` rerouting.
  - [x] `src/tams/telemetry.py`: SQLite `request_events` logger and CSV exporter (`results_rr.csv`, `results_tams.csv`).
  - [x] `run_experiment.py`: Experiment runner (defaults to isolated offline `SimulatedTokenBucketTransport`; requires `--live` for real webhooks).
  - [x] `plot_results.py`: Schema-validated Phase 4 metrics & 300-DPI visualization entry point.

*(Next up: Phase 3 — Running controlled live experiments with `--live` and generating Phase 4 visualizations.)*

## Usage

### 1. Offline Mocked Validation (Default)
`run_experiment.py` defaults to an offline token-bucket simulator whose state is reset before every run so runs do not bleed state into each other:

```bash
python run_experiment.py --runs 2 --payload-mb 1 --chunk-kb 256
```

### 2. Live Controlled Experiments (Phase 3)
Pass `--live` explicitly to send real `multipart/form-data` requests to the webhooks in `config.json` (with a cooldown between runs so Discord token buckets reset):

```bash
python run_experiment.py --live --runs 10 --payload-mb 25 --chunk-kb 512 --workers 6 --cooldown 5.0
```

### 3. Plotting Results (Phase 4)
After Phase 3 generates `results_rr.csv` and `results_tams.csv`:

```bash
python plot_results.py --rr-csv results_rr.csv --tams-csv results_tams.csv --output-dir figures
```

> **Metric Scope Note:** Upload Goodput (`Mbps`) is calculated from **HTTP 2xx-acknowledged payload bytes** (`total_bytes_acked`) divided by end-to-end transfer duration. It measures upload-plane acknowledgment throughput and does not verify remote storage persistence or post-upload retrieval/reconstruction from Discord.
