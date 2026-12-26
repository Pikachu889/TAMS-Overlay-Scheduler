"""Statistical evaluation, ablation, and sensitivity benchmarking (Phase 64).

Compares six scheduler policies under identical deterministic network traces:
  1. ``rr``               — Static Round-Robin baseline
  2. ``tams_original``    — Preserved Phase 5 token-bucket scheduler
  3. ``tams_completion``  — Completion-time model E_i (Phase 60)
  4. ``tams_ema``         — E_i with EMA smoothing (Phase 61)
  5. ``tams_reliability`` — EMA with reliability scoring R_i (Phase 61)
  6. ``tams_adaptive``    — Full adaptive TAMS (EMA + R_i + 5% exploration + Phase 62 recovery)

All outputs are strictly labeled ``mode="simulated"`` and use Python stdlib only.
Parameter sensitivity sweeps run on disjoint ``TUNING_SCENARIOS`` so the 10
final evaluation scenarios remain held out from tuning.
"""

from __future__ import annotations

import math
import statistics
from typing import Any

from tams.completion_scheduler import CompletionTimeConfig
from tams.contracts import RateLimitScope
from tams.network_sim import (
    SCENARIOS,
    SCENARIO_IDS,
    RouteProfile,
    ScenarioSpec,
    SimRunResult,
    run_simulated_transfer,
)

ABLATION_POLICIES: tuple[str, ...] = (
    "rr",
    "tams_original",
    "tams_completion",
    "tams_ema",
    "tams_reliability",
    "tams_adaptive",
)

# Two-sided 95% Student-t critical values for df = 1..30 (stdlib replacement for scipy.stats.t.ppf).
_T_CRIT_95: dict[int, float] = {
    1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571,
    6: 2.447, 7: 2.365, 8: 2.306, 9: 2.262, 10: 2.228,
    11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145, 15: 2.131,
    16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093, 20: 2.086,
    21: 2.080, 22: 2.074, 23: 2.069, 24: 2.064, 25: 2.060,
    26: 2.056, 27: 2.052, 28: 2.048, 29: 2.045, 30: 2.042,
}

_MIB = 1024 * 1024
_KIB = 1024

# Disjoint tuning topologies — never overlap with SCENARIO_IDS used for final evaluation.
TUNING_SCENARIOS: dict[str, ScenarioSpec] = {
    "tune_dynamic_shift": ScenarioSpec(
        scenario_id="tune_dynamic_shift",
        title="Tuning: dynamic bandwidth shift",
        description="Calibration topology with asymmetric bandwidth shift and jitter (disjoint from eval).",
        routes=(
            RouteProfile(
                "r2", "tams-r2-1", 5.5e6, 0.025, emits_quota_headers=False,
                bandwidth_shifts=((0.9, 1.0e6, 0.140), (2.2, 5.5e6, 0.025)),
                jitter_range_s=(0.0, 0.030),
            ),
            RouteProfile("discord", "tams-test-1", 2.0e6, 0.045, jitter_range_s=(0.0, 0.050)),
            RouteProfile("seaweedfs", "sw-1", 3.0e6, 0.035, emits_quota_headers=False, jitter_range_s=(0.0, 0.020)),
        ),
        file_chunk_sizes=(tuple(512 * _KIB for _ in range(28)),),
        num_workers=3,
    ),
    "tune_flaky_limits": ScenarioSpec(
        scenario_id="tune_flaky_limits",
        title="Tuning: flaky limits & outage",
        description="Calibration topology with rate limits and brief outage (disjoint from eval).",
        routes=(
            RouteProfile(
                "discord", "tams-test-1", 3.5e6, 0.030,
                rate_limit=2, rate_window_s=0.70, rate_scope=RateLimitScope.PER_DESTINATION,
                outage_windows=((0.8, 1.5),), outage_timeout_s=0.18,
            ),
            RouteProfile(
                "telegram", "tams-test-1", 2.8e6, 0.040, emits_quota_headers=False,
                rate_limit=3, rate_window_s=0.90, rate_scope=RateLimitScope.GLOBAL,
            ),
            RouteProfile("r2", "tams-r2-1", 2.2e6, 0.040, emits_quota_headers=False),
        ),
        file_chunk_sizes=(tuple(512 * _KIB for _ in range(24)),),
        num_workers=4,
    ),
}


def t_critical_95(df: int) -> float:
    """Return two-sided 95% Student-t critical value for ``df`` degrees of freedom."""
    if df <= 0:
        return 0.0
    if df in _T_CRIT_95:
        return _T_CRIT_95[df]
    return 1.96


def percentile(values: list[float], p: float) -> float | None:
    """Compute linear-interpolated percentile ``p`` in ``[0, 100]``."""
    if not values:
        return None
    if not (0.0 <= p <= 100.0):
        raise ValueError("Percentile p must be in [0, 100].")
    s = sorted(float(v) for v in values)
    if len(s) == 1:
        return s[0]
    pos = (p / 100.0) * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return s[lo]
    frac = pos - lo
    return s[lo] + frac * (s[hi] - s[lo])


def summarize_sample(values: list[float]) -> dict[str, Any]:
    """Compute n, mean, sample SD, min, max, P50, P95, and 95% CI."""
    n = len(values)
    if n == 0:
        return {
            "n": 0, "mean": None, "std": None, "min": None, "max": None,
            "p50": None, "p95": None, "ci95_low": None, "ci95_high": None, "ci95_half": None,
        }
    vals = [float(v) for v in values]
    mean = statistics.mean(vals)
    sd = statistics.stdev(vals) if n > 1 else 0.0
    half = t_critical_95(n - 1) * (sd / math.sqrt(n)) if n > 1 else 0.0
    return {
        "n": n,
        "mean": round(mean, 6),
        "std": round(sd, 6),
        "min": round(min(vals), 6),
        "max": round(max(vals), 6),
        "p50": round(float(percentile(vals, 50.0)), 6),
        "p95": round(float(percentile(vals, 95.0)), 6),
        "ci95_low": round(mean - half, 6),
        "ci95_high": round(mean + half, 6),
        "ci95_half": round(half, 6),
    }


def compute_time_improvement_pct(t_rr: float, t_tams: float) -> float | None:
    """Compute ``G_T = 100 * (T_RR - T_TAMS) / T_RR``; returns ``None`` if ``T_RR <= 0``."""
    if t_rr <= 0.0:
        return None
    return 100.0 * (float(t_rr) - float(t_tams)) / float(t_rr)


def compute_goodput_improvement_pct(b_rr: float, b_tams: float) -> float | None:
    """Compute ``G_B = 100 * (B_TAMS - B_RR) / B_RR``; returns ``None`` if ``B_RR <= 0``."""
    if b_rr <= 0.0:
        return None
    return 100.0 * (float(b_tams) - float(b_rr)) / float(b_rr)


def paired_comparison(
    baseline_values: list[float],
    candidate_values: list[float],
    *,
    lower_is_better: bool = True,
    tie_tolerance_pct: float = 1.0,
) -> dict[str, Any]:
    """Paired two-sided 95% CI comparison over matched seeds."""
    if len(baseline_values) != len(candidate_values):
        raise ValueError("Paired lists must have identical length.")
    n = len(baseline_values)
    if n == 0:
        return {
            "n_pairs": 0, "mean_diff": None, "std_diff": None,
            "ci95_low": None, "ci95_high": None, "t_stat": None,
            "significant_95": False, "wins": 0, "ties": 0, "losses": 0, "verdict": "tie",
        }
    diffs = [
        (float(b) - float(c)) if lower_is_better else (float(c) - float(b))
        for b, c in zip(baseline_values, candidate_values)
    ]
    mean_d = statistics.mean(diffs)
    sd_d = statistics.stdev(diffs) if n > 1 else 0.0
    se = (sd_d / math.sqrt(n)) if n > 1 else 0.0
    half = t_critical_95(n - 1) * se if n > 1 else 0.0
    ci_lo = mean_d - half
    ci_hi = mean_d + half
    t_stat = (mean_d / se) if se > 0 else (0.0 if mean_d == 0.0 else math.copysign(math.inf, mean_d))

    base_mean = statistics.mean([float(b) for b in baseline_values])
    rel_diff_pct = (abs(mean_d) / base_mean * 100.0) if base_mean > 0 else 0.0

    wins = 0
    ties = 0
    losses = 0
    for b, c, d in zip(baseline_values, candidate_values, diffs):
        tol = abs(float(b)) * (tie_tolerance_pct / 100.0)
        if d > tol:
            wins += 1
        elif d < -tol:
            losses += 1
        else:
            ties += 1

    significant = (ci_lo > 0.0) or (ci_hi < 0.0)
    if rel_diff_pct <= tie_tolerance_pct or (not significant and abs(mean_d) <= 1e-9):
        verdict = "tie"
    elif mean_d > 0.0:
        verdict = "better" if (significant or wins > losses) else "tie"
    else:
        verdict = "worse" if (significant or losses > wins) else "tie"

    return {
        "n_pairs": n,
        "mean_diff": round(mean_d, 6),
        "std_diff": round(sd_d, 6),
        "ci95_low": round(ci_lo, 6),
        "ci95_high": round(ci_hi, 6),
        "t_stat": (round(t_stat, 4) if math.isfinite(t_stat) else None),
        "significant_95": bool(significant),
        "wins": wins,
        "ties": ties,
        "losses": losses,
        "verdict": verdict,
    }


def _aggregate_route_bytes(runs: list[SimRunResult]) -> dict[str, float]:
    keys: set[str] = set()
    for r in runs:
        keys.update(r.per_route_bytes.keys())
    return {
        k: round(statistics.mean([float(r.per_route_bytes.get(k, 0)) for r in runs]), 2)
        for k in sorted(keys)
    }


def run_ablation_benchmark(
    *,
    scenarios: tuple[str, ...] = SCENARIO_IDS,
    policies: tuple[str, ...] = ABLATION_POLICIES,
    repetitions: int = 10,
    base_seed: int = 6400,
) -> dict[str, Any]:
    """Run paired ablation comparison across all requested scenarios and policies."""
    if repetitions < 1:
        raise ValueError("repetitions must be >= 1.")

    raw_runs: list[dict[str, Any]] = []
    summary_rows: list[dict[str, Any]] = []
    negative_or_tie: list[dict[str, Any]] = []

    for s_idx, sid in enumerate(scenarios):
        spec = SCENARIOS[sid]
        by_policy: dict[str, list[SimRunResult]] = {p: [] for p in policies}

        for rep in range(1, repetitions + 1):
            seed = base_seed + s_idx * 100 + rep
            for pol in policies:
                res = run_simulated_transfer(spec, pol, repetition=rep, seed=seed)
                by_policy[pol].append(res)
                d = res.to_dict()
                d.pop("timeline_samples", None)
                raw_runs.append(d)

        rr_times = [r.completion_time_s for r in by_policy.get("rr", [])]
        rr_gputs = [r.goodput_mbps for r in by_policy.get("rr", [])]
        orig_times = [r.completion_time_s for r in by_policy.get("tams_original", [])]

        for pol in policies:
            sub = by_policy[pol]
            times = [r.completion_time_s for r in sub]
            gputs = [r.goodput_mbps for r in sub]
            t_stats = summarize_sample(times)
            g_stats = summarize_sample(gputs)

            g_t = (
                compute_time_improvement_pct(statistics.mean(rr_times), statistics.mean(times))
                if rr_times
                else None
            )
            g_b = (
                compute_goodput_improvement_pct(statistics.mean(rr_gputs), statistics.mean(gputs))
                if rr_gputs
                else None
            )
            vs_rr = paired_comparison(rr_times, times, lower_is_better=True) if rr_times else None
            vs_orig = (
                paired_comparison(orig_times, times, lower_is_better=True)
                if orig_times
                else None
            )

            entry = {
                "mode": "simulated",
                "scenario_id": sid,
                "scenario_title": spec.title,
                "policy": pol,
                "n": len(sub),
                "total_bytes": spec.total_bytes,
                "completion_time_s": t_stats,
                "goodput_mbps": g_stats,
                "retries": summarize_sample([float(r.retry_count) for r in sub]),
                "rate_limits": summarize_sample([float(r.rate_limited_attempts) for r in sub]),
                "failed_requests": summarize_sample([float(r.failed_requests) for r in sub]),
                "recovery_time_s": summarize_sample([r.recovery_time_seconds for r in sub]),
                "route_changes_mean": round(statistics.mean([r.route_changes for r in sub]), 3),
                "wait_time_s_mean": round(statistics.mean([r.wait_time_seconds for r in sub]), 4),
                "scheduling_overhead_s_mean": round(
                    statistics.mean([r.scheduling_overhead_seconds for r in sub]), 6
                ),
                "per_route_bytes_mean": _aggregate_route_bytes(sub),
                "integrity_verified_rate": round(
                    sum(1 for r in sub if r.integrity_verified) / len(sub), 4
                ),
                "g_t_pct_vs_rr": round(g_t, 2) if g_t is not None else None,
                "g_b_pct_vs_rr": round(g_b, 2) if g_b is not None else None,
                "paired_vs_rr": vs_rr,
                "paired_vs_orig": vs_orig,
            }
            summary_rows.append(entry)

            if pol == "tams_adaptive":
                rr_v = vs_rr["verdict"] if vs_rr else None
                orig_v = vs_orig["verdict"] if vs_orig else None
                if rr_v in ("tie", "worse") or orig_v in ("tie", "worse"):
                    negative_or_tie.append(
                        {
                            "scenario_id": sid,
                            "vs_rr_verdict": rr_v,
                            "g_t_pct_vs_rr": entry["g_t_pct_vs_rr"],
                            "vs_orig_verdict": orig_v,
                            "tams_adaptive_mean_s": t_stats["mean"],
                            "tams_original_mean_s": summarize_sample(orig_times)["mean"] if orig_times else None,
                            "rr_mean_s": summarize_sample(rr_times)["mean"] if rr_times else None,
                        }
                    )

    return {
        "mode": "simulated",
        "repetitions": repetitions,
        "base_seed": base_seed,
        "policies": list(policies),
        "scenarios": list(scenarios),
        "raw_runs": raw_runs,
        "summary": summary_rows,
        "negative_or_tie_cases": negative_or_tie,
    }


def _make_cfg(
    *,
    ema_alpha: float = 0.25,
    reliability_lambda: float = 1.5,
    exploration_prob: float = 0.05,
    default_retry_delay: float = 0.25,
    seed: int = 64900,
) -> CompletionTimeConfig:
    return CompletionTimeConfig(
        default_retry_delay=default_retry_delay,
        use_ema=True,
        ema_alpha=ema_alpha,
        use_reliability=True,
        reliability_lambda=reliability_lambda,
        exploration_prob=exploration_prob,
        exploration_seed=seed,
    )


def _with_chunk_size(spec: ScenarioSpec, chunk_size_bytes: int) -> ScenarioSpec:
    total = spec.total_bytes
    n_chunks = max(1, math.ceil(total / chunk_size_bytes))
    chunks: list[int] = []
    rem = total
    for _ in range(n_chunks):
        sz = min(chunk_size_bytes, rem)
        chunks.append(sz)
        rem -= sz
    return ScenarioSpec(
        scenario_id=spec.scenario_id,
        title=spec.title,
        description=spec.description,
        routes=spec.routes,
        file_chunk_sizes=(tuple(chunks),),
        num_workers=spec.num_workers,
        default_retry_delay=spec.default_retry_delay,
        max_attempts_per_chunk=max(spec.max_attempts_per_chunk, n_chunks * 3),
    )


def _with_workers(spec: ScenarioSpec, num_workers: int) -> ScenarioSpec:
    return ScenarioSpec(
        scenario_id=spec.scenario_id,
        title=spec.title,
        description=spec.description,
        routes=spec.routes,
        file_chunk_sizes=spec.file_chunk_sizes,
        num_workers=num_workers,
        default_retry_delay=spec.default_retry_delay,
        max_attempts_per_chunk=spec.max_attempts_per_chunk,
    )


def run_sensitivity_sweeps(
    *,
    repetitions: int = 10,
    base_seed: int = 64900,
) -> dict[str, Any]:
    """Sweep key parameters on disjoint ``TUNING_SCENARIOS`` (separate from eval set)."""
    sweeps_def: list[tuple[str, str, list[Any]]] = [
        ("ema_alpha", "tune_dynamic_shift", [0.10, 0.25, 0.50, 0.75]),
        ("reliability_lambda", "tune_flaky_limits", [0.0, 0.5, 1.5, 3.0]),
        ("exploration_prob", "tune_dynamic_shift", [0.0, 0.02, 0.05, 0.15]),
        ("chunk_size_bytes", "tune_dynamic_shift", [128 * _KIB, 512 * _KIB, 2 * _MIB]),
        ("num_workers", "tune_flaky_limits", [2, 4, 8]),
    ]

    raw_rows: list[dict[str, Any]] = []
    summary_rows: list[dict[str, Any]] = []

    for p_idx, (param_name, tune_sid, values) in enumerate(sweeps_def):
        base_spec = TUNING_SCENARIOS[tune_sid]
        for v_idx, val in enumerate(values):
            spec = base_spec
            if param_name == "chunk_size_bytes":
                spec = _with_chunk_size(base_spec, int(val))
            elif param_name == "num_workers":
                spec = _with_workers(base_spec, int(val))

            ad_runs: list[SimRunResult] = []
            rr_runs: list[SimRunResult] = []
            for rep in range(1, repetitions + 1):
                seed = base_seed + p_idx * 1000 + v_idx * 100 + rep
                cfg = _make_cfg(
                    ema_alpha=float(val) if param_name == "ema_alpha" else 0.25,
                    reliability_lambda=float(val) if param_name == "reliability_lambda" else 1.5,
                    exploration_prob=float(val) if param_name == "exploration_prob" else 0.05,
                    default_retry_delay=spec.default_retry_delay,
                    seed=seed,
                )
                r_rr = run_simulated_transfer(spec, "rr", repetition=rep, seed=seed)
                r_ad = run_simulated_transfer(
                    spec, "tams_adaptive", repetition=rep, seed=seed, config_override=cfg
                )
                rr_runs.append(r_rr)
                ad_runs.append(r_ad)
                raw_rows.append(
                    {
                        "mode": "simulated",
                        "dataset": "tuning_only",
                        "parameter": param_name,
                        "value": val,
                        "scenario_id": tune_sid,
                        "repetition": rep,
                        "seed": seed,
                        "policy": "tams_adaptive",
                        "completion_time_s": r_ad.completion_time_s,
                        "rr_completion_time_s": r_rr.completion_time_s,
                        "goodput_mbps": r_ad.goodput_mbps,
                        "retry_count": r_ad.retry_count,
                        "integrity_verified": r_ad.integrity_verified,
                    }
                )

            t_ad = [r.completion_time_s for r in ad_runs]
            t_rr = [r.completion_time_s for r in rr_runs]
            b_ad = [r.goodput_mbps for r in ad_runs]
            b_rr = [r.goodput_mbps for r in rr_runs]
            g_t = compute_time_improvement_pct(statistics.mean(t_rr), statistics.mean(t_ad))
            g_b = compute_goodput_improvement_pct(statistics.mean(b_rr), statistics.mean(b_ad))
            summary_rows.append(
                {
                    "mode": "simulated",
                    "dataset": "tuning_only",
                    "parameter": param_name,
                    "value": val,
                    "scenario_id": tune_sid,
                    "n": len(ad_runs),
                    "completion_time_s": summarize_sample(t_ad),
                    "rr_mean_time_s": round(statistics.mean(t_rr), 6),
                    "goodput_mbps": summarize_sample(b_ad),
                    "retries_mean": round(statistics.mean([r.retry_count for r in ad_runs]), 3),
                    "g_t_pct_vs_rr": round(g_t, 2) if g_t is not None else None,
                    "g_b_pct_vs_rr": round(g_b, 2) if g_b is not None else None,
                    "all_verified": all(r.integrity_verified for r in ad_runs),
                }
            )

    return {
        "mode": "simulated",
        "dataset": "tuning_only_disjoint_from_eval",
        "tuning_scenarios": list(TUNING_SCENARIOS.keys()),
        "repetitions": repetitions,
        "base_seed": base_seed,
        "raw_runs": raw_rows,
        "summary": summary_rows,
    }


def capture_recovery_timelines(*, seed: int = 6401) -> dict[str, Any]:
    """Record virtual-time goodput timelines for slowdown/outage/recovery scenarios."""
    target_scenarios = ("sudden_slowdown", "temporary_outage", "route_recovery")
    policies = ("rr", "tams_original", "tams_adaptive")
    out: dict[str, dict[str, list[dict[str, float]]]] = {}
    for sid in target_scenarios:
        spec = SCENARIOS[sid]
        out[sid] = {}
        for pol in policies:
            res = run_simulated_transfer(spec, pol, repetition=1, seed=seed, record_timeline=True)
            out[sid][pol] = res.timeline_samples
    return {
        "mode": "simulated",
        "seed": seed,
        "scenarios": list(target_scenarios),
        "policies": list(policies),
        "timelines": out,
    }
