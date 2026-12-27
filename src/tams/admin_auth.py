"""Server-side Admin authentication and minimal guest session logging (stdlib-only).

Design guarantees:
  - Packaged default verifier: standalone desktop builds include a built-in
    salted PBKDF2-SHA256 hash verifier for ``admin`` (no plaintext password
    in source or bundle). Setting ``TAMS_ADMIN_USERNAME`` /
    ``TAMS_ADMIN_PASSWORD_HASH`` (or ``TAMS_ADMIN_PASSWORD``) in env or local
    ``.env`` overrides it; setting ``TAMS_ADMIN_USERNAME=`` disables Admin
    access (fail closed: login returns 503, protected routes return 401).
  - Constant-time comparisons via ``hmac.compare_digest`` and cryptographically
    random server-verified session tokens stored in memory.
  - Minimal guest activity logging: stores **only** ``ip``, coarse
    ``device_name`` (OS + browser label, never raw User-Agent), coarse
    ``location`` (city/region/country from trusted proxy headers or optional
    coarse IP geolocation), and ``last_seen_at`` timestamp. Zero cookies,
    headers, filenames, lat/lon, ISP/ASN, GPS, or browsing history.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Callable

ADMIN_SESSION_COOKIE = "tams_admin_session"
ENV_ADMIN_USERNAME = "TAMS_ADMIN_USERNAME"
ENV_ADMIN_PASSWORD_HASH = "TAMS_ADMIN_PASSWORD_HASH"
ENV_ADMIN_PASSWORD = "TAMS_ADMIN_PASSWORD"
ENV_ADMIN_SESSION_TTL = "TAMS_ADMIN_SESSION_TTL_SECONDS"
ENV_TRUST_PROXY_HEADERS = "TAMS_TRUST_PROXY_HEADERS"
ENV_GEOIP_LOOKUP = "TAMS_GEOIP_LOOKUP"
ENV_RESOLVE_LOOPBACK_IP = "TAMS_RESOLVE_LOOPBACK_IP"
ENV_HOST = "TAMS_HOST"
ENV_ENV_FILE = "TAMS_ENV_FILE"
DEFAULT_SESSION_TTL_S = 8 * 60 * 60  # 8 hours

DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_PASSWORD_HASH = (
    "pbkdf2_sha256$200000$86b2ad65140110f0aa5228e85a7b23fd$"
    "eb924d02dec9964e842f289de571c982123373ffddfd7db786463c30ba455b6d"
)

GUEST_RECORD_KEYS: frozenset[str] = frozenset({"ip", "device_name", "location", "last_seen_at"})
GUEST_UPLOAD_RECORD_KEYS: frozenset[str] = frozenset(
    {
        "transfer_id",
        "ip",
        "device_name",
        "location",
        "filename",
        "extension",
        "size_bytes",
        "chunk_count",
        "uploaded_at",
    }
)
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1F\x7F]+")
_EXT_SAFE_RE = re.compile(r"[^a-z0-9.]+")


def sanitize_upload_filename(raw: str) -> str:
    """Return basename-only upload filename stripped of paths and control chars."""
    s = _CTRL_CHARS_RE.sub("", str(raw or "upload.bin"))
    base = s.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return (base[:180] if base else "upload.bin")


def extract_file_extension(filename: str) -> str:
    """Return lowercase file extension (e.g. '.pdf', '.zip') or empty string."""
    base = sanitize_upload_filename(filename)
    idx = base.rfind(".")
    if idx <= 0 or idx == len(base) - 1:
        return ""
    ext = _EXT_SAFE_RE.sub("", base[idx:].lower())[:20]
    return ext if ext.startswith(".") else ""

_SAFE_LOC_RE = re.compile(r"[^A-Za-z0-9 ,./-]+")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_LOCATION_LEN = 64

_PROXY_IP_HEADERS = ("CF-Connecting-IP", "True-Client-IP", "X-Real-IP")
_SKIP_GEO_VALUES = frozenset({"xx", "t1", "unknown", ""})

_GEOIP_PUBLIC_TTL_S = 24 * 60 * 60
_GEOIP_SELF_TTL_S = 60 * 60
_GEOIP_CACHE_MAX = 512
_GEOIP_TIMEOUT_S = 2.5


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _truthy_env(name: str, env: Mapping[str, str] | None = None, default: str = "0") -> bool:
    src = env if env is not None else os.environ
    val = str(src.get(name, default)).strip().lower()
    return val in ("1", "true", "yes", "on")


def trust_proxy_headers_enabled(env: Mapping[str, str] | None = None) -> bool:
    return _truthy_env(ENV_TRUST_PROXY_HEADERS, env=env, default="1")


def geoip_lookup_enabled(env: Mapping[str, str] | None = None) -> bool:
    return _truthy_env(ENV_GEOIP_LOOKUP, env=env, default="1")


def resolve_loopback_ip_enabled(env: Mapping[str, str] | None = None) -> bool:
    return _truthy_env(ENV_RESOLVE_LOOPBACK_IP, env=env, default="1")


def _strip_env_quotes(value: str) -> str:
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1]
    return v


def load_admin_env_file(paths: Iterable[Path] | None = None) -> list[Path]:
    """Load key=value entries from local ``.env`` files without overriding ``os.environ``.

    Never prints or logs values. Returns the list of files actually read.
    """
    candidates: list[Path] = []
    explicit = os.environ.get(ENV_ENV_FILE, "").strip()
    if explicit:
        candidates.append(Path(explicit).expanduser())
    if paths is not None:
        candidates.extend(Path(p).expanduser() for p in paths)
    else:
        candidates.append(Path.cwd() / ".env")

    loaded: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            lines = resolved.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, raw_val = line.split("=", 1)
            key = key.strip()
            if not _ENV_KEY_RE.match(key):
                continue
            if key not in os.environ:
                os.environ[key] = _strip_env_quotes(raw_val)
        loaded.append(resolved)
    return loaded


def hash_admin_password(
    password: str,
    *,
    iterations: int = 200_000,
    salt_hex: str | None = None,
) -> str:
    """Create a salted PBKDF2-SHA256 encoded password hash for env configuration."""
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a non-empty string.")
    salt = bytes.fromhex(salt_hex) if salt_hex is not None else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
    return f"pbkdf2_sha256${int(iterations)}${salt.hex()}${digest.hex()}"


def verify_password_hash(password: str, encoded_hash: str) -> bool:
    """Verify ``password`` against a ``pbkdf2_sha256$<iter>$<salt_hex>$<digest_hex>`` string."""
    if not password or not encoded_hash:
        return False
    parts = encoded_hash.strip().split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
    except ValueError:
        return False
    if iterations < 10_000 or not salt or not expected:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def extract_session_cookie(cookie_header: str | None) -> str | None:
    """Extract only the Admin session token from a ``Cookie`` header."""
    if not cookie_header or not isinstance(cookie_header, str):
        return None
    jar = SimpleCookie()
    try:
        jar.load(cookie_header)
    except Exception:
        return None
    morsel = jar.get(ADMIN_SESSION_COOKIE)
    if morsel is None:
        return None
    token = str(morsel.value or "").strip()
    return token or None


class AdminAuthManager:
    """Fail-closed environment-backed Admin authentication and session store."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] | None = None,
        allow_builtin_default: bool = True,
    ) -> None:
        self._env = env
        self._clock = clock or time.monotonic
        self._allow_builtin_default = bool(allow_builtin_default)
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}

    def _get_env(self) -> Mapping[str, str]:
        return self._env if self._env is not None else os.environ

    def _ttl_seconds(self) -> int:
        raw = str(self._get_env().get(ENV_ADMIN_SESSION_TTL, "")).strip()
        if not raw:
            return DEFAULT_SESSION_TTL_S
        try:
            return max(60, min(int(raw), 7 * 86_400))
        except ValueError:
            return DEFAULT_SESSION_TTL_S

    def _credentials(self) -> tuple[str, str, str]:
        e = self._get_env()
        has_env_override = any(
            k in e for k in (ENV_ADMIN_USERNAME, ENV_ADMIN_PASSWORD_HASH, ENV_ADMIN_PASSWORD)
        )
        if not has_env_override and self._allow_builtin_default:
            return (DEFAULT_ADMIN_USERNAME, DEFAULT_ADMIN_PASSWORD_HASH, "")
        user = str(e.get(ENV_ADMIN_USERNAME, "")).strip()
        pw_hash = str(e.get(ENV_ADMIN_PASSWORD_HASH, "")).strip()
        pw_plain = str(e.get(ENV_ADMIN_PASSWORD, ""))
        return user, pw_hash, pw_plain

    def is_configured(self) -> bool:
        user, pw_hash, pw_plain = self._credentials()
        return bool(user and (pw_hash or pw_plain))

    def _prune_expired(self, now: float) -> None:
        expired = [tok for tok, meta in self._sessions.items() if meta["expires_at"] <= now]
        for tok in expired:
            self._sessions.pop(tok, None)

    def authenticate(self, username: str, password: str) -> tuple[bool, str | None, int, str]:
        """Validate Admin credentials and issue a server-side session token."""
        if not self.is_configured():
            return (
                False,
                None,
                503,
                "Admin access is disabled until TAMS_ADMIN_USERNAME and TAMS_ADMIN_PASSWORD_HASH (or TAMS_ADMIN_PASSWORD) are configured.",
            )
        exp_user, pw_hash, pw_plain = self._credentials()
        in_user = str(username or "").strip()
        in_pass = str(password or "")

        user_ok = hmac.compare_digest(in_user.encode("utf-8"), exp_user.encode("utf-8"))
        if pw_hash:
            pass_ok = verify_password_hash(in_pass, pw_hash)
        else:
            pass_ok = hmac.compare_digest(in_pass.encode("utf-8"), pw_plain.encode("utf-8"))

        if not (user_ok and pass_ok):
            return (False, None, 401, "Invalid admin username or password.")

        now = self._clock()
        ttl = self._ttl_seconds()
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_expired(now)
            self._sessions[token] = {
                "username": exp_user,
                "created_at": now,
                "expires_at": now + ttl,
            }
        return (True, token, 200, "Signed in to Admin Workspace.")

    def verify_session(self, token: str | None) -> dict[str, Any] | None:
        """Return session metadata dict if valid and configured, else ``None``."""
        if not self.is_configured() or not token:
            return None
        now = self._clock()
        with self._lock:
            self._prune_expired(now)
            meta = self._sessions.get(token)
            if meta is None:
                return None
            return {
                "username": meta["username"],
                "expires_in_seconds": max(0, int(meta["expires_at"] - now)),
            }

    def logout(self, token: str | None) -> bool:
        """Invalidate a session token immediately."""
        if not token:
            return False
        with self._lock:
            return self._sessions.pop(token, None) is not None


def _parse_ip(raw: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not raw or not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    # Strip optional IPv4 port or bracketed IPv6 host
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    elif candidate.count(":") == 1 and "." in candidate:
        candidate = candidate.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _header_get(headers: Mapping[str, Any] | None, name: str) -> str | None:
    if headers is None:
        return None
    if hasattr(headers, "get"):
        val = headers.get(name)
        if isinstance(val, str) and val.strip():
            return val.strip()
        # Fallback case-insensitive lookup for plain dicts
        lname = name.lower()
        try:
            for k, v in headers.items():
                if str(k).lower() == lname and isinstance(v, str) and v.strip():
                    return v.strip()
        except Exception:
            pass
    return None


def extract_client_ip(
    remote_addr: str,
    headers: Mapping[str, Any] | None = None,
    *,
    trust_proxy: bool = False,
) -> str:
    """Return a validated IP address (normalizing IPv4-mapped IPv6).

    When ``trust_proxy=True``, inspects ``CF-Connecting-IP``, ``True-Client-IP``,
    ``X-Real-IP``, and ``X-Forwarded-For`` (preferring the first globally routable
    valid address) before falling back to ``remote_addr``.
    """
    if trust_proxy and headers is not None:
        for hdr in _PROXY_IP_HEADERS:
            parsed = _parse_ip(_header_get(headers, hdr))
            if parsed is not None:
                return str(parsed)
        xff = _header_get(headers, "X-Forwarded-For")
        if xff:
            first_valid: str | None = None
            for part in xff.split(","):
                parsed = _parse_ip(part)
                if parsed is None:
                    continue
                if first_valid is None:
                    first_valid = str(parsed)
                if parsed.is_global:
                    return str(parsed)
            if first_valid is not None:
                return first_valid

    parsed_remote = _parse_ip(remote_addr)
    return str(parsed_remote) if parsed_remote is not None else "unknown"


def _sanitize_location_parts(city: str = "", region: str = "", country: str = "") -> str:
    parts: list[str] = []
    seen_lower: set[str] = set()
    for raw in (city, region, country):
        cleaned = _SAFE_LOC_RE.sub("", str(raw or "").strip()).strip(" ,")
        if not cleaned or cleaned.lower() in _SKIP_GEO_VALUES:
            continue
        if cleaned.lower() in seen_lower:
            continue
        seen_lower.add(cleaned.lower())
        parts.append(cleaned)
    return ", ".join(parts)[:_MAX_LOCATION_LEN].strip(" ,")


def _fetch_json(url: str, timeout_s: float = _GEOIP_TIMEOUT_S) -> dict[str, Any] | None:
    req = urllib.request.Request(url, headers={"User-Agent": "TAMS-Overlay-Scheduler/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            raw = resp.read(16_384)
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _default_geoip_fetch(ip_str: str | None) -> tuple[str | None, str] | None:
    """Query coarse (city, region, country) via stdlib HTTPS/HTTP, discarding all extra fields."""
    if ip_str is not None:
        addr = _parse_ip(ip_str)
        if addr is None or not addr.is_global:
            return None
        urls = [
            ("ipwho", f"https://ipwho.is/{addr}"),
            ("ipapi", f"http://ip-api.com/json/{addr}?fields=status,city,regionName,country"),
        ]
    else:
        urls = [
            ("ipwho", "https://ipwho.is/"),
            ("ipapi", "http://ip-api.com/json/?fields=status,query,city,regionName,country"),
        ]

    for kind, url in urls:
        data = _fetch_json(url)
        if not data:
            continue
        if kind == "ipwho":
            if data.get("success") is False:
                continue
            loc = _sanitize_location_parts(
                str(data.get("city") or ""),
                str(data.get("region") or ""),
                str(data.get("country") or ""),
            )
            pub_raw = str(data.get("ip") or "") if ip_str is None else ip_str
        else:
            if data.get("status") != "success":
                continue
            loc = _sanitize_location_parts(
                str(data.get("city") or ""),
                str(data.get("regionName") or ""),
                str(data.get("country") or ""),
            )
            pub_raw = str(data.get("query") or "") if ip_str is None else ip_str

        parsed_pub = _parse_ip(pub_raw)
        clean_ip = str(parsed_pub) if parsed_pub is not None else None
        if loc or clean_ip:
            return (clean_ip, loc or "Unknown")
    return None


class GeoIPLookupCache:
    """Thread-safe in-memory TTL cache for coarse IP geolocation (city/region/country only)."""

    def __init__(
        self,
        *,
        lookup_fn: Callable[[str | None], tuple[str | None, str] | None] | None = None,
        clock: Callable[[], float] | None = None,
        public_ttl_s: float = _GEOIP_PUBLIC_TTL_S,
        self_ttl_s: float = _GEOIP_SELF_TTL_S,
        max_entries: int = _GEOIP_CACHE_MAX,
    ) -> None:
        self._lookup_fn = lookup_fn or _default_geoip_fetch
        self._clock = clock or time.monotonic
        self._public_ttl_s = public_ttl_s
        self._self_ttl_s = self_ttl_s
        self._max_entries = max(16, int(max_entries))
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, str]] = {}
        self._self_entry: tuple[float, tuple[str, str]] | None = None

    def get_cached_ip_location(self, ip_str: str) -> str | None:
        now = self._clock()
        with self._lock:
            item = self._entries.get(ip_str)
            if item is None or item[0] <= now:
                self._entries.pop(ip_str, None)
                return None
            return item[1]

    def get_cached_self(self) -> tuple[str, str] | None:
        now = self._clock()
        with self._lock:
            if self._self_entry is None or self._self_entry[0] <= now:
                self._self_entry = None
                return None
            return self._self_entry[1]

    def lookup_ip(self, ip_str: str) -> str | None:
        addr = _parse_ip(ip_str)
        if addr is None or not addr.is_global:
            return None
        key = str(addr)
        cached = self.get_cached_ip_location(key)
        if cached is not None:
            return cached
        res = self._lookup_fn(key)
        if res is None or not res[1]:
            return None
        loc = _sanitize_location_parts(res[1])
        if not loc:
            return None
        now = self._clock()
        with self._lock:
            if len(self._entries) >= self._max_entries:
                oldest = min(self._entries.items(), key=lambda kv: kv[1][0])[0]
                self._entries.pop(oldest, None)
            self._entries[key] = (now + self._public_ttl_s, loc)
        return loc

    def lookup_self(self) -> tuple[str, str] | None:
        cached = self.get_cached_self()
        if cached is not None:
            return cached
        res = self._lookup_fn(None)
        if res is None:
            return None
        pub_ip, raw_loc = res
        parsed_pub = _parse_ip(pub_ip)
        if parsed_pub is None:
            return None
        clean_ip = str(parsed_pub)
        clean_loc = _sanitize_location_parts(raw_loc) or "Unknown"
        now = self._clock()
        with self._lock:
            self._self_entry = (now + self._self_ttl_s, (clean_ip, clean_loc))
            if clean_loc != "Unknown":
                self._entries[clean_ip] = (now + self._public_ttl_s, clean_loc)
        return (clean_ip, clean_loc)


_DEFAULT_GEOIP_CACHE = GeoIPLookupCache()


def warm_self_geoip_async(geoip_cache: GeoIPLookupCache | None = None) -> threading.Thread:
    """Populate cached self public IP + coarse location in the background."""
    cache = geoip_cache or _DEFAULT_GEOIP_CACHE

    def _run() -> None:
        try:
            cache.lookup_self()
        except Exception:
            pass

    t = threading.Thread(target=_run, name="tams-geoip-warm", daemon=True)
    t.start()
    return t


def parse_device_name(user_agent: str | None) -> str:
    """Return a coarse OS + browser label without storing raw User-Agent strings."""
    if not user_agent or not isinstance(user_agent, str):
        return "Unknown Device"
    ua = user_agent.lower()

    os_label = ""
    if "iphone" in ua or "ipad" in ua or "ios" in ua:
        os_label = "iOS"
    elif "android" in ua:
        os_label = "Android"
    elif "windows" in ua:
        os_label = "Windows"
    elif "mac os x" in ua or "macintosh" in ua:
        os_label = "macOS"
    elif "cros" in ua:
        os_label = "ChromeOS"
    elif "linux" in ua:
        os_label = "Linux"

    browser_label = ""
    if "edg/" in ua or "edge/" in ua:
        browser_label = "Edge"
    elif "opr/" in ua or "opera" in ua:
        browser_label = "Opera"
    elif "firefox/" in ua:
        browser_label = "Firefox"
    elif "chrome/" in ua or "crios/" in ua:
        browser_label = "Chrome"
    elif "safari/" in ua:
        browser_label = "Safari"
    elif "python-urllib" in ua or "python-requests" in ua or "httpx" in ua:
        return "Python Client"
    elif "curl/" in ua:
        return "CLI Client"

    if os_label and browser_label:
        return f"{os_label} · {browser_label}"
    if os_label:
        return os_label
    if browser_label:
        return browser_label
    return "Unknown Device"


def _location_from_proxy_headers(headers: Mapping[str, Any] | None) -> str:
    if headers is None:
        return ""
    explicit = _header_get(headers, "X-TAMS-Coarse-Location")
    if explicit:
        loc = _sanitize_location_parts(explicit)
        if loc:
            return loc
    for city_hdr, region_hdr, country_hdr in (
        ("CF-IPCity", "CF-Region", "CF-IPCountry"),
        ("X-Vercel-IP-City", "X-Vercel-IP-Country-Region", "X-Vercel-IP-Country"),
        ("X-Geo-City", "X-Geo-Region", "X-Geo-Country"),
    ):
        loc = _sanitize_location_parts(
            _header_get(headers, city_hdr) or "",
            _header_get(headers, region_hdr) or "",
            _header_get(headers, country_hdr) or "",
        )
        if loc:
            return loc
    return ""


def derive_coarse_location(
    ip_str: str,
    headers: Mapping[str, Any] | None = None,
    *,
    trust_proxy: bool = False,
    allow_geoip_lookup: bool = False,
    geoip_cache: GeoIPLookupCache | None = None,
) -> str:
    """Return coarse location from trusted proxy headers or optional coarse GeoIP cache."""
    addr = _parse_ip(ip_str)
    if addr is None:
        return "Unknown"

    if trust_proxy and headers is not None:
        hdr_loc = _location_from_proxy_headers(headers)
        if hdr_loc:
            return hdr_loc

    cache = geoip_cache or _DEFAULT_GEOIP_CACHE
    if addr.is_loopback:
        return "Local"
    if addr.is_private or addr.is_link_local:
        if allow_geoip_lookup:
            self_info = cache.get_cached_self()
            if self_info and self_info[1] and self_info[1] != "Unknown":
                return f"{self_info[1]} (LAN)"[:_MAX_LOCATION_LEN]
        return "Local Network"

    if allow_geoip_lookup and addr.is_global:
        resolved = cache.lookup_ip(str(addr))
        if resolved:
            return resolved
    return "Unknown"


def resolve_guest_ip_and_location(
    remote_addr: str,
    headers: Mapping[str, Any] | None = None,
    *,
    trust_proxy: bool = False,
    allow_geoip_lookup: bool = False,
    resolve_loopback: bool = False,
    geoip_cache: GeoIPLookupCache | None = None,
) -> tuple[str, str]:
    """Resolve client IP and coarse location (optionally resolving loopback via GeoIP)."""
    ip = extract_client_ip(remote_addr, headers, trust_proxy=trust_proxy)
    addr = _parse_ip(ip)
    cache = geoip_cache or _DEFAULT_GEOIP_CACHE

    if addr is not None and addr.is_loopback and resolve_loopback and allow_geoip_lookup:
        self_info = cache.lookup_self()
        if self_info is not None:
            return self_info
        return (ip, "Local")

    loc = derive_coarse_location(
        ip,
        headers,
        trust_proxy=trust_proxy,
        allow_geoip_lookup=allow_geoip_lookup,
        geoip_cache=cache,
    )
    return (ip, loc)


def make_guest_session_key(ip: str, device_name: str) -> str:
    clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
    clean_dev = str(device_name or "Unknown Device").strip()[:64] or "Unknown Device"
    return hashlib.sha256(f"{clean_ip}|{clean_dev}".encode("utf-8")).hexdigest()[:16]


class GuestActivityStore:
    """Strictly minimal SQLite store for guest IP, coarse device name, and location."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS guest_sessions (
                    session_key TEXT PRIMARY KEY,
                    ip TEXT NOT NULL,
                    device_name TEXT NOT NULL,
                    location TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def record_visit(self, *, ip: str, device_name: str, location: str) -> dict[str, str]:
        """Upsert a minimal guest session entry containing ONLY allowed fields."""
        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        clean_dev = str(device_name or "Unknown Device").strip()[:64] or "Unknown Device"
        clean_loc = (
            _SAFE_LOC_RE.sub("", str(location or "Unknown").strip())[:_MAX_LOCATION_LEN].strip(" ,")
            or "Unknown"
        )
        now = _utc_now_iso()
        skey = make_guest_session_key(clean_ip, clean_dev)
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO guest_sessions (session_key, ip, device_name, location, last_seen_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                    location=excluded.location,
                    last_seen_at=excluded.last_seen_at
                """,
                (skey, clean_ip, clean_dev, clean_loc, now),
            )
            conn.commit()
        return {
            "ip": clean_ip,
            "device_name": clean_dev,
            "location": clean_loc,
            "last_seen_at": now,
        }

    def replace_session_ip_location(
        self,
        *,
        old_ip: str,
        new_ip: str,
        device_name: str,
        new_location: str,
    ) -> dict[str, str]:
        """Replace a placeholder session row (e.g., loopback) with enriched IP/location."""
        clean_old = str(old_ip or "unknown").strip()[:64] or "unknown"
        clean_new = str(new_ip or "unknown").strip()[:64] or "unknown"
        clean_dev = str(device_name or "Unknown Device").strip()[:64] or "Unknown Device"
        clean_loc = (
            _SAFE_LOC_RE.sub("", str(new_location or "Unknown").strip())[:_MAX_LOCATION_LEN].strip(" ,")
            or "Unknown"
        )
        old_key = make_guest_session_key(clean_old, clean_dev)
        new_key = make_guest_session_key(clean_new, clean_dev)
        now = _utc_now_iso()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            if old_key != new_key:
                conn.execute("DELETE FROM guest_sessions WHERE session_key = ?", (old_key,))
            conn.execute(
                """
                INSERT INTO guest_sessions (session_key, ip, device_name, location, last_seen_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                    location=excluded.location,
                    last_seen_at=excluded.last_seen_at
                """,
                (new_key, clean_new, clean_dev, clean_loc, now),
            )
            conn.commit()
        return {
            "ip": clean_new,
            "device_name": clean_dev,
            "location": clean_loc,
            "last_seen_at": now,
        }

    def list_sessions(self, limit: int = 100) -> list[dict[str, str]]:
        """Return strictly minimal guest session dicts (exact 4 keys only)."""
        cap = max(1, min(int(limit), 500))
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT ip, device_name, location, last_seen_at
                FROM guest_sessions
                ORDER BY last_seen_at DESC
                LIMIT ?
                """,
                (cap,),
            ).fetchall()
        return [
            {
                "ip": str(r["ip"]),
                "device_name": str(r["device_name"]),
                "location": str(r["location"]),
                "last_seen_at": str(r["last_seen_at"]),
            }
            for r in rows
        ]


class GuestUploadLogStore:
    """Separate SQLite store for restricted read-only guest upload metadata.

    Stores ONLY ``transfer_id``, ``ip``, ``device_name``, ``location``,
    basename-only ``filename``, lowercase ``extension``, ``size_bytes``,
    ``chunk_count``, and ``uploaded_at``. Never stores file contents, local
    paths, chunk keys, remote URLs, or download tokens.
    """

    MAX_ROWS = 200

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._init_db()

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS guest_upload_logs (
                    transfer_id TEXT PRIMARY KEY,
                    ip TEXT NOT NULL,
                    device_name TEXT NOT NULL,
                    location TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    extension TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    chunk_count INTEGER NOT NULL,
                    uploaded_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def record_upload(
        self,
        *,
        transfer_id: str,
        ip: str,
        device_name: str,
        location: str,
        filename: str,
        size_bytes: int,
        chunk_count: int = 0,
        extension: str | None = None,
    ) -> dict[str, Any]:
        """Record a metadata-only upload log entry (never raw file bytes or paths)."""
        clean_tid = _CTRL_CHARS_RE.sub("", str(transfer_id or "")).strip()[:120]
        if not clean_tid:
            clean_tid = f"tx-{int(time.time() * 1000)}"
        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        clean_dev = str(device_name or "Unknown Device").strip()[:64] or "Unknown Device"
        clean_loc = (
            _SAFE_LOC_RE.sub("", str(location or "Unknown").strip())[:_MAX_LOCATION_LEN].strip(" ,")
            or "Unknown"
        )
        clean_name = sanitize_upload_filename(filename)
        if extension is not None and str(extension).strip():
            raw_ext = str(extension).strip().lower()
            clean_ext = _EXT_SAFE_RE.sub("", raw_ext)[:20] if raw_ext.startswith(".") else extract_file_extension(clean_name)
        else:
            clean_ext = extract_file_extension(clean_name)
        clean_size = max(0, int(size_bytes or 0))
        clean_chunks = max(0, int(chunk_count or 0))
        now = _utc_now_iso()
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """
                INSERT INTO guest_upload_logs (
                    transfer_id, ip, device_name, location, filename,
                    extension, size_bytes, chunk_count, uploaded_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(transfer_id) DO UPDATE SET
                    size_bytes=excluded.size_bytes,
                    chunk_count=excluded.chunk_count,
                    uploaded_at=excluded.uploaded_at
                """,
                (clean_tid, clean_ip, clean_dev, clean_loc, clean_name, clean_ext, clean_size, clean_chunks, now),
            )
            conn.execute(
                """
                DELETE FROM guest_upload_logs
                WHERE transfer_id NOT IN (
                    SELECT transfer_id FROM guest_upload_logs
                    ORDER BY uploaded_at DESC
                    LIMIT ?
                )
                """,
                (self.MAX_ROWS,),
            )
            conn.commit()
        return {
            "transfer_id": clean_tid,
            "ip": clean_ip,
            "device_name": clean_dev,
            "location": clean_loc,
            "filename": clean_name,
            "extension": clean_ext,
            "size_bytes": clean_size,
            "chunk_count": clean_chunks,
            "uploaded_at": now,
        }

    def list_uploads(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return strictly metadata-only upload records (exact allowlisted keys)."""
        cap = max(1, min(int(limit), self.MAX_ROWS))
        with self._lock, contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT transfer_id, ip, device_name, location, filename,
                       extension, size_bytes, chunk_count, uploaded_at
                FROM guest_upload_logs
                ORDER BY uploaded_at DESC
                LIMIT ?
                """,
                (cap,),
            ).fetchall()
        return [
            {
                "transfer_id": str(r["transfer_id"]),
                "ip": str(r["ip"]),
                "device_name": str(r["device_name"]),
                "location": str(r["location"]),
                "filename": str(r["filename"]),
                "extension": str(r["extension"]),
                "size_bytes": int(r["size_bytes"] or 0),
                "chunk_count": int(r["chunk_count"] or 0),
                "uploaded_at": str(r["uploaded_at"]),
            }
            for r in rows
        ]
