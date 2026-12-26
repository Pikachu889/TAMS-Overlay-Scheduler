# Configuration & Secret Rotation Guide

> **Secrets hygiene rule:** Never paste real webhook URLs, bot tokens, or S3 secret keys into Git commits, issues, chat logs, screenshots, manifests, or reports. `config.json` and `.env` are excluded by `.gitignore`.

## 1. Local Configuration (`config.json`)

Copy [config.example.json](file:///c:/Users/login/Desktop/TAMS-Overlay-Scheduler/config.example.json) to `config.json` in the repository root and replace placeholders locally:

| Key | Format | Purpose |
| --- | --- | --- |
| `webhooks` | `list[str]` (3 items) | Discord webhook URLs for team-owned test channels `tams-test-1..3` |
| `discord-application-id` | `list[str]` (1 item) | Discord Application ID |
| `discord-public-key` | `list[str]` (1 item) | Discord Application Public Key |
| `discord-bot-token` | `list[str]` (1 item) | Official Discord bot token (optional for webhook readback; needed for channel history listing once invited) |
| `telegram-bot-api` | `list[str]` (1 item) | Official Telegram Bot API token (from `@BotFather`) |
| `telegram-chat-ids` | `dict[str, str]` | Mapping of `tams-test-1..3` to negative `-100...` supergroup/channel IDs |
| `cloudflare-r2` | `dict[str, str]` | `{ endpoint_url, bucket, access_key_id, secret_access_key, region }` for SigV4 S3-compatible R2 calls |

For offline/mock demos and unit tests, no live credentials are required.

## 2. Secret Rotation Procedures

1. **Discord Webhook URLs (`webhooks`):** Open channel settings → Integrations → Webhooks → delete the old webhook, create a new one, and update `config.json`.
2. **Discord Bot Token (`discord-bot-token`):** Discord Developer Portal → Application → Bot → **Reset Token**, then update `config.json`.
3. **Telegram Bot Token (`telegram-bot-api`):** Message `@BotFather` → `/revoke` → select your bot → copy the newly issued token into `config.json`.
4. **Cloudflare R2 S3 Keys (`cloudflare-r2`):** Cloudflare Dashboard → R2 → Manage R2 API Tokens → revoke the old token, generate a new scoped Object Read & Write token, and update `access_key_id` and `secret_access_key` in `config.json`.

After rotating any credential:
- Re-run `.\.venv\Scripts\python.exe -m unittest discover -s tests -v` to confirm mocked checks pass.
- Re-run the relevant live spike (`spikes/discord_spike.py`, `spikes/telegram_spike.py`, or `spikes/live_r2_and_discord_dual.py`) only on team-owned test destinations.

## 3. Admin Workspace Authentication Environment Variables

The User workspace (`Upload`, `Library`, `Transfers`, `Activity`, `Storage`, `Settings`) stays open without an account. Standalone builds include a built-in salted PBKDF2-SHA256 hash verifier for `admin` (no plaintext password is stored in source or the packaged bundle). Setting `TAMS_ADMIN_USERNAME` and `TAMS_ADMIN_PASSWORD_HASH` (or `TAMS_ADMIN_PASSWORD`) via `.env` (auto-loaded by `run_server()` and `tams.launcher`), `scripts/setup_admin.py`, or process env overrides the built-in default; setting `TAMS_ADMIN_USERNAME=` disables Admin access (fail-closed: HTTP `503` on login, `401` on protected endpoints).

| Variable | Required | Purpose |
| --- | --- | --- |
| `TAMS_ADMIN_USERNAME` | Optional | Overrides the built-in `admin` username; set empty (`TAMS_ADMIN_USERNAME=`) to disable Admin access. |
| `TAMS_ADMIN_PASSWORD_HASH` | Optional | Overrides the built-in salted PBKDF2-SHA256 hash (`pbkdf2_sha256$<iter>$<salt_hex>$<digest_hex>`). |
| `TAMS_ADMIN_PASSWORD` | Fallback | Plaintext password env var used only if `TAMS_ADMIN_PASSWORD_HASH` is unset. |
| `TAMS_ADMIN_SESSION_TTL_SECONDS` | Optional | Server-side session lifetime in seconds (default `28800`, clamped `60..604800`). |
| `TAMS_HOST` | Optional | Default server bind host (`0.0.0.0` to accept LAN/proxy connections, `127.0.0.1` local-only). |
| `TAMS_TRUST_PROXY_HEADERS` | Optional | Default `1` (enabled out of the box for standalone desktop builds without `.env`; set to `0` to disable). Reads `CF-Connecting-IP`, `True-Client-IP`, `X-Real-IP`, `X-Forwarded-For`, and geo headers (`X-TAMS-Coarse-Location`, `CF-IPCity`/`CF-Region`/`CF-IPCountry`, `X-Vercel-IP-*`, `X-Geo-*`). |
| `TAMS_GEOIP_LOOKUP` | Optional | Default `1` (enabled out of the box without `.env`; set to `0` to disable). Enables cached coarse IP geolocation (city/region/country only; extra fields discarded). |
| `TAMS_RESOLVE_LOOPBACK_IP` | Optional | Default `1` (enabled out of the box without `.env`; set to `0` to disable). Resolves loopback (`127.0.0.1`) visits to the host's public IP and coarse location when GeoIP lookup is enabled. |
| `TAMS_ENV_FILE` | Optional | Override path to an explicit local `.env` file. |

Run the setup script to create/update your local gitignored `.env` with a salted PBKDF2-SHA256 hash (no plaintext password written to disk):

```powershell
.\.venv\Scripts\python.exe scripts\setup_admin.py --username admin --generate --force
```

Or enter your own password interactively:

```powershell
.\.venv\Scripts\python.exe scripts\setup_admin.py --username admin --force
```

Admin sessions are stored in memory only (restarting the server signs out active Admin sessions) and issued via `HttpOnly; SameSite=Strict` cookies. To rotate Admin credentials, re-run `scripts/setup_admin.py --force` (or update `TAMS_ADMIN_PASSWORD_HASH`) and restart the service.

### Minimal Guest Activity Logging Scope

When an unauthenticated guest accesses the web UI (`/`, `/index.html`, or key User API endpoints), the server records **only** `ip` (real client IP with IPv4-mapped IPv6 normalization and optional trusted-proxy extraction), coarse `device_name` (OS + browser label parsed from `User-Agent`, never the raw string), coarse `location` (city/region/country from trusted proxy headers or cached coarse IP geolocation when enabled), and `last_seen_at` for display order. Filenames, file contents, cookies, raw headers, raw `User-Agent` strings, lat/lon coordinates, ISP/ASN, screen resolution, GPS coordinates, and browsing history are never stored.
