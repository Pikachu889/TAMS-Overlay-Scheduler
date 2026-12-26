# TAMS Phase 0 Specification — Project Framing

**Status:** Draft (Phase 0 Deliverable)  
**Project:** TAMS (Token-Aware Multipath Scheduling) — Computer Networks Course Prototype  
**Stack:** Existing Python TAMS core (`src/tams/`, `httpx`, SQLite telemetry); no stack change.  
**Team:** Abdul Rafay (CMS 556064), Ahmed Ibrahim (CMS 577476)

## 1. File-Size Targets & Demo Scenario

- **Primary file-size target (medium range):** Focused on **medium** transfers (~25–100 MiB) for iterative development, rate-limit experiments, and comparison runs (note: the prior Discord-only pilot in `phase3-main-2026-11-30-a` used 25 MiB payloads in 512 KiB chunks).
- **Supporting range:** Tiny/boundary files (0 B, 1 B, chunk-boundary sizes) for integrity checks, with streaming I/O kept in design so multi-hundred-MB to low-single-digit GB files remain feasible without loading whole files into memory.
- **Headline demo scenario:** Transfer a **single large file** (e.g., ~100–500 MiB; exact file selected by the team during evaluation, with low-single-digit GB as an optional stretch) across both Discord and Telegram destinations, **interrupt and resume mid-transfer**, retrieve all chunks, reassemble by index with the original filename/extension preserved, and mark the transfer **verified** only when size and whole-file SHA-256 match the local manifest.

## 2. Authorized Destinations (Aliases Only — Zero Secrets)

All destinations are **team-owned test channels** accessed exclusively via documented official Bot/Webhook APIs (no self-bots or personal user-account automation). No URLs, tokens, or chat IDs appear in this spec, manifests, logs, or reports.

| Provider | Alias | Auth Type | Current Local Setup Status |
| --- | --- | --- | --- |
| Discord | `tams-test-1` | Webhook (upload); Bot token (planned Phase 3) | Webhook configured in gitignored `config.json` |
| Discord | `tams-test-2` | Webhook (upload); Bot token (planned Phase 3) | Webhook configured in gitignored `config.json` |
| Discord | `tams-test-3` | Webhook (upload); Bot token (planned Phase 3) | Webhook configured in gitignored `config.json` |
| Telegram | `tams-test-1` | Bot API token | 1 bot token present in `config.json`; chat/channel ID field not yet added |
| Telegram | `tams-test-2` | Bot API token | 1 bot token present in `config.json`; chat/channel ID field not yet added |
| Telegram | `tams-test-3` | Bot API token | 1 bot token present in `config.json`; chat/channel ID field not yet added |

*Config readiness note:* As of Phase 0 inspection, both `config.json` and `config.example.json` are missing a comma between the `webhooks` array and `"telegram-bot-api"`, which must be fixed before live API parsing in Phase 3+.

## 3. Initial Per-Provider Chunk Sizes (Provisional)

Both values are **provisional** starting points and must be empirically validated and tuned in **Phase 3**.

| Provider | Initial Chunk Size | Rationale |
| --- | --- | --- |
| Telegram | **15 MiB** (15,728,640 B) | Sized conservatively below the hosted Bot API `getFile` **20 MB download cap** (not the 50 MB send cap). |
| Discord | **8 MiB** (8,388,608 B) | Conservative initial cap per webhook request to avoid payload rejections pending live verification. |

## 4. Intended Retrieval Path per Provider

- **Telegram:** Official Bot API **`getFile`** (followed by HTTPS download via the returned file path) using the team's bot token.
- **Discord:** Planned **official Discord Bot token** retrieval path (bot created and added to `tams-test-1` through `tams-test-3` in **Phase 3**), since webhook-only access is not assumed sufficient for reliable message/attachment listing and retrieval.

## 5. Report Claims, Scope Boundary & Metrics

- **Networking concepts demonstrated:**
  1. **Multipath transport** — striping/distributing indexed chunks across 6 authorized destinations spanning 2 heterogeneous providers.
  2. **Scheduling under asymmetric rate limits** — parsing `Retry-After` / `X-RateLimit-*` (Discord) and `retry_after` (Telegram), applying cooldowns, and rerouting active chunks to healthy destinations.
  3. **End-to-end reliability** — per-chunk and whole-file SHA-256 verification before marking any transfer complete.
  4. **Resumability** — durable local manifest state so an interrupted transfer resumes without re-uploading verified/completed chunks.
- **Explicit scope boundary:** Discord and Telegram are **not designed for storage**. TAMS is a course prototype demonstrating *transport, scheduling, and reliability* over chat APIs — it makes no claim of long-term retention, durability, privacy, or SLA availability. The local manifest is authoritative; remote messages are transport references.
- **Metric separation:** Every evaluation and report must separately report **bytes uploaded**, **bytes downloaded**, and **hash-verified bytes** (alongside mode: mock vs. live, duration, 429 counts, and reroute counts).
- **Secrets hygiene:** Tokens, webhook URLs, and credentials stay strictly in local ignored config/OS secret storage and are never written to code, specs, manifests, logs, or reports.

## 6. Open Questions Flagged for Phase 3 Validation

1. **Discord bot creation & retrieval:** Create the official Discord bot, grant minimal channel permissions on `tams-test-1..3`, and verify attachment listing/download/delete mechanics versus webhook-only upload.
2. **Effective payload limits:** Confirm exact max accepted chunk size for both Discord (8 MiB target) and Telegram hosted `getFile` (15 MiB target; verify MB vs. MiB boundary).
3. **Rate-limit scope & headers:** Empirically capture Discord `X-RateLimit-*` (including `X-RateLimit-Scope`) and Telegram 429 `retry_after` behavior — specifically per-destination vs. shared/bot-global limits.
4. **Telegram destination mapping:** Define how `tams-test-1..3` chat/channel identifiers are supplied in local config (and fix the missing comma in `config.json` / `config.example.json`).
5. **Retrieval link expiration / retention:** Confirm whether Discord attachment URLs expire or require fresh bot-fetched URLs during delayed retrieval, and confirm Telegram `file_id` reuse behavior across restarts.

## 7. Exit Check

- [x] One-page spec covers targets, aliases, provisional chunk sizes, retrieval paths, and report claims/scope boundary.
- [x] Open questions explicitly flagged for Phase 3.
- [x] Zero secrets, URLs, or fabricated measurements included.
- [ ] Human approval to close Phase 0 and proceed to Phase 1.
