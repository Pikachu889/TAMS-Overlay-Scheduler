"""Pre-upload transfer planning and duration/disk estimation (Phase 67).

Pure, secret-free planning helper computing:
  - selected filenames (basenames only — no raw local paths), total bytes, chunk counts
  - eligible vs. ineligible destinations under provider chunk-size constraints
  - historical upload duration estimate with explicit uncertainty bands
  - temporary local disk requirements (staging chunks, manifest metadata, optional round-trip)
  - expandable advanced scheduling details

Zero external dependencies (Python stdlib + ``tams.settings`` / ``tams.security``).
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tams.replication import evaluate_placement_coverage
from tams.security import redact_secrets
from tams.settings import PROVIDER_MAX_CHUNK_BYTES

MANIFEST_BASE_BYTES = 4_096
MANIFEST_PER_CHUNK_BYTES = 512
MIN_HIGH_CONFIDENCE_SAMPLES = 5
MIN_MEDIUM_CONFIDENCE_SAMPLES = 3
LOW_CONFIDENCE_FACTOR_LOW = 0.5
LOW_CONFIDENCE_FACTOR_HIGH = 2.0
MIN_UNCERTAINTY_HALF_FRAC = 0.15

_POLICY_DESCRIPTIONS: dict[str, str] = {
    "tams": "Adaptive completion-time multipath scheduling (EMA, reliability penalty, stale-route exploration, cooldown recovery).",
    "tams_adaptive": "Adaptive completion-time multipath scheduling (EMA, reliability penalty, stale-route exploration, cooldown recovery).",
    "tams_original": "Original Phase 5 token-bucket scheduler (preserved benchmark baseline).",
    "rr": "Static Round-Robin distribution across eligible destinations (baseline).",
}


def estimate_chunk_count(size_bytes: int, chunk_size_bytes: int) -> int:
    """Match ``tams.local_store`` chunk count math exactly."""
    if chunk_size_bytes <= 0:
        raise ValueError(f"chunk_size_bytes must be positive, got {chunk_size_bytes}")
    if size_bytes < 0:
        raise ValueError(f"size_bytes must be non-negative, got {size_bytes}")
    if size_bytes == 0:
        return 0
    return int(math.ceil(size_bytes / chunk_size_bytes))


def _parse_iso_utc(ts: Any) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    raw = ts.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_duration_compact(seconds: float) -> str:
    s = max(0.0, float(seconds))
    if s < 1.0:
        return "< 1s"
    if s < 60.0:
        return f"{round(s):.0f}s"
    mins, rem_s = divmod(int(round(s)), 60)
    if mins < 60:
        return f"{mins}m {rem_s}s" if rem_s else f"{mins}m"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs}h {rem_m}m" if rem_m else f"{hrs}h"


def evaluate_destination_eligibility(
    selected_destinations: list[str],
    available_destinations: list[dict[str, Any]],
    chunk_size_bytes: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int | None]:
    """Partition selected destinations into eligible vs. ineligible under chunk-size caps."""
    avail_map: dict[str, dict[str, Any]] = {
        str(d.get("id", "")).strip(): d for d in (available_destinations or []) if d.get("id")
    }
    seen: set[str] = set()
    eligible: list[dict[str, Any]] = []
    ineligible: list[dict[str, Any]] = []
    caps: list[int] = []

    for raw_id in selected_destinations or []:
        dest_id = str(raw_id or "").strip()
        if not dest_id or dest_id in seen:
            continue
        seen.add(dest_id)

        meta = avail_map.get(dest_id)
        if meta is not None:
            provider = str(meta.get("provider") or dest_id.split(":", 1)[0]).strip().lower()
            alias = str(meta.get("alias") or (dest_id.split(":", 1)[1] if ":" in dest_id else dest_id))
            configured = bool(meta.get("configured"))
            max_mib = meta.get("max_chunk_mib")
            if isinstance(max_mib, (int, float)) and max_mib > 0:
                max_chunk_bytes = int(max_mib) * 1024 * 1024
            else:
                max_chunk_bytes = PROVIDER_MAX_CHUNK_BYTES.get(provider, 16 * 1024 * 1024)
            unavailable_reason = str(meta.get("unavailable_reason") or "").strip()
        else:
            provider = dest_id.split(":", 1)[0].strip().lower()
            alias = dest_id.split(":", 1)[1].strip() if ":" in dest_id else dest_id
            configured = False
            max_chunk_bytes = PROVIDER_MAX_CHUNK_BYTES.get(provider, 16 * 1024 * 1024)
            unavailable_reason = "Destination is not configured or unrecognized."

        entry = {
            "id": dest_id,
            "provider": provider,
            "alias": alias,
            "configured": configured,
            "max_chunk_bytes": max_chunk_bytes,
            "max_chunk_mib": round(max_chunk_bytes / (1024 * 1024), 2),
        }

        if not configured:
            entry["eligible"] = False
            entry["reason"] = redact_secrets(unavailable_reason or "Destination is not configured.")
            ineligible.append(entry)
            continue

        if chunk_size_bytes > max_chunk_bytes:
            chunk_kib = chunk_size_bytes / 1024.0
            chunk_lbl = f"{chunk_kib / 1024.0:.1f} MiB" if chunk_size_bytes >= 1024 * 1024 else f"{chunk_kib:.0f} KiB"
            entry["eligible"] = False
            entry["reason"] = (
                f"Chunk size ({chunk_lbl}) exceeds {provider} limit "
                f"({entry['max_chunk_mib']:g} MiB)."
            )
            ineligible.append(entry)
            continue

        entry["eligible"] = True
        entry["reason"] = ""
        eligible.append(entry)
        caps.append(max_chunk_bytes)

    effective_cap = min(caps) if caps else None
    return eligible, ineligible, effective_cap


def extract_historical_throughputs(
    history_rows: list[dict[str, Any]] | None,
    *,
    mode: str,
) -> list[float]:
    """Extract positive historical upload throughput samples (bytes/sec) for ``mode``."""
    target_mode = str(mode or "mock").strip().lower()
    samples: list[float] = []
    for row in history_rows or []:
        if row.get("deleted_at"):
            continue
        state = str(row.get("state") or "").strip().lower()
        if state not in ("uploaded", "downloaded", "verified"):
            continue
        row_mode = str(row.get("mode") or "mock").strip().lower()
        if row_mode != target_mode:
            continue
        bytes_up = float(row.get("bytes_uploaded") or 0)
        if bytes_up <= 0:
            continue

        tp_bps = row.get("upload_throughput_bps")
        if tp_bps is not None:
            try:
                val = float(tp_bps)
                if math.isfinite(val) and val > 0:
                    samples.append(val)
                    continue
            except (TypeError, ValueError):
                pass

        dur_s = row.get("upload_duration_s")
        if dur_s is not None:
            try:
                d_val = float(dur_s)
                if math.isfinite(d_val) and d_val > 0.05:
                    samples.append(bytes_up / d_val)
                    continue
            except (TypeError, ValueError):
                pass

        if state == "uploaded":
            t0 = _parse_iso_utc(row.get("created_at"))
            t1 = _parse_iso_utc(row.get("updated_at"))
            if t0 is not None and t1 is not None:
                delta = (t1 - t0).total_seconds()
                if 0.05 <= delta <= 86_400.0:
                    samples.append(bytes_up / delta)
    return samples


def estimate_duration(
    total_bytes: int,
    throughput_samples_bps: list[float],
    *,
    mode: str,
) -> dict[str, Any]:
    """Estimate upload duration with explicit uncertainty bounds from historical samples."""
    clean_samples = [float(s) for s in (throughput_samples_bps or []) if math.isfinite(s) and s > 0]
    n = len(clean_samples)

    if total_bytes <= 0:
        return {
            "available": True,
            "estimated_seconds": 0.0,
            "min_seconds": 0.0,
            "max_seconds": 0.0,
            "confidence": "high",
            "sample_count": n,
            "median_mbps": None,
            "observed_min_mbps": None,
            "observed_max_mbps": None,
            "label": "< 1s (empty file)",
            "uncertainty_note": "Empty file requires manifest metadata only.",
        }

    if n == 0:
        return {
            "available": False,
            "estimated_seconds": None,
            "min_seconds": None,
            "max_seconds": None,
            "confidence": "none",
            "sample_count": 0,
            "median_mbps": None,
            "observed_min_mbps": None,
            "observed_max_mbps": None,
            "label": "Unavailable",
            "uncertainty_note": (
                f"No prior completed {mode} uploads recorded yet — duration cannot be estimated reliably."
            ),
        }

    obs_min_mbps = min(clean_samples) * 8.0 / 1_000_000.0
    obs_max_mbps = max(clean_samples) * 8.0 / 1_000_000.0

    if n < MIN_MEDIUM_CONFIDENCE_SAMPLES:
        mean_bps = statistics.fmean(clean_samples)
        est_s = total_bytes / mean_bps
        min_s = min(est_s * LOW_CONFIDENCE_FACTOR_LOW, total_bytes / max(clean_samples))
        max_s = max(est_s * LOW_CONFIDENCE_FACTOR_HIGH, total_bytes / min(clean_samples))
        confidence = "low"
        center_mbps = mean_bps * 8.0 / 1_000_000.0
        note = (
            f"Low confidence: based on only {n} historical {mode} upload(s) "
            f"(~{center_mbps:.2f} Mbps). Actual speed may vary widely."
        )
    else:
        med_bps = statistics.median(clean_samples)
        est_s = total_bytes / med_bps
        emp_min = total_bytes / max(clean_samples)
        emp_max = total_bytes / min(clean_samples)
        min_s = min(emp_min, est_s * (1.0 - MIN_UNCERTAINTY_HALF_FRAC))
        max_s = max(emp_max, est_s * (1.0 + MIN_UNCERTAINTY_HALF_FRAC))
        mean_bps = statistics.fmean(clean_samples)
        cv = (statistics.pstdev(clean_samples) / mean_bps) if mean_bps > 0 else 1.0
        confidence = "high" if (n >= MIN_HIGH_CONFIDENCE_SAMPLES and cv <= 0.25) else "medium"
        center_mbps = med_bps * 8.0 / 1_000_000.0
        note = (
            f"{confidence.capitalize()} confidence: median of {n} historical {mode} uploads "
            f"({obs_min_mbps:.2f}–{obs_max_mbps:.2f} Mbps observed)."
        )

    return {
        "available": True,
        "estimated_seconds": round(est_s, 2),
        "min_seconds": round(min_s, 2),
        "max_seconds": round(max_s, 2),
        "confidence": confidence,
        "sample_count": n,
        "median_mbps": round(center_mbps, 2),
        "observed_min_mbps": round(obs_min_mbps, 2),
        "observed_max_mbps": round(obs_max_mbps, 2),
        "label": f"~{_format_duration_compact(est_s)} ({_format_duration_compact(min_s)} – {_format_duration_compact(max_s)})",
        "uncertainty_note": note,
    }


def estimate_temp_disk(
    total_bytes: int,
    total_chunks: int,
    *,
    verify_round_trip: bool = False,
    free_disk_bytes: int | None = None,
) -> dict[str, Any]:
    """Estimate local temporary disk space required for staging, manifest, and optional round-trip."""
    chunk_staging = max(0, int(total_bytes))
    manifest_overhead = MANIFEST_BASE_BYTES + max(0, int(total_chunks)) * MANIFEST_PER_CHUNK_BYTES
    round_trip_buffer = (chunk_staging * 2) if verify_round_trip else 0
    total_required = chunk_staging + manifest_overhead + round_trip_buffer

    free_val = int(free_disk_bytes) if free_disk_bytes is not None and free_disk_bytes >= 0 else None
    sufficient = True if free_val is None else (free_val >= total_required)
    tight = bool(free_val is not None and sufficient and free_val < int(total_required * 1.10))

    warning = ""
    if not sufficient and free_val is not None:
        warning = (
            f"Insufficient local disk space: need ~{total_required / (1024 * 1024):.1f} MiB "
            f"but only {free_val / (1024 * 1024):.1f} MiB is free."
        )
    elif tight and free_val is not None:
        warning = (
            f"Low disk headroom: {free_val / (1024 * 1024):.1f} MiB free for "
            f"~{total_required / (1024 * 1024):.1f} MiB estimated temporary files."
        )

    return {
        "chunk_staging_bytes": chunk_staging,
        "manifest_overhead_bytes": manifest_overhead,
        "round_trip_buffer_bytes": round_trip_buffer,
        "total_required_bytes": total_required,
        "free_disk_bytes": free_val,
        "sufficient_space": sufficient,
        "tight_headroom": tight,
        "warning": warning,
    }


def build_transfer_plan(
    *,
    files: list[dict[str, Any]],
    destinations: list[str],
    available_destinations: list[dict[str, Any]],
    chunk_size_bytes: int,
    policy: str = "tams",
    replication_factor: int = 1,
    replication_policy: str = "default",
    relay_url: str = "",
    verify_round_trip: bool = False,
    history_rows: list[dict[str, Any]] | None = None,
    free_disk_bytes: int | None = None,
) -> dict[str, Any]:
    """Build a complete, secret-free pre-upload transfer plan summary."""
    warnings: list[str] = []
    blocking_errors: list[str] = []

    if chunk_size_bytes <= 0:
        blocking_errors.append("Chunk size must be a positive number of bytes.")
        safe_chunk_size = 1
    else:
        safe_chunk_size = int(chunk_size_bytes)

    eff_replication = max(1, int(replication_factor or 1))
    norm_policy = str(policy or "tams").strip().lower()
    if norm_policy not in _POLICY_DESCRIPTIONS:
        norm_policy = "tams"

    plan_files: list[dict[str, Any]] = []
    total_bytes = 0
    total_chunks = 0
    empty_count = 0

    for item in files or []:
        raw_name = str(item.get("filename") or "").strip()
        basename = Path(raw_name).name if raw_name else "unnamed"
        err = str(item.get("error") or "").strip()
        exists = bool(item.get("exists", True))
        if err or not exists:
            blocking_errors.append(redact_secrets(err or f"File not accessible: {basename}"))
            plan_files.append(
                {
                    "filename": basename,
                    "size_bytes": 0,
                    "chunk_count": 0,
                    "is_empty": False,
                    "exists": False,
                    "error": redact_secrets(err or "File not accessible"),
                }
            )
            continue

        sz = max(0, int(item.get("size_bytes") or 0))
        cc = estimate_chunk_count(sz, safe_chunk_size)
        is_empty = sz == 0
        if is_empty:
            empty_count += 1
        total_bytes += sz
        total_chunks += cc
        plan_files.append(
            {
                "filename": basename,
                "size_bytes": sz,
                "chunk_count": cc,
                "is_empty": is_empty,
                "exists": True,
                "error": "",
            }
        )

    if not plan_files:
        blocking_errors.append("Select at least one file to plan an upload.")

    if empty_count > 0:
        warnings.append(
            f"{empty_count} empty file(s) selected — manifest metadata will be created with 0 chunks."
        )

    eligible, ineligible, effective_max_chunk = evaluate_destination_eligibility(
        destinations, available_destinations, safe_chunk_size
    )
    if not destinations:
        blocking_errors.append("Select at least one destination.")
    elif not eligible:
        blocking_errors.append(
            "No selected destination is eligible with the current chunk size and configuration."
        )
    elif ineligible:
        names = ", ".join(d["id"] for d in ineligible)
        warnings.append(
            f"{len(ineligible)} selected destination(s) excluded for this transfer: {names}."
        )

    if eligible and eff_replication > len(eligible):
        warnings.append(
            f"Replication factor ({eff_replication}) exceeds eligible destinations ({len(eligible)}); "
            f"chunks can be stored on at most {len(eligible)} distinct route(s)."
        )

    avail_lookup = {str(d.get("id", "")).strip(): d for d in (available_destinations or []) if d.get("id")}
    enriched_eligible = [
        {**e, "via_relay": bool(avail_lookup.get(e["id"], {}).get("via_relay"))}
        for e in eligible
    ]
    replication_coverage = evaluate_placement_coverage(
        enriched_eligible,
        replication_factor=eff_replication,
        replication_policy=replication_policy,
        relay_url=relay_url,
    )
    if replication_coverage["blocking_error"]:
        blocking_errors.append(replication_coverage["blocking_error"])
    elif replication_coverage["warning"]:
        warnings.append(replication_coverage["warning"])

    ref_dests = eligible if eligible else ineligible
    mode = (
        "mock"
        if (ref_dests and all(d["provider"] == "mock" for d in ref_dests))
        else ("mock" if not ref_dests else "live")
    )

    samples = extract_historical_throughputs(history_rows, mode=mode)
    valid_file_count = sum(1 for f in plan_files if f["exists"])
    if valid_file_count == 0:
        duration = {
            "available": False,
            "estimated_seconds": None,
            "min_seconds": None,
            "max_seconds": None,
            "confidence": "none",
            "sample_count": len(samples),
            "median_mbps": None,
            "observed_min_mbps": None,
            "observed_max_mbps": None,
            "label": "Unavailable",
            "uncertainty_note": "Select valid accessible file(s) to estimate duration.",
        }
    else:
        duration = estimate_duration(total_bytes, samples, mode=mode)
    if valid_file_count > 0 and duration["confidence"] in ("none", "low") and total_bytes > 0:
        warnings.append(duration["uncertainty_note"])

    disk = estimate_temp_disk(
        total_bytes,
        total_chunks,
        verify_round_trip=verify_round_trip,
        free_disk_bytes=free_disk_bytes,
    )
    if not disk["sufficient_space"] and disk["warning"]:
        blocking_errors.append(disk["warning"])
    elif disk["warning"]:
        warnings.append(disk["warning"])

    if verify_round_trip and total_bytes > 0:
        warnings.append(
            "Immediate round-trip verification is enabled — additional temporary download and reconstructed space is included."
        )

    can_start = len(blocking_errors) == 0 and len(plan_files) > 0 and len(eligible) > 0

    return {
        "can_start": can_start,
        "is_batch": len(plan_files) > 1,
        "file_count": len(plan_files),
        "files": plan_files,
        "total_bytes": total_bytes,
        "chunk_size_bytes": safe_chunk_size,
        "total_chunks": total_chunks,
        "mode": mode,
        "eligible_destinations": eligible,
        "ineligible_destinations": ineligible,
        "duration": duration,
        "disk": disk,
        "warnings": warnings,
        "blocking_errors": blocking_errors,
        "replication_coverage": replication_coverage,
        "advanced": {
            "policy": norm_policy,
            "policy_description": _POLICY_DESCRIPTIONS[norm_policy],
            "replication_factor": replication_coverage["required_replication_factor"],
            "replication_policy": replication_coverage["policy"],
            "verify_round_trip": bool(verify_round_trip),
            "effective_max_chunk_bytes": effective_max_chunk,
            "historical_sample_count": duration["sample_count"],
            "mode": mode,
        },
    }
