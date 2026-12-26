"""Phase 3 Discord Webhook + Bot API feasibility spike (zero-secret output).

Tests documented official Discord APIs against team-owned test channels:
  - Bot token check (GET /users/@me)
  - Webhook upload with ?wait=true (8 MiB on tams-test-1; 64 KiB on tams-test-2/3)
  - Webhook-only readback (GET /webhooks/{id}/{token}/messages/{msg_id})
  - Bot-token readback (GET /channels/{channel_id}/messages/{msg_id}) + list
  - Attachment download + SHA-256 verification
  - Delete capability check (cleanup)
  - Rate-limit headers (X-RateLimit-*, Retry-After) captured verbatim

Never prints bot tokens, webhook URLs, webhook tokens, or signed CDN URLs.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
DISCORD_API = "https://discord.com/api/v10"

TARGET_8_MIB = 8 * 1024 * 1024
SMALL_PROBE_BYTES = 64 * 1024

_RL_HEADER_KEYS = (
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset-after",
    "x-ratelimit-bucket",
    "x-ratelimit-scope",
    "x-ratelimit-global",
    "retry-after",
)


def _load_discord_config() -> tuple[list[tuple[str, str]], str]:
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    webhooks = data.get("webhooks", [])
    if not isinstance(webhooks, list) or len(webhooks) == 0:
        raise RuntimeError("Missing 'webhooks' list in config.json")
    bot_tokens = data.get("discord-bot-token", [])
    bot_token = bot_tokens[0].strip() if bot_tokens and isinstance(bot_tokens[0], str) else ""
    aliases = [(f"tams-test-{i}", url.strip()) for i, url in enumerate(webhooks, start=1)]
    return aliases, bot_token


def _rl_headers(headers: httpx.Headers) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() in _RL_HEADER_KEYS}


def _gen_bytes(size: int, seed_byte: int) -> tuple[bytes, str]:
    pattern = bytes((seed_byte + i) % 256 for i in range(4096))
    full, rem = divmod(size, len(pattern))
    data = pattern * full + pattern[:rem]
    return data, hashlib.sha256(data).hexdigest()


def run() -> int:
    webhooks, bot_token = _load_discord_config()
    bot_headers = {"Authorization": f"Bot {bot_token}"} if bot_token else {}

    with httpx.Client(timeout=120.0) as client:
        # 1. Verify bot token
        if bot_token:
            t0 = time.perf_counter()
            r_me = client.get(f"{DISCORD_API}/users/@me", headers=bot_headers)
            dt = (time.perf_counter() - t0) * 1000.0
            me_ok = 200 <= r_me.status_code < 300
            is_bot = r_me.json().get("bot") if me_ok else None
            print(
                f"[bot:users/@me] status={r_me.status_code} is_bot={is_bot} "
                f"latency_ms={dt:.1f} rl={_rl_headers(r_me.headers)}"
            )
        else:
            print("[bot:users/@me] SKIPPED (no bot token configured)")

        uploaded: list[tuple[str, str, str, str]] = []  # (alias, wh_url, channel_id, msg_id)

        # 2. Webhook uploads (8 MiB on tams-test-1; 64 KiB on tams-test-2/3)
        for idx, (alias, wh_url) in enumerate(webhooks):
            size = TARGET_8_MIB if idx == 0 else SMALL_PROBE_BYTES
            label_size = "8MiB" if idx == 0 else "64KiB"
            payload, orig_sha = _gen_bytes(size, 0x20 + idx)

            t0 = time.perf_counter()
            r_up = client.post(
                f"{wh_url}?wait=true",
                files={"file": (f"tams_spike_{alias}_{label_size}.bin", payload, "application/octet-stream")},
            )
            dt_up = (time.perf_counter() - t0) * 1000.0
            print(
                f"[webhook:upload:{alias}:{label_size}] status={r_up.status_code} "
                f"latency_ms={dt_up:.1f} rl={_rl_headers(r_up.headers)}"
            )

            if not (200 <= r_up.status_code < 300):
                try:
                    err_body = r_up.json()
                    print(f"[webhook:upload-err:{alias}] code={err_body.get('code')} msg={err_body.get('message')!r} retry_after={err_body.get('retry_after')}")
                except ValueError:
                    pass
                continue

            msg = r_up.json()
            msg_id = str(msg.get("id", ""))
            channel_id = str(msg.get("channel_id", ""))
            attachments = msg.get("attachments", [])
            att_size = attachments[0].get("size") if attachments else None
            att_url = attachments[0].get("url") if attachments else None
            uploaded.append((alias, wh_url, channel_id, msg_id))
            print(
                f"[upload-meta:{alias}] has_msg_id={bool(msg_id)} has_channel_id={bool(channel_id)} "
                f"att_count={len(attachments)} att_size={att_size} sent_size={len(payload)} sha256={orig_sha[:16]}..."
            )

            # 3. Webhook-only readback test (on primary channel)
            if idx == 0 and msg_id:
                t0 = time.perf_counter()
                r_wh_get = client.get(f"{wh_url}/messages/{msg_id}")
                print(
                    f"[webhook:get_message:{alias}] status={r_wh_get.status_code} "
                    f"latency_ms={(time.perf_counter()-t0)*1000.0:.1f} rl={_rl_headers(r_wh_get.headers)}"
                )

                # Download from attachment URL returned by webhook ?wait=true
                if att_url:
                    t0 = time.perf_counter()
                    r_dl = client.get(att_url)
                    dl_sha = hashlib.sha256(r_dl.content).hexdigest()
                    print(
                        f"[download:webhook_url:{alias}:{label_size}] status={r_dl.status_code} "
                        f"latency_ms={(time.perf_counter()-t0)*1000.0:.1f} "
                        f"bytes={len(r_dl.content)} sha_match={dl_sha == orig_sha} sha256={dl_sha[:16]}..."
                    )

            # 4. Bot-token lookup/list/download tests
            if bot_token and channel_id and msg_id:
                t0 = time.perf_counter()
                r_bot_get = client.get(
                    f"{DISCORD_API}/channels/{channel_id}/messages/{msg_id}",
                    headers=bot_headers,
                )
                print(
                    f"[bot:get_message:{alias}] status={r_bot_get.status_code} "
                    f"latency_ms={(time.perf_counter()-t0)*1000.0:.1f} rl={_rl_headers(r_bot_get.headers)}"
                )
                if 200 <= r_bot_get.status_code < 300 and idx == 0:
                    bot_atts = r_bot_get.json().get("attachments", [])
                    if bot_atts and bot_atts[0].get("url"):
                        t0 = time.perf_counter()
                        r_dl2 = client.get(bot_atts[0]["url"])
                        dl2_sha = hashlib.sha256(r_dl2.content).hexdigest()
                        print(
                            f"[download:bot_url:{alias}:{label_size}] status={r_dl2.status_code} "
                            f"latency_ms={(time.perf_counter()-t0)*1000.0:.1f} "
                            f"bytes={len(r_dl2.content)} sha_match={dl2_sha == orig_sha}"
                        )
                elif r_bot_get.status_code in (401, 403, 404):
                    try:
                        b = r_bot_get.json()
                        print(f"[bot:get_message-err:{alias}] code={b.get('code')} msg={b.get('message')!r}")
                    except ValueError:
                        pass

                if idx == 0:
                    t0 = time.perf_counter()
                    r_list = client.get(
                        f"{DISCORD_API}/channels/{channel_id}/messages?limit=5",
                        headers=bot_headers,
                    )
                    count = len(r_list.json()) if 200 <= r_list.status_code < 300 else None
                    print(
                        f"[bot:list_messages:{alias}] status={r_list.status_code} "
                        f"count={count} latency_ms={(time.perf_counter()-t0)*1000.0:.1f} "
                        f"rl={_rl_headers(r_list.headers)}"
                    )

        # 5. Cleanup via webhook delete
        for alias, wh_url, _ch, msg_id in uploaded:
            t0 = time.perf_counter()
            r_del = client.delete(f"{wh_url}/messages/{msg_id}")
            print(
                f"[webhook:delete:{alias}] status={r_del.status_code} "
                f"latency_ms={(time.perf_counter()-t0)*1000.0:.1f} rl={_rl_headers(r_del.headers)}"
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(run())
