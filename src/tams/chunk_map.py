"""Secret-free visual chunk map data model and grouping helpers (Phases 69 & 78).

Converts actual recorded ``TransferManifest`` entries (and optional persisted
``chunk_availability`` rows) into structured, accessible payloads for both the
simplified File Details map and the detailed Admin Workspace inspector.

Zero external dependencies (Python stdlib + ``tams.manifest`` / ``tams.security``).
"""

from __future__ import annotations

import math
from typing import Any

from tams.manifest import ChunkState, TransferManifest
from tams.security import redact_secrets

GROUPING_THRESHOLD = 120
MAX_VISIBLE_GROUPS = 64

PROVIDER_STYLES: dict[str, dict[str, str]] = {
    "discord": {"label": "Discord", "short": "DC", "color": "#5865f2", "accent_class": "prov-discord"},
    "r2": {"label": "Cloudflare R2", "short": "R2", "color": "#d97706", "accent_class": "prov-r2"},
    "telegram": {"label": "Telegram", "short": "TG", "color": "#0284c7", "accent_class": "prov-telegram"},
    "seaweedfs": {"label": "SeaweedFS", "short": "SW", "color": "#7c3aed", "accent_class": "prov-seaweedfs"},
    "mock": {"label": "Local Simulator", "short": "MK", "color": "#0f766e", "accent_class": "prov-mock"},
    "unassigned": {"label": "Unassigned", "short": "--", "color": "#64748b", "accent_class": "prov-unassigned"},
}

STATE_LABELS: dict[str, str] = {
    "pending": "Pending",
    "uploaded": "Uploaded",
    "retrieved": "Retrieved",
    "verified": "Verified",
    "failed": "Failed",
    "unknown": "Unknown",
}

STATE_SYMBOLS: dict[str, str] = {
    "pending": "…",
    "uploaded": "↑",
    "retrieved": "↓",
    "verified": "✓",
    "failed": "!",
    "unknown": "?",
}


def provider_style(provider: str) -> dict[str, str]:
    """Return consistent visual style metadata for a provider key."""
    key = str(provider or "unassigned").strip().lower()
    if key in PROVIDER_STYLES:
        return {"provider": key, **PROVIDER_STYLES[key]}
    short = (key[:2].upper() if key else "--")
    label = key.capitalize() if key else "Unassigned"
    return {
        "provider": key or "unassigned",
        "label": label,
        "short": short,
        "color": "#64748b",
        "accent_class": "prov-unassigned",
    }


def normalize_chunk_display_state(raw_state: ChunkState | str | None, *, has_remote_ref: bool) -> str:
    """Normalize manifest ``ChunkState`` into one of 6 explicit display states."""
    if isinstance(raw_state, ChunkState):
        st = raw_state.value.strip().lower()
    else:
        st = str(raw_state or "").strip().lower()
    if st == ChunkState.VERIFIED.value:
        return "verified"
    if st == ChunkState.DOWNLOADED.value:
        return "retrieved"
    if st == ChunkState.FAILED.value:
        return "failed"
    if st == ChunkState.UPLOADED.value:
        return "uploaded" if has_remote_ref else "unknown"
    if st == ChunkState.PENDING.value:
        return "pending"
    return "unknown"


def _nice_group_size(total_chunks: int, max_groups: int = MAX_VISIBLE_GROUPS) -> int:
    raw = math.ceil(total_chunks / max(1, max_groups))
    step = 8
    while step < raw:
        step *= 2
    return step


def _format_size_human(num_bytes: int) -> str:
    b = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if b < 1024.0 or unit == "TiB":
            return f"{b:.0f} B" if unit == "B" else f"{b:.1f} {unit}"
        b /= 1024.0
    return f"{b:.1f} TiB"


def _make_missing_chunk_entry(
    cid: int,
    chunk_size_bytes: int,
    *,
    include_technical: bool,
    reason: str = "Chunk record missing from manifest.",
) -> dict[str, Any]:
    est_offset = int(cid) * max(0, int(chunk_size_bytes or 0))
    p_style = provider_style("unassigned")
    entry: dict[str, Any] = {
        "chunk_id": int(cid),
        "offset": est_offset,
        "size_bytes": 0,
        "size_known": False,
        "end_byte": est_offset,
        "state": "unknown",
        "state_label": STATE_LABELS["unknown"],
        "state_symbol": STATE_SYMBOLS["unknown"],
        "is_missing_record": True,
        "primary_provider": p_style["provider"],
        "primary_label": p_style["label"],
        "primary_short": p_style["short"],
        "primary_color": p_style["color"],
        "primary_destination": "Missing record",
        "destinations": [],
        "replica_count": 0,
        "availability_status": "unknown",
    }
    if include_technical:
        entry["raw_state"] = "missing_record"
        entry["attempts"] = 0
        entry["sha256_prefix"] = ""
        entry["updated_at"] = ""
        entry["availability_message"] = redact_secrets(reason)
    return entry


def _finalize_chunk_map_payload(
    *,
    transfer_id: str,
    filename: str,
    transfer_state: str,
    size_bytes: int,
    chunk_size_bytes: int,
    all_items: list[dict[str, Any]],
    provider_totals: dict[str, dict[str, Any]],
    state_counts: dict[str, int],
    missing_chunk_count: int,
    manifest_missing: bool,
    manifest_error: str,
    include_technical: bool,
    offset: int,
    limit: int,
    group_size: int | None,
    provider_filter: str,
    state_filter: str,
) -> dict[str, Any]:
    prov_f = str(provider_filter or "").strip().lower()
    state_f = str(state_filter or "").strip().lower()
    total_chunks = len(all_items)

    providers_summary = []
    for entry in sorted(provider_totals.values(), key=lambda x: (-x["chunk_count"], x["provider"])):
        share = round((entry["chunk_count"] / total_chunks) * 100.0, 1) if total_chunks > 0 else 0.0
        providers_summary.append({**entry, "share_pct": share})

    if manifest_missing:
        if total_chunks == 0:
            accessible_summary = (
                f"Manifest unavailable for {filename}; chunk count is 0 or unknown."
            )
        else:
            accessible_summary = (
                f"{total_chunks} chunk(s) marked unknown — manifest unavailable ({manifest_error or 'missing'})."
            )
    elif total_chunks == 0:
        accessible_summary = f"Empty file ({filename}, 0 chunks) — metadata only."
    else:
        p_parts = [f"{p['label']} {p['chunk_count']} ({p['share_pct']:.1f}%)" for p in providers_summary]
        s_parts = [f"{cnt} {STATE_LABELS[st].lower()}" for st, cnt in state_counts.items() if cnt > 0]
        missing_note = f" Missing records: {missing_chunk_count}." if missing_chunk_count > 0 else ""
        accessible_summary = (
            f"{total_chunks} chunk(s) ({_format_size_human(size_bytes)}): "
            f"{', '.join(p_parts)}. States: {', '.join(s_parts)}.{missing_note}"
        )

    filtered = all_items
    if prov_f:
        filtered = [
            it
            for it in filtered
            if it["primary_provider"] == prov_f
            or any(d.startswith(f"{prov_f}:") for d in it["destinations"])
        ]
    if state_f:
        filtered = [it for it in filtered if it["state"] == state_f]

    total_filtered = len(filtered)
    safe_offset = max(0, min(int(offset or 0), total_filtered))
    use_grouping = (group_size is not None and int(group_size) > 1) or total_filtered > GROUPING_THRESHOLD

    groups: list[dict[str, Any]] = []
    eff_group_size = 1
    if use_grouping and total_filtered > 0:
        eff_group_size = (
            max(2, int(group_size))
            if (group_size is not None and int(group_size) > 1)
            else _nice_group_size(total_filtered)
        )
        for g_idx, start in enumerate(range(0, total_filtered, eff_group_size)):
            slice_items = filtered[start : start + eff_group_size]
            p_counts: dict[str, int] = {}
            s_counts: dict[str, int] = {}
            total_b = 0
            has_failed = False
            has_unknown = False
            for it in slice_items:
                p_key = it["primary_provider"]
                p_counts[p_key] = p_counts.get(p_key, 0) + 1
                st_key = it["state"]
                s_counts[st_key] = s_counts.get(st_key, 0) + 1
                total_b += int(it["size_bytes"] or 0)
                if st_key == "failed":
                    has_failed = True
                if st_key == "unknown":
                    has_unknown = True
            dom_prov = max(p_counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
            dom_style = provider_style(dom_prov)
            start_cid = slice_items[0]["chunk_id"]
            end_cid = slice_items[-1]["chunk_id"]
            groups.append(
                {
                    "group_index": g_idx,
                    "start_chunk_id": start_cid,
                    "end_chunk_id": end_cid,
                    "label": f"#{start_cid}–{end_cid}",
                    "offset_in_filtered": start,
                    "chunk_count": len(slice_items),
                    "total_bytes": total_b,
                    "dominant_provider": dom_prov,
                    "dominant_label": dom_style["label"],
                    "dominant_short": dom_style["short"],
                    "dominant_color": dom_style["color"],
                    "provider_counts": p_counts,
                    "state_counts": s_counts,
                    "has_failed": has_failed,
                    "has_unknown": has_unknown,
                }
            )
        eff_limit = max(1, min(int(limit or eff_group_size), 256))
    else:
        eff_limit = max(1, min(int(limit or GROUPING_THRESHOLD), 256))

    visible_chunks = filtered[safe_offset : safe_offset + eff_limit] if total_filtered > 0 else []

    legend_states = [
        {
            "state": k,
            "label": v,
            "symbol": STATE_SYMBOLS[k],
            "count": state_counts.get(k, 0),
        }
        for k, v in STATE_LABELS.items()
    ]

    return {
        "transfer_id": transfer_id,
        "filename": filename,
        "transfer_state": str(transfer_state or ""),
        "size_bytes": int(size_bytes or 0),
        "chunk_size_bytes": int(chunk_size_bytes or 0),
        "total_chunks": total_chunks,
        "filtered_chunks": total_filtered,
        "missing_chunk_count": int(missing_chunk_count),
        "manifest_missing": bool(manifest_missing),
        "manifest_error": redact_secrets(str(manifest_error or "")),
        "include_technical": bool(include_technical),
        "scope": "admin" if include_technical else "guest",
        "is_grouped": bool(groups),
        "group_size": eff_group_size,
        "offset": safe_offset,
        "limit": eff_limit,
        "groups": groups,
        "chunks": visible_chunks,
        "providers_summary": providers_summary,
        "states_summary": state_counts,
        "legend_providers": providers_summary,
        "legend_states": legend_states,
        "accessible_summary": accessible_summary,
        "filters": {"provider": prov_f, "state": state_f},
    }


def build_chunk_map(
    manifest: TransferManifest,
    *,
    chunk_availability: dict[int, dict[str, Any]] | None = None,
    transfer_state: str = "",
    offset: int = 0,
    limit: int = 128,
    group_size: int | None = None,
    provider_filter: str = "",
    state_filter: str = "",
    include_technical: bool = True,
) -> dict[str, Any]:
    """Build a secret-free chunk map payload from actual recorded manifest state."""
    avail_map = chunk_availability or {}

    all_items: list[dict[str, Any]] = []
    provider_totals: dict[str, dict[str, Any]] = {}
    state_counts: dict[str, int] = {k: 0 for k in STATE_LABELS}
    missing_chunk_count = 0

    by_id: dict[int, Any] = {}
    for c in manifest.chunks:
        by_id[int(c.chunk_id)] = c

    declared_count = max(0, int(manifest.chunk_count or 0))
    expected_count = max(declared_count, (max(by_id.keys()) + 1) if by_id else 0)

    for cid in range(expected_count):
        c = by_id.get(cid)
        if c is None:
            missing_chunk_count += 1
            state_counts["unknown"] = state_counts.get("unknown", 0) + 1
            p_style = provider_style("unassigned")
            pt = provider_totals.setdefault(
                p_style["provider"],
                {**p_style, "chunk_count": 0, "bytes": 0},
            )
            pt["chunk_count"] += 1
            all_items.append(
                _make_missing_chunk_entry(
                    cid,
                    int(manifest.chunk_size_bytes or 0),
                    include_technical=include_technical,
                )
            )
            continue

        has_ref = bool(c.remote_refs)
        disp_state = normalize_chunk_display_state(c.state, has_remote_ref=has_ref)
        state_counts[disp_state] = state_counts.get(disp_state, 0) + 1

        dest_labels: list[str] = []
        primary_prov = "unassigned"
        primary_dest = "unassigned"
        if has_ref:
            for ref in c.remote_refs:
                p_key = str(ref.provider or "unknown").strip().lower()
                alias = str(ref.destination_alias or "unknown").strip()
                dest_labels.append(f"{p_key}:{alias}")
            primary_prov = str(c.remote_refs[-1].provider or "unknown").strip().lower()
            primary_dest = dest_labels[-1]

        p_style = provider_style(primary_prov)
        pt = provider_totals.setdefault(
            p_style["provider"],
            {
                **p_style,
                "chunk_count": 0,
                "bytes": 0,
            },
        )
        pt["chunk_count"] += 1
        pt["bytes"] += int(c.size_bytes or 0)

        ca = avail_map.get(cid)
        item: dict[str, Any] = {
            "chunk_id": cid,
            "offset": int(c.offset or 0),
            "size_bytes": int(c.size_bytes or 0),
            "size_known": True,
            "end_byte": int(c.offset or 0) + int(c.size_bytes or 0),
            "state": disp_state,
            "state_label": STATE_LABELS[disp_state],
            "state_symbol": STATE_SYMBOLS[disp_state],
            "is_missing_record": False,
            "primary_provider": p_style["provider"],
            "primary_label": p_style["label"],
            "primary_short": p_style["short"],
            "primary_color": p_style["color"],
            "primary_destination": primary_dest,
            "destinations": dest_labels,
            "replica_count": len(dest_labels),
            "availability_status": str(ca.get("status") or "not_checked") if ca else "not_checked",
        }
        if include_technical:
            sha_val = str(c.sha256 or "")
            item["raw_state"] = str(c.state)
            item["attempts"] = int(c.attempts or 0)
            item["sha256_prefix"] = sha_val[:12] if sha_val else ""
            item["updated_at"] = str(c.updated_at or "")
            item["availability_message"] = redact_secrets(str(ca.get("message") or "")) if ca else ""
        all_items.append(item)

    return _finalize_chunk_map_payload(
        transfer_id=manifest.transfer_id,
        filename=manifest.original_filename,
        transfer_state=str(transfer_state or manifest.state),
        size_bytes=int(manifest.size_bytes),
        chunk_size_bytes=int(manifest.chunk_size_bytes),
        all_items=all_items,
        provider_totals=provider_totals,
        state_counts=state_counts,
        missing_chunk_count=missing_chunk_count,
        manifest_missing=False,
        manifest_error="",
        include_technical=include_technical,
        offset=offset,
        limit=limit,
        group_size=group_size,
        provider_filter=provider_filter,
        state_filter=state_filter,
    )


def build_missing_manifest_chunk_map(
    *,
    transfer_id: str,
    filename: str,
    size_bytes: int = 0,
    chunk_size_bytes: int = 0,
    chunk_count: int = 0,
    transfer_state: str = "",
    reason: str = "Manifest file is missing or unreadable.",
    offset: int = 0,
    limit: int = 128,
    group_size: int | None = None,
    provider_filter: str = "",
    state_filter: str = "",
    include_technical: bool = True,
) -> dict[str, Any]:
    """Return an explicit unknown-state chunk map when a manifest cannot be read."""
    safe_count = max(0, int(chunk_count or 0))
    safe_reason = redact_secrets(str(reason or "Manifest file is missing or unreadable."))
    state_counts: dict[str, int] = {k: 0 for k in STATE_LABELS}
    provider_totals: dict[str, dict[str, Any]] = {}
    all_items: list[dict[str, Any]] = []

    if safe_count > 0:
        p_style = provider_style("unassigned")
        provider_totals[p_style["provider"]] = {
            **p_style,
            "chunk_count": safe_count,
            "bytes": 0,
        }
        state_counts["unknown"] = safe_count
        for cid in range(safe_count):
            all_items.append(
                _make_missing_chunk_entry(
                    cid,
                    int(chunk_size_bytes or 0),
                    include_technical=include_technical,
                    reason=safe_reason,
                )
            )

    return _finalize_chunk_map_payload(
        transfer_id=str(transfer_id),
        filename=str(filename or transfer_id),
        transfer_state=str(transfer_state or "unknown"),
        size_bytes=int(size_bytes or 0),
        chunk_size_bytes=int(chunk_size_bytes or 0),
        all_items=all_items,
        provider_totals=provider_totals,
        state_counts=state_counts,
        missing_chunk_count=safe_count,
        manifest_missing=True,
        manifest_error=safe_reason,
        include_technical=include_technical,
        offset=offset,
        limit=limit,
        group_size=group_size,
        provider_filter=provider_filter,
        state_filter=state_filter,
    )
