# TAMS Phase 3 Capability Matrix — Provider Feasibility Spikes

**Date:** 2026-12-23  
**Spike scripts:** [discord_spike.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/spikes/discord_spike.py), [telegram_spike.py](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/spikes/telegram_spike.py)  
**Secrets policy:** Zero tokens, webhook URLs, signed CDN URLs, or raw chat IDs appear in this document or in spike outputs.

## 1. Per-Provider Capability Matrix

| Capability | Discord (Webhook) | Discord (Bot Token) | Telegram (Bot API) |
| --- | --- | --- | --- |
| **upload** | **LIVE-VERIFIED** — `POST ?wait=true` (`200 OK`, 8 MiB on `tams-test-1`, 64 KiB on `tams-test-2..3`) | Not tested for upload (webhook handles upload) | **BLOCKED** — `api.telegram.org:443` unreachable from this network |
| **lookup (`get_message` / `getFile`)** | **LIVE-VERIFIED** — `GET /messages/{id}` (`200 OK`, 602 ms) for webhook's own messages | **BLOCKED (403)** — valid bot token (`users/@me` `200`, `is_bot=True`), but `code=50001 'Missing Access'` until bot is invited to server with channel read permissions | **BLOCKED** — `api.telegram.org:443` unreachable (`ConnectTimeout`) |
| **list** | **UNSUPPORTED** (webhooks cannot list channel history) | **BLOCKED (403)** — `GET /channels/{id}/messages?limit=5` returned `403 Missing Access` (expected to work once bot is invited) | **UNSUPPORTED** (Bot API has no arbitrary channel history listing method) |
| **download** | **LIVE-VERIFIED** — 8 MiB attachment downloaded via URL from `?wait=true` (`200 OK`, 8,388,608 B, **SHA-256 match = True**, 59,500.8 ms) | **BLOCKED (403)** — pending bot invite & `View Channel` + `Read Message History` | **BLOCKED** — `api.telegram.org:443` unreachable (`ConnectTimeout`) |
| **delete** | **LIVE-VERIFIED** — `DELETE /messages/{id}` (`204 No Content` on `tams-test-1..3`, ~345–361 ms) | Not tested | **BLOCKED** — `api.telegram.org:443` unreachable (`ConnectTimeout`) |
| **Effective chunk size tested** | **8 MiB** (8,388,608 B) accepted & verified | Same attachment path once authorized | **15 MiB** configured in spike (below documented hosted `getFile` 20 MB cap); **not live-verified** |
| **Observed rate-limit headers & scope** | `x-ratelimit-bucket: 3d2712a9e4fe17cc9d3fed4a8e672e5f`, `limit=5`, `remaining=4`, `reset-after=1` (shared route bucket across upload/get/delete; per-webhook destination) | Separate buckets: `users/@me` (`limit=1000`), `get_message` (`limit=5`, `reset-after=1.000`), `list_messages` (`limit=5`, `reset-after=1.000`) | **Not observed live** (network blocked); documented to return HTTP 429 with JSON `parameters.retry_after` |

## 2. Live-Verified Facts (Redacted Outputs)

### Discord — `.\.venv\Scripts\python.exe spikes/discord_spike.py` (exit 0, 1m13s)
- `[bot:users/@me]` `status=200 is_bot=True latency_ms=2007.8` (`x-ratelimit-limit: 1000`, `remaining: 999`, `reset-after: 0.001`)
- `[webhook:upload:tams-test-1:8MiB]` `status=200 latency_ms=3867.9` (`att_size=8388608`, `sha256=2101a24764c57fc3...`, `bucket=3d2712a9...`, `limit=5`, `remaining=4`, `reset-after=1`)
- `[webhook:get_message:tams-test-1]` `status=200 latency_ms=602.3` (`bucket=3d2712a9...`, `limit=5`, `remaining=4`, `reset-after=1`)
- `[download:webhook_url:tams-test-1:8MiB]` `status=200 latency_ms=59500.8 bytes=8388608 sha_match=True sha256=2101a24764c57fc3...`
- `[bot:get_message:tams-test-1..3]` `status=403 code=50001 msg='Missing Access'` (`bucket=d2d6d106...`, `limit=5`, `remaining=4`, `reset-after=1.000`)
- `[bot:list_messages:tams-test-1]` `status=403 count=None` (`bucket=f9f85e74...`, `limit=5`, `remaining=4`, `reset-after=1.000`)
- `[webhook:upload:tams-test-2:64KiB]` `status=200 latency_ms=739.1` (`att_size=65536`, `remaining=4`, `reset-after=1`)
- `[webhook:upload:tams-test-3:64KiB]` `status=200 latency_ms=559.3` (`att_size=65536`, `remaining=4`, `reset-after=1`)
- `[webhook:delete:tams-test-1..3]` `status=204` (`360.8 ms`, `352.2 ms`, `345.0 ms`) — all spike messages cleaned up.

**Key Discord retrieval finding:** Webhook-only readback (`GET /webhooks/{id}/{token}/messages/{msg_id}`) **works** for messages uploaded by that webhook (`?wait=true`), returning fresh message metadata and attachment URL. This means the Discord adapter does **not** strictly require the bot token to retrieve or delete chunks it uploaded, while the bot token remains useful for channel history listing once invited with `View Channel` + `Read Message History`.

**Key Discord download observation:** Downloading 8 MiB from Discord CDN took **59.5 s** (~1.13 Mbps) versus **3.87 s** (~17.35 Mbps) to upload — an important asymmetric throughput measurement for the course report.

## 3. Blocked / Unrun Checks

1. **Telegram live spike** — `.\.venv\Scripts\python.exe spikes/telegram_spike.py` (exit 1, 2m08s): failed at `getMe` with `httpx.ConnectTimeout: _ssl.c:1129: The handshake operation timed out`. Follow-up `Test-NetConnection api.telegram.org -Port 443` returned `TcpTestSucceeded: False` (`149.154.166.110:443`). Re-run `spikes/telegram_spike.py` once on a network with direct access to `api.telegram.org`.
2. **Discord bot readback/listing** — token is valid, but bot returned `403 Missing Access` (`code=50001`). Invite the bot to the test server with `View Channel` + `Read Message History` permissions and re-run `spikes/discord_spike.py` to verify `bot:get_message` and `bot:list_messages`.
3. **Live HTTP 429 burst capture** — no 429 was triggered during single-request feasibility checks; `X-RateLimit-Scope` and Telegram `parameters.retry_after` remain to be captured in Phase 4/5 controlled rate-limit runs.
4. **Telegram chat IDs** — `config.json` updated with leading `-` prefix (`-100...`) matching the user-provided Telegram Web URL format; will be confirmed when `api.telegram.org` is reachable.
