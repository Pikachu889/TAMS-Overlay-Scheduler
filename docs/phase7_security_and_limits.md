# TAMS Phase 7 — Robustness, Security & Provider Limits

## 1. Hardening Measures Implemented

| Area | Module(s) | Protection |
| --- | --- | --- |
| **Path & filename validation** | [security.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/security.py), [ui_service.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_service.py) | `sanitize_filename` rejects `..`, `/`, `\`, null bytes, control characters, and Windows reserved names (`CON`, `NUL`, `COM1..9`, etc.). `resolve_safe_child` verifies resolved paths remain strictly inside the staging directory. |
| **Concurrency caps** | [security.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/security.py), [multipath_scheduler.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/multipath_scheduler.py) | Global worker count clamped to `MAX_GLOBAL_WORKERS = 16`; per-provider concurrency bounded by `asyncio.Semaphore(MAX_PER_PROVIDER_WORKERS = 6)`. |
| **Atomic writes & cleanup** | [local_store.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/local_store.py), [transfer_engine.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/transfer_engine.py) | Manifests, chunks, and reassembled output files are written to temporary files, flushed + `fsync`ed, and moved into place with `os.replace`. On cancellation or error, `.tmp` / `.assembling` files are deleted immediately and destination files are never overwritten. |
| **Secret & error redaction** | [security.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/security.py), [ui_service.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/ui_service.py), all adapters | `redact_secrets` strips Discord webhook URLs, Telegram bot URLs/tokens, `Bearer`/`Bot` headers, AWS SigV4 credentials/signatures, and caller-supplied values before storing or displaying errors. Manifest serialization recursively rejects credential-like keys and embedded provider URLs. |
| **Malformed manifest handling** | [local_store.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/src/tams/local_store.py) | `load_manifest` catches unreadable or corrupt JSON and raises `IntegrityError` with line/column details without crashing or overwriting the file on disk. |
| **No file contents in logs** | All modules | Only chunk IDs, byte counts, latencies, status codes, rate-limit metadata, and SHA-256 hashes are logged or persisted in SQLite. |

## 2. Honest Provider Access & Retention Limits (for Course Report)

- **Discord (Webhook):** Chat platform — **not designed for storage**. Attachment URLs are signed/time-limited; TAMS performs a fresh `GET /messages/{id}` lookup via webhook before downloading. No SLA, no long-term retention, and no durability guarantee. Bot token listing/history requires server invite + `View Channel` and `Read Message History`. Live-verified at 8 MiB chunk size.
- **Telegram (Bot API):** Chat platform — **not designed for storage**. Hosted Bot API caps `getFile` downloads at **20 MB** (provisional chunk size: 15 MiB) and has no arbitrary channel-history listing endpoint. In Pakistan, `api.telegram.org:443` was unreachable (`ConnectTimeout` / `TcpTestSucceeded: False`); adapter is verified via mocked tests.
- **Cloudflare R2 (S3-compatible):** Object storage designed for durability, using SigV4 credentials stored strictly in local gitignored `config.json`. Does not emit `X-RateLimit-Remaining` headers on normal `200 OK` responses, so header-driven schedulers must handle unknown-quota routes explicitly. Live-verified for all 5 CRUD operations (`upload`, `lookup`, `list_objects`, `download`, `delete`).
- **General rule:** The local `manifest.json` is the authoritative catalog; remote objects are transport references only.
