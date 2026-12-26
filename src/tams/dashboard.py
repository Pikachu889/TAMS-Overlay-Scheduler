"""Read-only Performance Dashboard data loader and exporter (Phase 15).

Reads saved evaluation artifacts verbatim (no fabrication, no zero-filling of
missing metrics, zero secrets):
  - ``phase8-output/matrix_results.json`` (mock & live)
  - ``phase12-output/simulation_runs.csv`` (simulated)
  - ``phase4-output/summary_comparison.csv`` (live 10-run upload-only pilot)
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

from tams.runtime_paths import bundle_root

ROOT_DIR = bundle_root()

EXPORT_FIELDS: tuple[str, ...] = (
    "source",
    "case_id",
    "mode",
    "policy",
    "size_bytes",
    "bytes_uploaded",
    "bytes_downloaded",
    "bytes_verified",
    "upload_duration_s",
    "download_duration_s",
    "total_duration_s",
    "upload_mbps",
    "http_429s",
    "reroutes",
    "availability_pct",
    "providers",
    "sha_verified",
    "missing_metrics",
)


def _normalize_policy(raw: str) -> str:
    low = str(raw).strip().lower()
    if low in ("baseline_rr", "rr"):
        return "rr"
    if low == "tams":
        return "tams"
    return low


def load_saved_evaluation_data(root: Path | None = None) -> dict[str, Any]:
    """Load saved Phase 4, 8, and 12 artifacts verbatim without zero-filling."""
    root = root if root is not None else bundle_root()
    records: list[dict[str, Any]] = []
    source_notes: list[dict[str, Any]] = []

    p8_json = root / "phase8-output" / "matrix_results.json"
    if p8_json.is_file():
        rows = json.loads(p8_json.read_text(encoding="utf-8"))
        for r in rows:
            records.append(
                {
                    "source": "phase8",
                    "case_id": str(r["case_id"]),
                    "mode": str(r["mode"]),
                    "policy": _normalize_policy(r["policy"]),
                    "size_bytes": int(r["size_bytes"]),
                    "bytes_uploaded": int(r["bytes_uploaded"]),
                    "bytes_downloaded": int(r["bytes_downloaded"]),
                    "bytes_verified": int(r["bytes_verified"]),
                    "upload_duration_s": None,
                    "download_duration_s": None,
                    "total_duration_s": float(r["duration_s"]),
                    "upload_mbps": float(r["upload_mbps"]),
                    "http_429s": int(r["http_429s"]),
                    "reroutes": int(r["reroutes"]),
                    "availability_pct": None,
                    "providers": str(r.get("providers", "{}")),
                    "sha_verified": bool(r["sha_verified"]),
                    "missing_metrics": ["upload_duration_s", "download_duration_s", "availability_pct"],
                }
            )
        source_notes.append(
            {
                "source": "phase8-output/matrix_results.json",
                "rows": len(rows),
                "missing": ["upload_duration_s", "download_duration_s", "availability_pct"],
            }
        )

    p12_csv = root / "phase12-output" / "simulation_runs.csv"
    if p12_csv.is_file():
        with p12_csv.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        for r in rows:
            records.append(
                {
                    "source": "phase12",
                    "case_id": f"{r['workload']}#{r['run_idx']}",
                    "mode": str(r["mode"]),
                    "policy": _normalize_policy(r["policy"]),
                    "size_bytes": int(r["size_bytes"]),
                    "bytes_uploaded": int(r["bytes_uploaded"]),
                    "bytes_downloaded": int(r["bytes_downloaded"]),
                    "bytes_verified": int(r["bytes_verified"]),
                    "upload_duration_s": float(r["upload_duration_s"]),
                    "download_duration_s": float(r["download_duration_s"]),
                    "total_duration_s": float(r["total_duration_s"]),
                    "upload_mbps": float(r["upload_mbps"]),
                    "http_429s": int(r["http_429s"]),
                    "reroutes": int(r["reroutes"]),
                    "availability_pct": float(r["availability_pct"]),
                    "providers": str(r.get("per_provider_chunks", "{}")),
                    "sha_verified": str(r["sha_verified"]).lower() == "true",
                    "missing_metrics": [],
                }
            )
        source_notes.append(
            {
                "source": "phase12-output/simulation_runs.csv",
                "rows": len(rows),
                "missing": [],
            }
        )

    p4_csv = root / "phase4-output" / "summary_comparison.csv"
    p4_summary: list[dict[str, Any]] = []
    if p4_csv.is_file():
        with p4_csv.open("r", encoding="utf-8", newline="") as handle:
            for r in csv.DictReader(handle):
                p4_summary.append(
                    {
                        "source": "phase4_live_10run",
                        "mode": "live",
                        "policy": _normalize_policy(r["scheduler"]),
                        "runs": int(r["runs"]),
                        "goodput_mean_mbps": float(r["goodput_mean_mbps"]),
                        "goodput_std_mbps": float(r["goodput_std_mbps"]),
                        "penalty_rate_mean_pct": float(r["penalty_rate_mean_pct"]),
                        "penalty_rate_std_pct": float(r["penalty_rate_std_pct"]),
                        "transfer_time_mean_s": float(r["transfer_time_mean_s"]),
                        "transfer_time_std_s": float(r["transfer_time_std_s"]),
                        "bytes_downloaded": None,
                        "bytes_verified": None,
                        "missing_metrics": ["bytes_downloaded", "bytes_verified"],
                    }
                )
        source_notes.append(
            {
                "source": "phase4-output/summary_comparison.csv",
                "rows": len(p4_summary),
                "missing": ["bytes_downloaded", "bytes_verified"],
            }
        )

    return {"records": records, "phase4_summary": p4_summary, "sources": source_notes}


def filter_records(
    records: list[dict[str, Any]],
    *,
    mode: str = "all",
    policy: str = "all",
) -> list[dict[str, Any]]:
    """Filter loaded records by mode (``all|live|mock|simulated``) and policy."""
    mode_low = mode.strip().lower() or "all"
    policy_low = policy.strip().lower() or "all"
    out: list[dict[str, Any]] = []
    for r in records:
        if mode_low != "all" and r["mode"].lower() != mode_low:
            continue
        if policy_low != "all" and r["policy"].lower() != policy_low:
            continue
        out.append(r)
    return out


def export_records_csv(records: list[dict[str, Any]]) -> str:
    """Serialize filtered dashboard records to CSV without fabricating nulls."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(EXPORT_FIELDS))
    writer.writeheader()
    for r in records:
        row: dict[str, Any] = {}
        for col in EXPORT_FIELDS:
            val = r.get(col)
            if col == "missing_metrics":
                row[col] = ";".join(val) if isinstance(val, list) else ""
            elif val is None:
                row[col] = ""
            else:
                row[col] = val
        writer.writerow(row)
    return buf.getvalue()
