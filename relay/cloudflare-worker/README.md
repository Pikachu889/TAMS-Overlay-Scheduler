# TAMS Cloudflare Worker Relay

Deploy this zero-dependency Worker to keep Discord webhooks, Telegram credentials, and Cloudflare R2 access strictly on Cloudflare's edge while letting `TAMS.exe` stay 100% secret-free.

**Live deployed URL:** `https://tams-relay.tams-relay-app.workers.dev` (R2 bucket `tams` bound as `TAMS_BUCKET`).

## Quick Deploy

1. Uncomment the `[[r2_buckets]]` block in `wrangler.toml` and set your bucket name.
2. Add your secrets via Wrangler (never commit them):
   ```powershell
   cd relay/cloudflare-worker
   npx wrangler secret put DISCORD_WEBHOOKS_JSON      # e.g. ["https://discord.com/api/webhooks/..."]
   npx wrangler secret put TELEGRAM_TOKEN             # optional
   npx wrangler secret put TELEGRAM_CHAT_IDS_JSON     # optional, e.g. {"tams-test-1":"-100..."}
   npx wrangler secret put RELAY_ACCESS_TOKEN         # optional; leave unset for open quota-limited demo
   ```
3. Deploy:
   ```powershell
   npx wrangler deploy
   ```
4. Pair with `TAMS.exe` (zero user config needed):
   - Either paste the Worker's `https://...workers.dev` URL into **Preferences → Backend Relay URL**,
   - Or rebuild `TAMS.exe` with that **public** URL baked in as default (zero secrets bundled):
     ```powershell
     .\.venv\Scripts\python.exe scripts/build_windows_exe.py --relay-url https://tams-relay.<your-subdomain>.workers.dev
     ```

> **Rate-limiting note:** The in-memory isolate limiter is best-effort. For public demos, also add a Cloudflare WAF Rate Limiting rule on your Worker route.
