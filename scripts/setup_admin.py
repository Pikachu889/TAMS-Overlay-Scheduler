"""Interactive / non-interactive Admin setup helper writing gitignored ``.env``.

Hashes the Admin password with salted PBKDF2-SHA256 (never writes plaintext
passwords to disk) and preserves unrelated lines already present in ``.env``.
"""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import sys
import tempfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from tams.admin_auth import (
    ENV_ADMIN_PASSWORD,
    ENV_ADMIN_PASSWORD_HASH,
    ENV_ADMIN_USERNAME,
    ENV_GEOIP_LOOKUP,
    ENV_HOST,
    ENV_RESOLVE_LOOPBACK_IP,
    ENV_TRUST_PROXY_HEADERS,
    hash_admin_password,
)


def _update_env_lines(existing_text: str, updates: dict[str, str], remove_keys: set[str]) -> str:
    lines = existing_text.splitlines()
    out: list[str] = []
    written: set[str] = set()

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            out.append(raw)
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in remove_keys:
            continue
        if key in updates:
            out.append(f"{key}={updates[key]}")
            written.add(key)
        else:
            out.append(raw)

    if out and out[-1].strip():
        out.append("")
    for key, value in updates.items():
        if key not in written:
            out.append(f"{key}={value}")
    return "\n".join(out) + "\n"


def _write_env_atomic(env_path: Path, content: str) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tams_env_", dir=str(env_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, env_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Configure TAMS Admin auth & guest IP/GeoIP in local .env")
    parser.add_argument("--username", default="admin", help="Admin username (default: admin)")
    parser.add_argument("--password", default=None, help="Admin password (hashed before saving)")
    parser.add_argument("--generate", action="store_true", help="Generate a strong random Admin password")
    parser.add_argument("--env-file", default=str(ROOT_DIR / ".env"), help="Target .env path")
    parser.add_argument("--trust-proxy", choices=("0", "1"), default="1", help="Trust reverse-proxy IP/geo headers")
    parser.add_argument("--geoip-lookup", choices=("0", "1"), default="1", help="Enable coarse public IP geolocation")
    parser.add_argument(
        "--resolve-loopback",
        choices=("0", "1"),
        default="1",
        help="Resolve local loopback (127.0.0.1) visits to host public IP + coarse location",
    )
    parser.add_argument("--host", default="0.0.0.0", help="Default server bind host (default: 0.0.0.0)")
    parser.add_argument("--force", action="store_true", help="Overwrite existing Admin entries without prompting")
    args = parser.parse_args(argv)

    env_path = Path(args.env_file).expanduser()
    existing_text = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""

    if not args.force and existing_text and f"{ENV_ADMIN_USERNAME}=" in existing_text:
        print(f"[setup_admin] {env_path} already contains {ENV_ADMIN_USERNAME}. Pass --force to overwrite.", file=sys.stderr)
        return 1

    username = str(args.username or "").strip()
    if not username:
        print("[setup_admin] Username cannot be empty.", file=sys.stderr)
        return 1

    generated_pw: str | None = None
    if args.generate:
        password = secrets.token_urlsafe(18)
        generated_pw = password
    elif args.password is not None:
        password = args.password
    else:
        password = getpass.getpass("Admin password: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("[setup_admin] Passwords do not match.", file=sys.stderr)
            return 1

    if not password:
        print("[setup_admin] Password cannot be empty.", file=sys.stderr)
        return 1

    pw_hash = hash_admin_password(password, iterations=200_000)
    updates = {
        ENV_ADMIN_USERNAME: username,
        ENV_ADMIN_PASSWORD_HASH: pw_hash,
        ENV_TRUST_PROXY_HEADERS: args.trust_proxy,
        ENV_GEOIP_LOOKUP: args.geoip_lookup,
        ENV_RESOLVE_LOOPBACK_IP: args.resolve_loopback,
        ENV_HOST: args.host,
    }
    updated_text = _update_env_lines(existing_text, updates, remove_keys={ENV_ADMIN_PASSWORD})
    _write_env_atomic(env_path, updated_text)

    print(f"[setup_admin] Wrote Admin configuration (PBKDF2-SHA256 hash) to: {env_path}")
    print(f"[setup_admin] Username: {username}")
    if generated_pw is not None:
        print(f"[setup_admin] Generated Password (save now; not stored in plaintext): {generated_pw}")
    print(
        f"[setup_admin] Options: {ENV_HOST}={args.host}, "
        f"{ENV_TRUST_PROXY_HEADERS}={args.trust_proxy}, "
        f"{ENV_GEOIP_LOOKUP}={args.geoip_lookup}, "
        f"{ENV_RESOLVE_LOOPBACK_IP}={args.resolve_loopback}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
