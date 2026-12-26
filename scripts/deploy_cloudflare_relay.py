"""Zero-secret Cloudflare Worker deployer for the TAMS Backend Relay.

Reads local ``config.json`` strictly in memory and pipes provider secrets to
``wrangler secret put`` via stdin — never printing, logging, or passing secrets
in CLI arguments or committing them to ``wrangler.toml``.

Usage:
    npx -y wrangler login
    .\\.venv\\Scripts\\python.exe scripts/deploy_cloudflare_relay.py --build-exe
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
WORKER_DIR = ROOT_DIR / "relay" / "cloudflare-worker"
sys.path.insert(0, str(ROOT_DIR / "src"))

from tams.security import redact_secrets

_WORKERS_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.[a-zA-Z0-9-]+\.workers\.dev")


def _npx_cmd() -> str:
    return "npx.cmd" if os.name == "nt" else "npx"


def _is_real(val: Any) -> bool:
    s = str(val or "").strip()
    return (
        bool(s)
        and not s.startswith("PASTE_")
        and not s.startswith("<")
        and "your-" not in s.lower()
    )


def _extract_worker_secrets(cfg: dict[str, Any]) -> dict[str, str]:
    secrets: dict[str, str] = {}

    hooks = cfg.get("webhooks")
    if isinstance(hooks, list):
        real_hooks = [str(u).strip() for u in hooks if isinstance(u, str) and _is_real(u)]
        if real_hooks:
            secrets["DISCORD_WEBHOOKS_JSON"] = json.dumps(real_hooks)

    tg_tokens = cfg.get("telegram-bot-api")
    tg_chats = cfg.get("telegram-chat-ids")
    if (
        isinstance(tg_tokens, list)
        and tg_tokens
        and _is_real(tg_tokens[0])
        and isinstance(tg_chats, dict)
    ):
        real_chats = {
            str(k).strip(): str(v).strip()
            for k, v in tg_chats.items()
            if str(k).strip() and _is_real(v)
        }
        if real_chats:
            secrets["TELEGRAM_TOKEN"] = str(tg_tokens[0]).strip()
            secrets["TELEGRAM_CHAT_IDS_JSON"] = json.dumps(real_chats)

    return secrets


def _check_wrangler_auth() -> tuple[bool, str]:
    try:
        res = subprocess.run(
            [_npx_cmd(), "-y", "wrangler", "whoami"],
            cwd=str(WORKER_DIR),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError:
        return False, "Node.js / npx was not found on PATH."
    except subprocess.TimeoutExpired:
        return False, "Timed out checking Wrangler authentication status."

    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    if res.returncode != 0 or "not authenticated" in combined.lower() or "please run `wrangler login`" in combined.lower():
        return False, "Cloudflare Wrangler is not authenticated."
    return True, redact_secrets(combined.strip())


def _deploy_worker() -> str:
    res = subprocess.run(
        [_npx_cmd(), "-y", "wrangler", "deploy"],
        cwd=str(WORKER_DIR),
        capture_output=True,
        text=True,
        timeout=180,
    )
    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    if res.returncode != 0:
        raise RuntimeError(f"wrangler deploy failed:\n{redact_secrets(combined)}")
    match = _WORKERS_URL_RE.search(combined)
    if not match:
        raise RuntimeError(
            "wrangler deploy succeeded, but no workers.dev URL was detected in output.\n"
            + redact_secrets(combined)
        )
    return match.group(0).rstrip("/")


def _put_secret(name: str, value: str) -> None:
    res = subprocess.run(
        [_npx_cmd(), "-y", "wrangler", "secret", "put", name],
        cwd=str(WORKER_DIR),
        input=value,
        capture_output=True,
        text=True,
        timeout=90,
    )
    if res.returncode != 0:
        combined = (res.stdout or "") + "\n" + (res.stderr or "")
        raise RuntimeError(f"Failed to set Worker secret {name}:\n{redact_secrets(combined)}")


def _probe_json(url: str, timeout_s: float = 10.0) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        if resp.status != 200:
            raise RuntimeError(f"GET {url} returned HTTP {resp.status}")
        data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError(f"GET {url} returned non-object JSON")
        return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deploy TAMS Cloudflare Worker Relay safely from local config.json")
    parser.add_argument("--config", default=str(ROOT_DIR / "config.json"), help="Path to local config.json")
    parser.add_argument("--relay-url", default="", help="Override detected deployed workers.dev URL")
    parser.add_argument(
        "--build-exe",
        action="store_true",
        help="Run scripts/build_windows_exe.py --relay-url <url> after deployment and verification",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Optional output directory passed to scripts/build_windows_exe.py",
    )
    args = parser.parse_args(argv)

    cfg_path = Path(args.config).expanduser().resolve()
    if not cfg_path.is_file():
        print(f"[DEPLOY] ERROR: config file not found: {cfg_path}", file=sys.stderr)
        return 1

    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        print("[DEPLOY] ERROR: config.json must contain a JSON object.", file=sys.stderr)
        return 1

    secrets = _extract_worker_secrets(cfg)
    print(f"[DEPLOY] Prepared {len(secrets)} Worker secret(s) in memory: {sorted(secrets.keys())}", flush=True)

    authed, info = _check_wrangler_auth()
    if not authed:
        print(f"[DEPLOY] BLOCKED: {info}", file=sys.stderr)
        print("[DEPLOY] Run `npx -y wrangler login` (or set CLOUDFLARE_API_TOKEN), then re-run this script.", file=sys.stderr)
        return 2

    print("[DEPLOY] Wrangler authentication verified.", flush=True)
    relay_url = args.relay_url.strip().rstrip("/")
    if not relay_url:
        print("[DEPLOY] Deploying Worker (creates tams-relay and binds R2 bucket)...", flush=True)
        relay_url = _deploy_worker()
    print(f"[DEPLOY] Relay URL: {relay_url}", flush=True)

    for name in sorted(secrets.keys()):
        print(f"[DEPLOY] Uploading secret via stdin: {name}", flush=True)
        _put_secret(name, secrets[name])

    print("[DEPLOY] Verifying /v1/health and /v1/destinations...", flush=True)
    health = _probe_json(f"{relay_url}/v1/health")
    dests = _probe_json(f"{relay_url}/v1/destinations")
    dest_ids = [f"{d.get('provider')}:{d.get('alias')}" for d in (dests.get("destinations") or []) if isinstance(d, dict)]
    print(f"[DEPLOY] HEALTH_OK={bool(health.get('ok'))} ROUTES={dest_ids}", flush=True)

    if args.build_exe:
        cmd = [sys.executable, str(ROOT_DIR / "scripts" / "build_windows_exe.py"), "--relay-url", relay_url]
        if args.out_dir:
            cmd.extend(["--out-dir", args.out_dir])
        print(f"[DEPLOY] Building TAMS.exe with public default relay URL...", flush=True)
        subprocess.run(cmd, cwd=str(ROOT_DIR), check=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
