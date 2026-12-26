"""Repeatable standalone Windows x64 TAMS.exe builder and hygiene auditor.

Builds into a fresh temporary candidate directory under ``%TEMP%`` by default
so existing ZIP releases under ``dist/`` are never overwritten unless explicitly
requested with ``--out-dir``.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR / "src"))

from tams import APP_NAME, RELEASE_DATE, __version__
from tams.adapters.relay_adapter import validate_relay_url
from tams.security import redact_secrets

FORBIDDEN_TOC_NAMES = (
    ".env",
    "config.json",
    "tams_settings.json",
    "tams_ui_history.db",
    "tams_ui_runs",
    "window_state.json",
    "instance.json",
    "tams.pid",
)

FORBIDDEN_TOC_FRAGMENTS = (
    ".db-journal",
    ".db-wal",
    "__pycache__",
    "tests/",
    "tests\\",
)

SECRET_PATTERNS = [
    re.compile(r"discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]{20,}"),
    re.compile(r"\b[MN][A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}\b"),
    re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"[0-9a-f]{32}\.r2\.cloudflarestorage\.com"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
]

KNOWN_EXAMPLE_PLACEHOLDERS = (
    "https://YOUR_ACCOUNT_ID.r2.cloudflarestorage.com",
    "paste bot token",
    "insert bot token",
    "insert token",
)

ALLOWLISTED_TEXT_INPUTS = (
    "src/tams/ui_static.html",
    "src/tams/ui_theme.css",
    "src/tams/ui_shared.js",
    "src/tams/locales.json",
    "config.example.json",
    "phase4-output/summary_comparison.csv",
    "phase8-output/matrix_results.json",
    "phase12-output/simulation_runs.csv",
    "phase23-output/adaptive_summary.json",
    "phase65-output/data/ablation_summary.json",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_version_tuple(ver: str) -> tuple[int, int, int, int]:
    parts = [int(p) for p in re.findall(r"\d+", ver)[:4]]
    while len(parts) < 4:
        parts.append(0)
    return (parts[0], parts[1], parts[2], parts[3])


def _write_version_resource(path: Path) -> None:
    vt = _parse_version_tuple(__version__)
    content = f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={vt},
    prodvers={vt},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '040904B0',
        [
          StringStruct('CompanyName', 'TAMS Course Project'),
          StringStruct('FileDescription', 'TAMS Overlay Scheduler Desktop'),
          StringStruct('FileVersion', '{vt[0]}.{vt[1]}.{vt[2]}.{vt[3]}'),
          StringStruct('InternalName', 'TAMS'),
          StringStruct('OriginalFilename', 'TAMS.exe'),
          StringStruct('ProductName', '{APP_NAME}'),
          StringStruct('ProductVersion', '{__version__}'),
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""
    path.write_text(content, encoding="utf-8")


def _scan_allowlisted_inputs() -> None:
    for rel in ALLOWLISTED_TEXT_INPUTS:
        p = ROOT_DIR / rel
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        scan_text = text
        if p.name == "config.example.json":
            for ph in KNOWN_EXAMPLE_PLACEHOLDERS:
                scan_text = scan_text.replace(ph, "")
        if redact_secrets(scan_text) != scan_text:
            raise RuntimeError(f"redact_secrets flagged potential secret in build input: {rel}")
        for pat in SECRET_PATTERNS:
            if pat.search(scan_text):
                raise RuntimeError(f"Secret regex matched in build input: {rel}")


def _audit_exe_archive(exe_path: Path) -> dict[str, object]:
    """Inspect PyInstaller CArchive TOC for forbidden files or cache leakage."""
    from PyInstaller.archive.readers import CArchiveReader

    reader = CArchiveReader(str(exe_path))
    entries = sorted(str(name) for name in reader.toc.keys())
    flagged: list[str] = []
    for name in entries:
        low = name.lower()
        base = Path(name).name.lower()
        if base in FORBIDDEN_TOC_NAMES:
            flagged.append(name)
        elif any(frag in low for frag in FORBIDDEN_TOC_FRAGMENTS):
            flagged.append(name)
    if flagged:
        raise RuntimeError(f"Forbidden entries found in TAMS.exe archive: {flagged}")

    required_substrings = (
        "ui_static.html",
        "ui_theme.css",
        "ui_shared.js",
        "locales.json",
        "tams_logo.png",
        "tams.ico",
        "startup_splash.mp4",
        "config.example.json",
    )
    missing = [req for req in required_substrings if not any(req in e for e in entries)]
    if missing:
        raise RuntimeError(f"Required allowlisted assets missing from TAMS.exe: {missing}")

    return {"toc_entry_count": len(entries), "forbidden_hits": 0, "missing_required": []}


def _collect_dependency_versions() -> dict[str, str]:
    pkgs = (
        "pyinstaller",
        "pywebview",
        "pythonnet",
        "clr_loader",
        "cffi",
        "httpx",
        "anyio",
        "certifi",
        "h11",
        "httpcore",
        "idna",
        "bottle",
        "typing_extensions",
    )
    versions: dict[str, str] = {}
    for pkg in pkgs:
        try:
            versions[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            continue
    return versions


def _write_license_notices(path: Path, deps: dict[str, str]) -> None:
    lines = [
        f"{APP_NAME} v{__version__} — Third-Party License Notices",
        "=" * 60,
        "",
        "This standalone Windows x64 candidate bundles the following major",
        "open-source runtimes and libraries:",
        "",
        "- Python (CPython) — PSF License Agreement (https://docs.python.org/3/license.html)",
        "- PyInstaller — GPL v2+ with bootloader exception allowing proprietary/standalone distribution",
        "- pywebview — BSD 3-Clause License",
        "- pythonnet / clr_loader — MIT License",
        "- httpx / httpcore / anyio / certifi / h11 / idna / cffi / bottle — BSD/MIT/MPL-2.0/Apache-2.0",
        "- Microsoft Edge WebView2 Runtime — Not bundled; uses the Windows host's installed",
        "  Evergreen Runtime under Microsoft's WebView2 redistribution terms (default-browser",
        "  fallback is used automatically when absent offline).",
        "",
        "Pinned component versions observed at build time:",
    ]
    for k, v in sorted(deps.items()):
        lines.append(f"  {k}=={v}")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def build_windows_exe(*, out_dir: Path | None = None, relay_url: str = "") -> Path:
    _scan_allowlisted_inputs()
    clean_relay_url = validate_relay_url(relay_url) if relay_url else ""

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    if out_dir is None:
        target_dir = Path(tempfile.gettempdir()) / f"tams_exe_candidate_{__version__}_{stamp}"
    else:
        target_dir = out_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    work_root = Path(tempfile.mkdtemp(prefix="tams_pyi_work_"))
    version_file = work_root / "version_info.txt"
    _write_version_resource(version_file)

    env = dict(os.environ)
    env["TAMS_PYI_VERSION_FILE"] = str(version_file)
    if clean_relay_url:
        relay_cfg_path = work_root / "relay_config.json"
        relay_cfg_path.write_text(json.dumps({"default_relay_url": clean_relay_url}, indent=2) + "\n", encoding="utf-8")
        env["TAMS_PYI_RELAY_CONFIG"] = str(relay_cfg_path)
    else:
        env.pop("TAMS_PYI_RELAY_CONFIG", None)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--distpath",
        str(target_dir),
        "--workpath",
        str(work_root / "build"),
        str(ROOT_DIR / "tams.spec"),
    ]
    print(f"[BUILD] Running: {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=str(ROOT_DIR), env=env, check=True)

    exe_path = target_dir / "TAMS.exe"
    if not exe_path.is_file():
        raise RuntimeError(f"Expected executable not produced: {exe_path}")

    audit = _audit_exe_archive(exe_path)
    deps = _collect_dependency_versions()
    _write_license_notices(target_dir / "THIRD_PARTY_LICENSES.txt", deps)

    exe_sha = _sha256_file(exe_path)
    manifest = {
        "app": APP_NAME,
        "version": __version__,
        "release_date": RELEASE_DATE,
        "built_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "python_version": sys.version,
        "platform": platform.platform(),
        "architecture": platform.architecture()[0],
        "artifact": "TAMS.exe",
        "size_bytes": exe_path.stat().st_size,
        "sha256": exe_sha,
        "signed": False,
        "window_host": "pywebview (Edge WebView2 Runtime, with offline default-browser fallback)",
        "admin_auth_default": "Built-in salted PBKDF2-SHA256 hash active (override via TAMS.exe --setup-admin or <data_dir>/.env)",
        "dependencies": deps,
        "archive_audit": audit,
    }
    (target_dir / "BUILD_MANIFEST.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )

    sums_targets = sorted(p for p in target_dir.iterdir() if p.is_file() and p.name != "SHA256SUMS.txt")
    sums_lines = [f"{_sha256_file(p)}  {p.name}" for p in sums_targets]
    (target_dir / "SHA256SUMS.txt").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    print(f"[BUILD] CANDIDATE_DIR={target_dir}", flush=True)
    print(f"[BUILD] EXE_SIZE_BYTES={exe_path.stat().st_size}", flush=True)
    print(f"[BUILD] EXE_SHA256={exe_sha}", flush=True)
    print(f"[BUILD] ARCHIVE_AUDIT={json.dumps(audit)}", flush=True)
    return target_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="Build standalone Windows x64 TAMS.exe candidate")
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Explicit output directory (defaults to a fresh temp candidate directory; never overwrites dist/)",
    )
    parser.add_argument(
        "--relay-url",
        default="",
        help="Optional public HTTPS backend relay URL bundled as default_relay_url in relay_config.json (never a secret)",
    )
    args = parser.parse_args()
    out_dir = Path(args.out_dir) if args.out_dir else None
    build_windows_exe(out_dir=out_dir, relay_url=args.relay_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
