# TAMS Backend Relay Deployment Guide

To give standalone `TAMS.exe` users zero-setup access to **Discord**, **Telegram**, and **Cloudflare R2** **without ever exposing your credentials**, deploy either the **Cloudflare Worker** or the **Python Relay Server**. Both implement the exact same `/v1/*` protocol consumed by [RelayProviderAdapter](../src/tams/adapters/relay_adapter.py).

## Why a Relay Instead of Embedding `config.json`?

Any secret embedded or encrypted inside a downloadable desktop `.exe` can be extracted from memory, PyInstaller archives, or local HTTPS traffic. Keeping credentials strictly on a server-side relay ensures:
- `TAMS.exe` stays **100% secret-free**.
- Multipath scheduling (`discord:*`, `r2:*`, `telegram:*`), per-route chunk limits, and `429 Retry-After` cooldowns continue to work end-to-end.
- Hosting the relay outside restricted networks also lets **Telegram** forwarding work even when local clients cannot reach `api.telegram.org`.

## Option A — Cloudflare Worker (Recommended Free Tier)

1. See [relay/cloudflare-worker/README.md](../relay/cloudflare-worker/README.md).
2. Configure `[[r2_buckets]]` in `wrangler.toml`, set secrets with `wrangler secret put`, and run `npx wrangler deploy`.
3. Add a Cloudflare WAF Rate Limiting rule if exposing an open demo endpoint.

## Option B — Python Relay Server (Local / Docker / Render / Fly.io)

1. See [relay/python-server/README.md](../relay/python-server/README.md).
2. Run locally with `--config config.json` or build `relay/python-server/Dockerfile` and pass credentials via server environment variables.

## Connecting `TAMS.exe` to Your Relay

`TAMS.exe` resolves the relay URL in order:
1. `TAMS_RELAY_URL` environment variable
2. **Preferences → Backend Relay URL** (`tams_settings.json`, non-secret URL only)
3. Optional build-time `relay_config.json` embedded via:
   ```powershell
   .\.venv\Scripts\python.exe scripts/build_windows_exe.py --relay-url https://tams-relay.<your-subdomain>.workers.dev
   ```

*(If your relay sets `RELAY_ACCESS_TOKEN`, set `TAMS_RELAY_TOKEN` in the client environment or `<data_dir>\.env`; tokens are never stored in `tams_settings.json`.)*
