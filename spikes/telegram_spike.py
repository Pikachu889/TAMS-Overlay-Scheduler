"""Phase 3 Telegram Bot API feasibility spike (zero-secret output).

Tests documented official Bot API endpoints against team-owned test channels:
  - getMe (token validity)
  - sendDocument (15 MiB chunk on tams-test-1; small check on tams-test-2/3)
  - getFile + HTTPS file download + SHA-256 verification
  - deleteMessage (cleanup + delete capability check)

Never prints bot tokens, signed file URLs, or raw chat IDs.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.json"
API_BASE = "https://api.telegram.org"

TARGET_15_MIB = 15 * 1024 * 1024
SMALL_PROBE_BYTES = 64 * 1024


def _load_telegram_config() -> tuple[str, dict[str, str]]:
    data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    tokens = data.get("telegram-bot-api", [])
    if not tokens or not isinstance(tokens[0], str) or not tokens[0].strip():
        raise RuntimeError("Missing 'telegram-bot-api' token in config.json")
    chat_ids = data.get("telegram-chat-ids", {})
    if not isinstance(chat_ids, dict) or not chat_ids:
        raise RuntimeError("Missing 'telegram-chat-ids' mapping in config.json")
    return tokens[0].strip(), {str(k): str(v).strip() for k, v in chat_ids.items()}


def _redact(text: str, token: str) -> str:
    return text.replace(token, "<REDACTED_BOT_TOKEN>")


def _safe_headers(headers: httpx.Headers) -> dict[str, str]:
    interesting = ("retry-after", "content-type", "content-length", "server")
    return {k: v for k, v in headers.items() if k.lower() in interesting}


def _gen_bytes(size: int, seed_byte: int) -> tuple[bytes, str]:
    pattern = bytes((seed_byte + i) % 256 for i in range(4096))
    full, rem = divmod(size, len(pattern))
    data = pattern * full + pattern[:rem]
    return data, hashlib.sha256(data).hexdigest()


def _log_response(label: str, resp: httpx.Response, token: str, elapsed_ms: float) -> dict[str, Any]:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    ok = body.get("ok") if isinstance(body, dict) else None
    desc = _redact(str(body.get("description", "")), token) if isinstance(body, dict) else ""
    params = body.get("parameters", {}) if isinstance(body, dict) else {}
    retry_after = params.get("retry_after") if isinstance(params, dict) else None
    print(
        f"[{label}] status={resp.status_code} ok={ok} latency_ms={elapsed_ms:.1f} "
        f"headers={_safe_headers(resp.headers)} retry_after={retry_after}"
        + (f" desc={desc!r}" if desc else "")
    )
    return body if isinstance(body, dict) else {}


def run() -> int:
    token, chat_ids = _load_telegram_config()
    bot_url = f"{API_BASE}/bot{token}"
    file_url_base = f"{API_BASE}/file/bot{token}"

    # Verify token via getMe
    with httpx.Client(timeout=120.0) as client:
        t0 = time.perf_counter()
        r_me = client.get(f"{bot_url}/getMe")
        body_me = _log_response("getMe", r_me, token, (time.perf_counter() - t0) * 1000.0)
        if not body_me.get("ok"):
            return 1

        uploaded_msgs: list[tuple[str, str, int]] = []

        # 1. Test 15 MiB upload + getFile + download + SHA-256 on tams-test-1
        primary_alias = "tams-test-1"
        if primary_alias in chat_ids:
            payload, orig_sha = _gen_bytes(TARGET_15_MIB, 0x31)
            t0 = time.perf_counter()
            r_up = client.post(
                f"{bot_url}/sendDocument",
                data={"chat_id": chat_ids[primary_alias]},
                files={"document": ("tams_spike_15mib.bin", payload, "application/octet-stream")},
            )
            dt_up = (time.perf_counter() - t0) * 1000.0
            body_up = _log_response(
                f"sendDocument:{primary_alias}:15MiB", r_up, token, dt_up
            )
            if body_up.get("ok"):
                result = body_up["result"]
                msg_id = int(result["message_id"])
                doc = result.get("document", {})
                file_id = str(doc.get("file_id", ""))
                file_size = doc.get("file_size")
                uploaded_msgs.append((primary_alias, chat_ids[primary_alias], msg_id))
                print(
                    f"[UPLOAD-META:{primary_alias}] has_file_id={bool(file_id)} "
                    f"reported_size={file_size} sent_size={len(payload)} sha256={orig_sha[:16]}..."
                )

                # getFile
                t0 = time.perf_counter()
                r_gf = client.get(f"{bot_url}/getFile", params={"file_id": file_id})
                body_gf = _log_response(
                    f"getFile:{primary_alias}:15MiB",
                    r_gf,
                    token,
                    (time.perf_counter() - t0) * 1000.0,
                )
                if body_gf.get("ok"):
                    file_path = str(body_gf["result"].get("file_path", ""))
                    if file_path:
                        t0 = time.perf_counter()
                        r_dl = client.get(f"{file_url_base}/{file_path}")
                        dt_dl = (time.perf_counter() - t0) * 1000.0
                        dl_bytes = r_dl.content
                        dl_sha = hashlib.sha256(dl_bytes).hexdigest()
                        print(
                            f"[DOWNLOAD:{primary_alias}:15MiB] status={r_dl.status_code} "
                            f"latency_ms={dt_dl:.1f} bytes={len(dl_bytes)} "
                            f"sha_match={dl_sha == orig_sha} sha256={dl_sha[:16]}..."
                        )
            else:
                print(f"[NOTE:{primary_alias}] Upload failed; skipping download test.")

        # 2. Small probe on tams-test-2 and tams-test-3 to confirm multi-destination access
        for alias in ("tams-test-2", "tams-test-3"):
            if alias not in chat_ids:
                continue
            payload, orig_sha = _gen_bytes(SMALL_PROBE_BYTES, 0x55)
            t0 = time.perf_counter()
            r_up = client.post(
                f"{bot_url}/sendDocument",
                data={"chat_id": chat_ids[alias]},
                files={"document": (f"tams_spike_{alias}.bin", payload, "application/octet-stream")},
            )
            body_up = _log_response(
                f"sendDocument:{alias}:64KiB",
                r_up,
                token,
                (time.perf_counter() - t0) * 1000.0,
            )
            if body_up.get("ok"):
                msg_id = int(body_up["result"]["message_id"])
                file_id = str(body_up["result"].get("document", {}).get("file_id", ""))
                uploaded_msgs.append((alias, chat_ids[alias], msg_id))
                t0 = time.perf_counter()
                r_gf = client.get(f"{bot_url}/getFile", params={"file_id": file_id})
                body_gf = _log_response(
                    f"getFile:{alias}:64KiB",
                    r_gf,
                    token,
                    (time.perf_counter() - t0) * 1000.0,
                )
                if body_gf.get("ok"):
                    file_path = str(body_gf["result"].get("file_path", ""))
                    t0 = time.perf_counter()
                    r_dl = client.get(f"{file_url_base}/{file_path}")
                    dl_sha = hashlib.sha256(r_dl.content).hexdigest()
                    print(
                        f"[DOWNLOAD:{alias}:64KiB] status={r_dl.status_code} "
                        f"latency_ms={(time.perf_counter()-t0)*1000.0:.1f} "
                        f"bytes={len(r_dl.content)} sha_match={dl_sha == orig_sha}"
                    )

        # 3. Cleanup / deleteMessage capability check
        for alias, chat_id, msg_id in uploaded_msgs:
            t0 = time.perf_counter()
            r_del = client.post(
                f"{bot_url}/deleteMessage",
                data={"chat_id": chat_id, "message_id": msg_id},
            )
            _log_response(
                f"deleteMessage:{alias}",
                r_del,
                token,
                (time.perf_counter() - t0) * 1000.0,
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(run())
