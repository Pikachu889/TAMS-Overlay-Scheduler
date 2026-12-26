# TAMS Project Report Section — Architecture, Networking Concepts & Verified Results

## 1. Architecture

TAMS (Token-Aware Multipath Scheduling) keeps the existing Python core and wraps it in a provider-neutral, crash-safe transfer pipeline:

```mermaid
flowchart LR
    UI["Local Two-Pane UI\n(ui_static.html)"] --> SVC["Local Transfer Service\n(ui_service.py + SQLite History)"]
    SVC --> STORE["Streaming Chunk Store\n(local_store.py + SHA-256)"]
    SVC --> SCHED["Multipath Scheduler\n(multipath_scheduler.py: TAMS / RR)"]
    STORE <--> MF["Authoritative Local Manifest\n(manifest.py, schema v1.0)"]
    SCHED --> D["DiscordWebhookAdapter\n(tams-test-1..3, 8 MiB cap)"]
    SCHED --> R2["CloudflareR2Adapter\n(SigV4 S3, 16 MiB cap)"]
    SCHED --> TG["TelegramBotAdapter\n(tams-test-1..3, 15 MiB cap)"]
```

- The **local `manifest.json`** is the authoritative catalog for chunk ordering, byte offsets, per-chunk and whole-file SHA-256 digests, transfer state, and secret-free remote references.
- Remote objects are **transport references only** — no API tokens, webhook URLs, or signed URLs are stored in manifests, logs, or SQLite history.
- Every transfer executes streaming I/O with atomic temp-file writes (`flush` + `fsync` + `os.replace`).

## 2. Computer Networks Concepts Demonstrated

1. **Multipath transport:** Format-agnostic binary payloads are sliced into indexed chunks and striped across heterogeneous destinations spanning multiple providers (`discord`, `r2`, and modeled `telegram` routes).
2. **Scheduling under asymmetric & heterogeneous rate limits:** TAMS parses `X-RateLimit-*` / `Retry-After` (Discord), JSON `parameters.retry_after` (Telegram), and handles routes that omit rate-limit headers (Cloudflare R2). Per-destination and global cooldowns are tracked separately; HTTP 429 triggers cooldown + rerouting rather than failing the transfer.
3. **End-to-end reliability (SHA-256):** Every chunk is hashed before upload and verified after download; the reassembled file is moved atomically into place only when exact byte length and whole-file SHA-256 match `manifest.json`.
4. **Crash-safe resumability:** Per-chunk atomic manifest updates record `remote_refs` as each chunk succeeds, allowing an interrupted transfer to resume without re-uploading completed chunks.

## 3. Verified Quantitative Results

All numbers below come strictly from saved project runs (no fabricated values). **Uploaded**, **downloaded**, and **hash-verified** bytes are reported separately.

| Benchmark / Case | Mode | Uploaded (B) | Downloaded (B) | Verified (B) | Time (s) | Upload (Mbps) | 429s / Reroutes | SHA-256 OK |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| Local streaming (`256 MiB`, 18 × 15 MiB chunks) | `local` | — | — | 268,435,456 | split 2.51 / join 2.17 | — | — | **True** |
| Local streaming (`2.0 GiB`, 137 × 15 MiB chunks) | `local` | — | — | 2,147,483,648 | split 22.48 / join 15.62 | — | — | **True** |
| `mock_rr_429` (6 routes, static RR) | `mock` | 1,048,576 | 1,048,576 | 1,048,576 | 0.720 | 15.77 | 3 / 3 | **True** |
| `mock_tams_429` (6 routes, TAMS) | `mock` | 1,048,576 | 1,048,576 | 1,048,576 | 0.277 | 103.06 | 1 / 1 | **True** |
| `live_boundary_1mib` (Discord + R2) | `live` | 1,048,576 | 1,048,576 | 1,048,576 | 2.653 | 6.53 | 0 / 0 | **True** |
| **`live_headline_12mib_resume` (Discord + R2, interrupted at 10/24 & resumed)** | **`live`** | **12,582,912** | **12,582,912** | **12,582,912** | **17.166** | **12.21** | **0 / 0** | **True** |

*Observed provider asymmetry (Phase 3 live Discord spike):* Uploading **8 MiB** took **3.87 s** (~17.35 Mbps) while downloading the same **8 MiB** from Discord CDN took **59.50 s** (~1.13 Mbps).

*Source artifacts:* [matrix_results.csv](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase8-output/matrix_results.csv), [phase8_summary.png](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/phase8-output/phase8_summary.png), [phase3_capability_matrix.md](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/docs/phase3_capability_matrix.md).

## 4. Honest Limitations

- **Chat platforms are not designed for storage:** Discord and Telegram offer no long-term retention guarantee, no storage SLA, and carry ToS ambiguity for automated bulk storage. TAMS is a bounded computer-networks course prototype demonstrating *transport, scheduling, reliability, and resumability* in team-owned channels.
- **Telegram network block:** From Pakistan, `api.telegram.org:443` returned `ConnectTimeout` (`TcpTestSucceeded: False`). Live dual-provider runs used **Discord + Cloudflare R2**; the 6-route **Discord + Telegram** matrix was verified in `mock` mode.
- **Per-platform caps & headers:** Telegram hosted `getFile` caps downloads at 20 MB (provisional 15 MiB chunk size); Discord webhooks are tested at 8 MiB; Cloudflare R2 does not emit `X-RateLimit-Remaining` on normal `200 OK` responses, so header-based schedulers naturally bias toward known-quota routes after probing.
- **Live 429s:** Phase 8 live runs stayed within gentle educational usage (`0` live 429s); cooldown/reroute behavior is demonstrated deterministically in `mock_rr_429` vs `mock_tams_429`.
