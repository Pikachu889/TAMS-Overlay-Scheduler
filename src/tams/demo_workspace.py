"""Local demo workspace generator and verbatim Markdown report exporter (Phase 19).

Reuses ``src/tams/dashboard.py`` (Phase 4, 8, 12 saved artifacts) without
fabricating metrics, zero-filling missing values, or storing any credentials.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tams.dashboard import ROOT_DIR, filter_records, load_saved_evaluation_data
from tams.manifest import utc_now_iso
from tams.security import redact_secrets

DEFAULT_DEMO_DIR = ROOT_DIR / "demo-workspace"


def saved_demo_configs() -> list[dict[str, Any]]:
    """Secret-free, human-readable experiment presets for course demos."""
    return [
        {
            "preset_id": "demo-mock-1mib",
            "label": "Quick 1 MiB Mock Round-Trip (offline)",
            "mode": "mock",
            "policy": "tams",
            "chunk_size_bytes": 262_144,
            "destinations": ["mock:tams-mock-1", "mock:tams-mock-2", "mock:tams-mock-3"],
            "sample_file": "sample_boundary_1mib.bin",
        },
        {
            "preset_id": "demo-mock-rr-compare",
            "label": "Round-Robin Baseline 1 MiB (offline)",
            "mode": "mock",
            "policy": "rr",
            "chunk_size_bytes": 262_144,
            "destinations": ["mock:tams-mock-1", "mock:tams-mock-2", "mock:tams-mock-3"],
            "sample_file": "sample_boundary_1mib.bin",
        },
        {
            "preset_id": "demo-live-dual-provider",
            "label": "Live Dual-Provider (Discord + R2; requires local config.json)",
            "mode": "live",
            "policy": "tams",
            "chunk_size_bytes": 524_288,
            "destinations": ["discord:tams-test-1", "discord:tams-test-2", "discord:tams-test-3", "r2:tams-r2-1"],
            "sample_file": "sample_boundary_1mib.bin",
        },
    ]


def setup_demo_workspace(workspace_dir: Path = DEFAULT_DEMO_DIR) -> dict[str, Any]:
    """Create safe deterministic sample files and preset configs locally."""
    workspace_dir.mkdir(parents=True, exist_ok=True)
    samples_dir = workspace_dir / "samples"
    samples_dir.mkdir(parents=True, exist_ok=True)

    sample_specs: list[tuple[str, bytes]] = [
        ("sample_tiny_1b.bin", b"\x42"),
        ("sample_notes.txt", (b"TAMS repeatable demo line.\n" * 2400)[:64 * 1024]),
        ("sample_boundary_1mib.bin", bytes((i * 23) % 256 for i in range(1024 * 1024))),
    ]
    created_files: list[dict[str, Any]] = []
    for name, content in sample_specs:
        target = samples_dir / name
        if not target.is_file() or target.stat().st_size != len(content):
            target.write_bytes(content)
        created_files.append({"filename": name, "path": str(target), "size_bytes": len(content)})

    configs = saved_demo_configs()
    cfg_path = workspace_dir / "demo_configs.json"
    cfg_payload = {
        "schema_version": "1.0",
        "generated_at": utc_now_iso(),
        "note": "Offline-safe demo presets; zero credentials stored.",
        "presets": configs,
    }
    cfg_path.write_text(json.dumps(cfg_payload, indent=2) + "\n", encoding="utf-8")

    return {
        "ok": True,
        "workspace_dir": str(workspace_dir),
        "config_path": str(cfg_path),
        "samples": created_files,
        "presets": configs,
    }


def _fmt_num(val: Any) -> str:
    return "—" if val is None else str(val)


def export_markdown_report(
    root: Path = ROOT_DIR,
    *,
    mode: str = "all",
    policy: str = "all",
    run_label: str = "TAMS Course Demo Report",
) -> str:
    """Build a verbatim Markdown report from saved evaluation artifacts."""
    safe_label = redact_secrets(run_label.strip() or "TAMS Course Demo Report")[:120]
    data = load_saved_evaluation_data(root)
    filtered = filter_records(data["records"], mode=mode, policy=policy)

    lines: list[str] = [
        f"# {safe_label}",
        "",
        f"**Generated:** {utc_now_iso()}  ",
        f"**Filter scope:** `mode={mode}`, `policy={policy}`  ",
        f"**Rows included:** {len(filtered)}  ",
        "**Secrets policy:** Zero tokens, webhook URLs, S3 keys, or raw file contents included.",
        "",
        "## 1. Measurement Scope & Honest Limitations",
        "",
        "- `simulated` / `mock` rows are deterministic local runs — **never** presented as live internet throughput.",
        "- `live` rows come strictly from saved team-owned test runs (Discord + Cloudflare R2; Telegram blocked in Pakistan).",
        "- Discord and Telegram are chat platforms **not designed for storage** (no long-term retention or SLA guarantee).",
        "- Missing metrics in saved artifacts are shown as `—` (never zero-filled or interpolated).",
        "",
        "## 2. Verbatim Evaluation Rows",
        "",
        "| Source | Case / Workload | Mode | Policy | Uploaded (B) | Downloaded (B) | Verified (B) | Up (s) | Down (s) | Total (s) | 429s | Reroutes | SHA OK |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for r in filtered:
        lines.append(
            f"| {r['source']} | `{r['case_id']}` | `{r['mode']}` | `{r['policy']}` "
            f"| {r['bytes_uploaded']} | {r['bytes_downloaded']} | {r['bytes_verified']} "
            f"| {_fmt_num(r['upload_duration_s'])} | {_fmt_num(r['download_duration_s'])} | {_fmt_num(r['total_duration_s'])} "
            f"| {r['http_429s']} | {r['reroutes']} | {r['sha_verified']} |"
        )

    lines.extend(["", "## 3. Missing Metrics Flagged Explicitly", ""])
    for src in data["sources"]:
        missing = src.get("missing") or []
        label = ", ".join(missing) if missing else "None"
        lines.append(f"- `{src['source']}` ({src['rows']} rows) — missing: **{label}**")

    lines.extend(
        [
            "",
            "## 4. Saved Chart Artifacts",
            "",
            "- `phase8-output/phase8_summary.png` (Phase 8 RR vs. TAMS mock + live headline bytes)",
            "- `phase12-output/phase12_comparison.png` (Phase 12 simulated upload/download durations ± 1 SD)",
            "- `phase4-output/cumulative_transfer.png` & `phase4-output/request_outcomes.png` (Phase 4 live Discord 10-run pilot)",
            "",
        ]
    )
    return "\n".join(lines)
