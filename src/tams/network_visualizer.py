"""Interactive Network Visualizer backend model (Phase 70).

Reuses Phase 63–65 deterministic shared-bandwidth scenarios and saved benchmark
artifacts to power a side-by-side RR vs. TAMS CN demonstration interface, while
providing a strictly separated live-telemetry snapshot helper for active runs.

Zero external dependencies (stdlib + existing TAMS modules).
Zero secrets or raw local filesystem paths in any output.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tams.chunk_map import provider_style
from tams.network_sim import SCENARIO_IDS, SCENARIOS, ScenarioSpec, SimRunResult, run_simulated_transfer
from tams.runtime_paths import bundle_root

ALLOWED_TAMS_POLICIES: tuple[str, ...] = (
    "tams_adaptive",
    "tams_original",
    "tams_completion",
    "tams_ema",
    "tams_reliability",
)


def _load_saved_benchmarks(root_dir: Path | None) -> dict[str, dict[str, Any]]:
    """Load verified Phase 64/65 aggregate comparison rows if present on disk."""
    base = root_dir if root_dir is not None else bundle_root()
    for rel in (
        Path("phase65-output") / "data" / "ablation_summary.json",
        Path("phase64-output") / "ablation_summary.json",
    ):
        candidate = base / rel
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        n_rep = int(data.get("repetitions") or 0)
        by_key = {(r["scenario_id"], r["policy"]): r for r in data.get("summary", [])}
        out: dict[str, dict[str, Any]] = {}
        for sid in SCENARIO_IDS:
            rr = by_key.get((sid, "rr"))
            ta = by_key.get((sid, "tams_adaptive"))
            if rr and ta:
                out[sid] = {
                    "n": n_rep,
                    "rr_mean_s": rr["completion_time_s"]["mean"],
                    "tams_mean_s": ta["completion_time_s"]["mean"],
                    "g_t_pct": ta.get("g_t_pct_vs_rr"),
                    "g_b_pct": ta.get("g_b_pct_vs_rr"),
                    "verdict": (ta.get("paired_vs_rr") or {}).get("verdict", "unknown"),
                }
        return out
    return {}


def list_visualizer_scenarios(root_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return metadata for all Phase 63–65 scenarios plus saved benchmark stats."""
    saved = _load_saved_benchmarks(root_dir)
    out: list[dict[str, Any]] = []
    for sid in SCENARIO_IDS:
        sc = SCENARIOS[sid]
        has_faults = any(
            bool(r.bandwidth_shifts or r.outage_windows or r.rate_limit is not None)
            for r in sc.routes
        )
        out.append(
            {
                "scenario_id": sc.scenario_id,
                "title": sc.title,
                "description": sc.description,
                "total_bytes": sc.total_bytes,
                "total_chunks": sc.total_chunks,
                "num_workers": sc.num_workers,
                "route_count": len(sc.routes),
                "has_faults": has_faults,
                "saved_benchmark": saved.get(sid),
            }
        )
    return out


def _extract_network_events(scenario: ScenarioSpec) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for r in scenario.routes:
        prev_bw = r.base_bandwidth_bps
        for t_s, new_bw, new_lat in sorted(r.bandwidth_shifts, key=lambda x: x[0]):
            kind = "slowdown" if new_bw < prev_bw else "speedup"
            bw_mbps = round((new_bw * 8.0) / 1_000_000.0, 2)
            events.append(
                {
                    "t": round(float(t_s), 3),
                    "kind": kind,
                    "route_key": r.route_key,
                    "provider": r.provider,
                    "label": (
                        f"{r.route_key} {'slowed to' if kind == 'slowdown' else 'recovered to'} "
                        f"{bw_mbps:.1f} Mbps ({new_lat * 1000:.0f} ms)"
                    ),
                    "bandwidth_mbps": bw_mbps,
                    "latency_ms": round(new_lat * 1000.0, 1),
                }
            )
            prev_bw = new_bw
        for t0, t1 in r.outage_windows:
            events.append(
                {
                    "t": round(float(t0), 3),
                    "kind": "outage_start",
                    "route_key": r.route_key,
                    "provider": r.provider,
                    "label": f"{r.route_key} outage started",
                }
            )
            events.append(
                {
                    "t": round(float(t1), 3),
                    "kind": "outage_end",
                    "route_key": r.route_key,
                    "provider": r.provider,
                    "label": f"{r.route_key} outage ended (route reachable)",
                }
            )
    events.sort(key=lambda e: (e["t"], e["route_key"], e["kind"]))
    return events


def _sample_events(events: list[dict[str, Any]], max_events: int) -> tuple[list[dict[str, Any]], bool]:
    cap = max(20, min(int(max_events), 1000))
    if len(events) <= cap:
        return list(events), False
    priority = [e for e in events if e["outcome"] != "ok" or e.get("rerouted")]
    normal = [e for e in events if e["outcome"] == "ok" and not e.get("rerouted")]
    keep_normal = max(0, cap - len(priority))
    if keep_normal > 0 and normal:
        if len(normal) <= keep_normal:
            chosen_normal = normal
        else:
            step = len(normal) / float(keep_normal)
            chosen_normal = [normal[int(i * step)] for i in range(keep_normal)]
    else:
        chosen_normal = []
    merged = sorted(priority + chosen_normal, key=lambda e: (e["t_complete"], e["t_dispatch"], e["chunk_id"]))
    if len(merged) > cap:
        merged = merged[:cap]
    return merged, True


def _downsample_timeline(points: list[dict[str, float | int]], max_points: int = 160) -> tuple[list[dict[str, float | int]], bool]:
    if len(points) <= max_points:
        return points, False
    out = [points[0]]
    inner_slots = max(1, max_points - 2)
    step = (len(points) - 2) / float(inner_slots)
    for i in range(inner_slots):
        idx = 1 + int(i * step)
        if idx < len(points) - 1:
            out.append(points[idx])
    out.append(points[-1])
    return out, True


def _summarize_side(
    scenario: ScenarioSpec,
    res: SimRunResult,
    *,
    max_events: int,
) -> dict[str, Any]:
    lat_sums: dict[str, float] = {}
    lat_cnts: dict[str, int] = {}
    rl_cnts: dict[str, int] = {}
    to_cnts: dict[str, int] = {}
    reroute_in: dict[str, int] = {}
    milestones: list[dict[str, Any]] = []
    disrupted_routes: set[str] = set()
    total_lat_sum = 0.0
    total_lat_cnt = 0

    for ev in res.trace_events:
        rk = ev["route_key"]
        ev_lat = float(ev["latency_ms"])
        lat_sums[rk] = lat_sums.get(rk, 0.0) + ev_lat
        lat_cnts[rk] = lat_cnts.get(rk, 0) + 1
        total_lat_sum += ev_lat
        total_lat_cnt += 1
        if ev["outcome"] == "429":
            rl_cnts[rk] = rl_cnts.get(rk, 0) + 1
            disrupted_routes.add(rk)
            wait_s = ev.get("retry_after_s") or scenario.default_retry_delay
            milestones.append(
                {
                    "t": ev["t_complete"],
                    "kind": "rate_limit",
                    "route_key": rk,
                    "chunk_id": ev["chunk_id"],
                    "text": f"HTTP 429 on {rk} (chunk #{ev['chunk_id']}, wait {wait_s:.2f}s)",
                }
            )
        elif ev["outcome"] == "timeout":
            to_cnts[rk] = to_cnts.get(rk, 0) + 1
            disrupted_routes.add(rk)
            milestones.append(
                {
                    "t": ev["t_complete"],
                    "kind": "timeout",
                    "route_key": rk,
                    "chunk_id": ev["chunk_id"],
                    "text": f"Timeout on {rk} (chunk #{ev['chunk_id']})",
                }
            )
        elif ev["outcome"] == "ok" and rk in disrupted_routes:
            disrupted_routes.discard(rk)
            milestones.append(
                {
                    "t": ev["t_complete"],
                    "kind": "recovery",
                    "route_key": rk,
                    "chunk_id": ev["chunk_id"],
                    "text": f"Route {rk} recovered (chunk #{ev['chunk_id']} succeeded)",
                }
            )
        if ev.get("rerouted"):
            reroute_in[rk] = reroute_in.get(rk, 0) + 1
            milestones.append(
                {
                    "t": ev["t_dispatch"],
                    "kind": "reroute",
                    "route_key": rk,
                    "chunk_id": ev["chunk_id"],
                    "text": f"Rerouted chunk #{ev['chunk_id']} from {ev['prev_route_key']} → {rk}",
                }
            )

    routes_out: list[dict[str, Any]] = []
    for prof in scenario.routes:
        ps = provider_style(prof.provider)
        rk = prof.route_key
        cnt = lat_cnts.get(rk, 0)
        routes_out.append(
            {
                "route_key": rk,
                "provider": prof.provider,
                "alias": prof.alias,
                "label": ps["label"],
                "short": ps["short"],
                "color": ps["color"],
                "base_bandwidth_mbps": round((prof.base_bandwidth_bps * 8.0) / 1_000_000.0, 2),
                "base_latency_ms": round(prof.base_latency_s * 1000.0, 1),
                "rate_limit": prof.rate_limit,
                "rate_scope": str(prof.rate_scope.value) if hasattr(prof.rate_scope, "value") else str(prof.rate_scope),
                "bytes_sent": int(res.per_route_bytes.get(rk, 0)),
                "chunks_ok": int(res.per_route_chunks.get(rk, 0)),
                "rate_limits": int(rl_cnts.get(rk, 0)),
                "timeouts": int(to_cnts.get(rk, 0)),
                "reroutes_in": int(reroute_in.get(rk, 0)),
                "avg_latency_ms": round(lat_sums.get(rk, 0.0) / cnt, 1) if cnt > 0 else round(prof.base_latency_s * 1000.0, 1),
            }
        )

    raw_points: list[dict[str, float | int]] = []
    for s in res.timeline_samples:
        raw_points.append(
            {
                "t": round(float(s.get("t", 0.0)), 3),
                "cum_bytes": int(s.get("cum_bytes", 0)),
                "goodput_mbps": round(float(s.get("goodput_mbps", 0.0)), 3),
            }
        )
    if not raw_points or raw_points[0]["t"] > 0.0:
        raw_points.insert(0, {"t": 0.0, "cum_bytes": 0, "goodput_mbps": 0.0})
    end_t = round(float(res.completion_time_s), 3)
    end_pt: dict[str, float | int] = {
        "t": end_t,
        "cum_bytes": int(res.total_bytes),
        "goodput_mbps": round(float(res.goodput_mbps), 3),
    }
    if raw_points[-1]["t"] < end_t:
        raw_points.append(end_pt)
    else:
        raw_points[-1] = end_pt
    timeline, timeline_sampled = _downsample_timeline(raw_points, 160)

    avg_latency_ms = round(total_lat_sum / total_lat_cnt, 1) if total_lat_cnt > 0 else None
    recovery_time_available = bool(res.recovery_events > 0)
    missing_metrics: list[str] = []
    if not recovery_time_available:
        missing_metrics.append("recovery_time_seconds")
    if avg_latency_ms is None:
        missing_metrics.append("avg_latency_ms")

    sampled, is_sampled = _sample_events(res.trace_events, max_events)
    milestones.sort(key=lambda m: (m["t"], m["kind"]))

    return {
        "policy": res.policy,
        "completion_time_s": res.completion_time_s,
        "goodput_mbps": res.goodput_mbps,
        "avg_latency_ms": avg_latency_ms,
        "total_chunks": res.total_chunks,
        "total_bytes": res.total_bytes,
        "retry_count": res.retry_count,
        "rate_limited_attempts": res.rate_limited_attempts,
        "failed_requests": res.failed_requests,
        "wait_time_seconds": res.wait_time_seconds,
        "route_changes": res.route_changes,
        "recovery_events": res.recovery_events,
        "recovery_time_seconds": res.recovery_time_seconds,
        "recovery_time_available": recovery_time_available,
        "integrity_verified": res.integrity_verified,
        "routes": routes_out,
        "events": sampled,
        "events_total": len(res.trace_events),
        "events_sampled": is_sampled,
        "timeline": timeline,
        "timeline_total": len(raw_points),
        "timeline_sampled": timeline_sampled,
        "missing_metrics": missing_metrics,
        "milestones": milestones[:80],
    }


def build_simulated_comparison_trace(
    scenario_id: str,
    *,
    seed: int = 6401,
    tams_policy: str = "tams_adaptive",
    max_events: int = 240,
    root_dir: Path | None = None,
) -> dict[str, Any]:
    """Run synchronized RR vs. TAMS simulated comparison trace for Admin visualizer."""
    if scenario_id not in SCENARIOS:
        raise ValueError(f"Unknown scenario_id {scenario_id!r}. Choose from {SCENARIO_IDS}.")
    if tams_policy not in ALLOWED_TAMS_POLICIES:
        raise ValueError(f"Unsupported tams_policy {tams_policy!r}. Choose from {ALLOWED_TAMS_POLICIES}.")

    scenario = SCENARIOS[scenario_id]
    rr_res = run_simulated_transfer(
        scenario, "rr", seed=int(seed), record_timeline=True, record_trace=True
    )
    tams_res = run_simulated_transfer(
        scenario, tams_policy, seed=int(seed), record_timeline=True, record_trace=True
    )

    g_t = (
        round(((rr_res.completion_time_s - tams_res.completion_time_s) / rr_res.completion_time_s) * 100.0, 2)
        if rr_res.completion_time_s > 0
        else None
    )
    g_b = (
        round(((tams_res.goodput_mbps - rr_res.goodput_mbps) / rr_res.goodput_mbps) * 100.0, 2)
        if rr_res.goodput_mbps > 0
        else None
    )

    saved = _load_saved_benchmarks(root_dir).get(scenario_id)
    rr_side = _summarize_side(scenario, rr_res, max_events=max_events)
    tams_side = _summarize_side(scenario, tams_res, max_events=max_events)

    time_max_s = round(max(rr_side["completion_time_s"], tams_side["completion_time_s"], 0.1), 4)
    all_mbps: list[float] = [
        float(rr_side["goodput_mbps"]),
        float(tams_side["goodput_mbps"]),
    ]
    for pt in rr_side["timeline"]:
        all_mbps.append(float(pt["goodput_mbps"]))
    for pt in tams_side["timeline"]:
        all_mbps.append(float(pt["goodput_mbps"]))
    goodput_max_mbps = round(max(all_mbps or [1.0]) * 1.1, 2)

    missing_metrics: list[str] = []
    if saved is None:
        missing_metrics.append("saved_benchmark")
    if not rr_side["recovery_time_available"] and not tams_side["recovery_time_available"]:
        missing_metrics.append("recovery_time_seconds")

    return {
        "mode": "simulated",
        "is_live": False,
        "snapshot_only": False,
        "is_packet_capture": False,
        "mode_badge": "SIMULATED EXPERIMENT",
        "mode_note": (
            "Deterministic shared-bandwidth simulation reusing Phase 63–65 scenarios — "
            "event-driven scheduler trace, not live WAN traffic or literal packet capture."
        ),
        "scenario_id": scenario.scenario_id,
        "title": scenario.title,
        "description": scenario.description,
        "seed": int(seed),
        "total_bytes": scenario.total_bytes,
        "total_chunks": scenario.total_chunks,
        "num_workers": scenario.num_workers,
        "duration_max_s": round(max(rr_res.completion_time_s, tams_res.completion_time_s), 4),
        "chart_scales": {
            "time_max_s": time_max_s,
            "goodput_max_mbps": goodput_max_mbps,
            "bytes_max": int(scenario.total_bytes),
            "units": {
                "time": "s",
                "throughput": "Mbps",
                "latency": "ms",
                "bytes": "B",
            },
        },
        "missing_metrics": missing_metrics,
        "g_t_pct": g_t,
        "g_b_pct": g_b,
        "saved_benchmark": saved,
        "network_events": _extract_network_events(scenario),
        "rr": rr_side,
        "tams": tams_side,
    }


def build_live_telemetry_snapshot(
    *,
    active_status: dict[str, Any],
    destinations: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build strictly labeled live/mock transfer telemetry snapshot (never fake packets)."""
    st = active_status or {}
    is_active = bool(st.get("active"))
    state = str(st.get("state") or "idle").lower()
    raw_mode = str(st.get("mode") or "").lower()
    per_dest = st.get("per_destination_chunks") or {}
    cooldowns = st.get("cooldowns") or {}
    raw_filename = str(st.get("filename") or "")
    filename = Path(raw_filename).name if raw_filename else ""

    if not is_active and state in ("idle", ""):
        mode_badge = "IDLE (LIVE VIEW)"
        mode_label = "live"
        mode_class = "idle"
    elif raw_mode == "mock":
        mode_badge = "LOCAL MOCK ACTIVITY"
        mode_label = "mock"
        mode_class = "mock"
    else:
        mode_badge = "LIVE TELEMETRY"
        mode_label = "live"
        mode_class = "live"

    nodes: list[dict[str, Any]] = []
    for d in destinations or []:
        did = str(d.get("id") or "")
        prov = str(d.get("provider") or did.split(":", 1)[0]).lower()
        ps = provider_style(prov)
        nodes.append(
            {
                "route_key": did,
                "provider": prov,
                "alias": str(d.get("alias") or did),
                "label": ps["label"],
                "short": ps["short"],
                "color": ps["color"],
                "configured": bool(d.get("configured")),
                "chunks_sent": int(per_dest.get(did, 0)),
                "status": str(cooldowns.get(did) or ("ready" if d.get("configured") else "offline")),
                "max_chunk_mib": d.get("max_chunk_mib"),
            }
        )

    configured_providers: list[dict[str, Any]] = []
    for prov_key in ("discord", "telegram", "r2", "seaweedfs", "mock"):
        ps = provider_style(prov_key)
        matching = [n for n in nodes if n["provider"] == prov_key]
        cfg_count = sum(1 for n in matching if n["configured"])
        configured_providers.append(
            {
                "provider": prov_key,
                "label": ps["label"],
                "short": ps["short"],
                "color": ps["color"],
                "configured_count": cfg_count,
                "total_count": len(matching),
                "configured": cfg_count > 0,
            }
        )

    return {
        "mode": mode_label,
        "mode_class": mode_class,
        "is_live": mode_label == "live",
        "snapshot_only": True,
        "is_packet_capture": False,
        "mode_badge": mode_badge,
        "mode_note": (
            "Snapshot-only measurements from the local transfer service — "
            "static counters only, no synthetic animation or literal packet capture."
        ),
        "active": is_active,
        "transfer_id": st.get("transfer_id"),
        "filename": filename,
        "state": state,
        "policy": str(st.get("policy") or "tams"),
        "bytes_uploaded": int(st.get("bytes_uploaded") or 0),
        "bytes_downloaded": int(st.get("bytes_downloaded") or 0),
        "bytes_verified": int(st.get("bytes_verified") or 0),
        "size_bytes": int(st.get("size_bytes") or 0),
        "throughput_mbps": float(st.get("throughput_mbps") or 0.0),
        "elapsed_seconds": float(st.get("elapsed_seconds") or 0.0),
        "has_configured_routes": any(n["configured"] for n in nodes),
        "configured_providers": configured_providers,
        "missing_metrics": [
            "per_chunk_latency_ms",
            "wait_time_seconds",
            "route_changes",
            "packet_timeline",
        ],
        "nodes": nodes,
    }
