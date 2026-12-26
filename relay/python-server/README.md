# TAMS Python Relay Server

Containerized or local Python implementation of the shared `/v1/*` relay protocol ([src/tams/relay_server.py](../../src/tams/relay_server.py)). Reuses `DiscordWebhookAdapter`, `TelegramBotAdapter`, and `CloudflareR2Adapter` directly so credentials stay strictly server-side.

## Run Locally

```powershell
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m tams.relay_server --config config.json --host 127.0.0.1 --port 8790
```

Then set **Preferences → Backend Relay URL** in TAMS Desktop to `http://127.0.0.1:8790` and click **Check Relay**.

## Deploy via Docker (Render / Fly.io / Railway / VPS)

```bash
docker build -f relay/python-server/Dockerfile -t tams-relay .
docker run -p 8790:8790 \
  -e TAMS_DISCORD_WEBHOOKS='["https://..."]' \
  -e TAMS_R2_ENDPOINT_URL='https://...' \
  -e TAMS_R2_BUCKET='your-bucket' \
  -e TAMS_R2_ACCESS_KEY_ID='...' \
  -e TAMS_R2_SECRET_ACCESS_KEY='...' \
  -e RELAY_RATE_LIMIT_RPM=120 \
  tams-relay
```

Optional environment variables:
- `TAMS_TELEGRAM_TOKEN`, `TAMS_TELEGRAM_CHAT_IDS` (JSON object)
- `RELAY_ACCESS_TOKEN` (if set, clients must supply `TAMS_RELAY_TOKEN` matching this value)
- `RELAY_MAX_CHUNK_BYTES` (default `16777216`)
