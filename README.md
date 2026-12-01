# TAMS: Token-Aware Multipath Scheduling

TAMS is an application-layer scheduler experiment for sending payload chunks across multiple rate-limited HTTP webhook endpoints. It compares a static Round-Robin (RR) baseline with a token-aware scheduler that uses observed rate-limit information to manage endpoints and retry chunks after HTTP 429 responses.

> **Current scope:** The experiment generates an in-memory payload and sends its chunks as webhook attachments. It does not yet accept an arbitrary user-selected file or retrieve and reassemble uploaded chunks into the original file. A successful HTTP response confirms that the endpoint acknowledged the request; it does not prove later retrieval or byte-for-byte reconstruction.

## Project status

- **Phase 1 — Infrastructure and endpoint setup:** Complete. Three isolated Discord test channels/webhook endpoints were configured for the experiment.
- **Phase 2 — Modular pipeline:** Complete. The chunker, endpoint adapter, RR baseline, TAMS scheduler, SQLite telemetry, experiment runner, and plotting script are implemented. Offline mocked validation checks passed.
- **Phase 3 — Live pilot:** Complete. Live webhook pilot output and CSV/SQLite telemetry are saved in `phase3-pilot-2026-11-30` and `phase3-main-2026-11-30-a`.
- **Phase 4 — Analysis:** Complete for the saved 10-run data. Charts and a summary table are in `phase4-output/`.
- **Next work:** Improve and evaluate scheduler behavior under controlled rate limiting, then implement user-selected file input and verified reassembly as future extensions.

## Requirements and safe setup

- Python 3.10 or later.
- Dependencies listed in `requirements-lock.txt`.
- For live runs only: three Discord webhook URLs for isolated test channels.

Create and activate a virtual environment, then install the locked dependencies:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-lock.txt
```

Prepare local configuration by copying `config.example.json` to `config.json`, then put the three webhook URLs into the local file. Keep the actual URLs private: `config.json` is ignored by Git. Do not paste webhook URLs into chat, screenshots, reports, or commits. The example file contains placeholders only.

The repository `.gitignore` excludes `config.json`, `.env`, `.venv/`, SQLite databases, and `results_*.csv`. Before committing, check that no real webhook URLs or generated sensitive data are staged.

## Run the experiment

### Offline mocked mode (safe default)

Without `--live`, the runner uses an in-process simulated transport and does not contact Discord:

```powershell
python .\run_experiment.py --scheduler both --runs 2 --payload-mb 1 --chunk-kb 256 --output-dir .\offline-output
```

### Live RR vs. TAMS experiment

The command used for the saved 10-run comparison is:

```powershell
.\.venv\Scripts\python.exe .\run_experiment.py --scheduler both --runs 10 --payload-mb 25 --chunk-kb 512 --workers 6 --cooldown 10 --output-dir .\phase3-main-2026-11-30-a --live
```

`--live` sends real requests to the configured webhooks. Run it only when the local configuration is correct and the test channels are intended to receive the attachments. The run writes scheduler-specific CSV files and a local SQLite telemetry database in the output directory.

For this run, `25 MB` in the script corresponds to 25 MiB (26,214,400 bytes), divided into fifty 512 KiB chunks. Each scheduler completed all 50 chunks in each of 10 runs.

## Analyze the saved CSV data

Generate the Phase 4 charts and summary table from the Phase 3 CSV exports:

```powershell
python .\plot_results.py --rr-csv .\phase3-main-2026-11-30-a\results_rr.csv --tams-csv .\phase3-main-2026-11-30-a\results_tams.csv --output-dir .\phase4-output
```

This creates:

- `phase4-output/cumulative_transfer.png` — cumulative acknowledged payload over elapsed time across all runs.
- `phase4-output/request_outcomes.png` — HTTP 2xx and HTTP 429 request counts.
- `phase4-output/summary_comparison.csv` — mean and sample standard deviation for the reported metrics.

## Initial 10-run results

| Metric (mean +/- sample SD) | Round-Robin | TAMS |
| --- | ---: | ---: |
| Goodput (Mbps) | 9.57 +/- 0.53 | 9.51 +/- 0.51 |
| Transfer time (s) | 21.97 +/- 1.39 | 22.11 +/- 1.31 |
| HTTP 429 penalty rate | 0.00 +/- 0.00% | 0.97 +/- 1.64% |
| HTTP 2xx / HTTP 429 requests | 500 / 0 | 500 / 5 |

In this dataset both schedulers completed every chunk, but TAMS recorded five rate-limit responses while RR recorded none. The averages show no clear TAMS performance gain in this setup. These are preliminary measurements from one configuration, not a general performance claim.

Goodput is calculated from payload bytes acknowledged by HTTP 2xx responses divided by elapsed transfer time. It does not measure remote retrieval, persistent storage, or successful reconstruction. The live test also did not capture every Discord rate-limit header (including `X-RateLimit-Scope`), which limits diagnosis of the five 429 responses.

## Implementation map

```text
src/tams/
  __init__.py
  chunker.py          Payload creation, chunk segmentation, reconstruction checks
  endpoints.py        Webhook configuration, HTTP adapter, rate-limit parsing
  baseline_rr.py      Static Round-Robin baseline
  tams_scheduler.py   Token-aware endpoint scheduling and retry handling
  telemetry.py        SQLite request-event logging and CSV export
run_experiment.py     Offline or explicitly enabled live experiments
plot_results.py       Input validation, metrics, and charts
config.example.json   Safe configuration template with placeholders
requirements-lock.txt Locked Python dependencies
```

## Project report and source

- Milestone progress report: [`output/pdf/TAMS_Milestone_Progress_Report.pdf`](output/pdf/TAMS_Milestone_Progress_Report.pdf)
- Source repository: [github.com/Pikachu889/TAMS-Overlay-Scheduler](https://github.com/Pikachu889/TAMS-Overlay-Scheduler)

Team: Abdul Rafay (CMS 556064) and Ahmed Ibrahim (CMS 577476).
