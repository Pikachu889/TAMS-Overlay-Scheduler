"""Generate reproducible Phase 65 datasets and all 8 publication PNG charts.

Reads verified Phase 64 outputs (``phase64-output/``), copies the reproducible
CSV/JSON artifacts into ``phase65-output/data/`` alongside a SHA-256 manifest
(``phase65_chart_manifest.json``), and renders 8 headless PNG charts into
``phase65-output/charts/`` using matplotlib's ``Agg`` backend.

Zero network calls, zero credentials, zero raw file contents. All exported
series and chart titles are strictly labeled ``Mode: Simulated``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np

REQUIRED_INPUT_FILES: tuple[str, ...] = (
    "ablation_summary.json",
    "ablation_runs.csv",
    "sensitivity_summary.json",
    "sensitivity_runs.csv",
    "recovery_timelines.json",
)

CHART_FILENAMES: tuple[str, ...] = (
    "01_completion_time_by_scenario.png",
    "02_goodput_by_scenario.png",
    "03_route_workload_distribution.png",
    "04_recovery_after_slowdown.png",
    "05_retry_counts.png",
    "06_improvement_percentages.png",
    "07_ablation_results.png",
    "08_parameter_sensitivity.png",
)

POLICY_LABELS: dict[str, str] = {
    "rr": "RR",
    "tams_original": "TAMS Original",
    "tams_completion": "Completion (E)",
    "tams_ema": "E + EMA",
    "tams_reliability": "EMA + Reliability",
    "tams_adaptive": "TAMS Adaptive",
}

POLICY_COLORS: dict[str, str] = {
    "rr": "#64748b",
    "tams_original": "#d97706",
    "tams_completion": "#0284c7",
    "tams_ema": "#6366f1",
    "tams_reliability": "#7c3aed",
    "tams_adaptive": "#0f766e",
}

ROUTE_COLORS: tuple[str, ...] = (
    "#0f766e",
    "#0284c7",
    "#d97706",
    "#6366f1",
    "#dc2626",
    "#64748b",
)

SCENARIO_SHORT_LABELS: dict[str, str] = {
    "equal_speeds": "Equal\nSpeeds",
    "one_fast_two_slow": "1 Fast\n2 Slow",
    "sudden_slowdown": "Sudden\nSlowdown",
    "variable_latency": "Variable\nLatency",
    "temporary_outage": "Temporary\nOutage",
    "rate_limit_responses": "Rate-Limit\n429s",
    "route_recovery": "Route\nRecovery",
    "different_chunk_sizes": "Mixed\nChunks",
    "multiple_concurrent_files": "Concurrent\nFiles",
    "large_transfers": "Large\n128 MiB",
}

SCENARIO_AXIS_LABELS: dict[str, str] = {
    "equal_speeds": "Equal speeds",
    "one_fast_two_slow": "1 fast, 2 slow",
    "sudden_slowdown": "Sudden slowdown",
    "variable_latency": "Variable latency",
    "temporary_outage": "Temporary outage",
    "rate_limit_responses": "Rate-limit 429s",
    "route_recovery": "Route recovery",
    "different_chunk_sizes": "Mixed chunk sizes",
    "multiple_concurrent_files": "Multiple concurrent files",
    "large_transfers": "Large transfers (128 MiB)",
}

PARAM_TITLES: dict[str, str] = {
    "ema_alpha": "EMA smoothing factor (alpha)\n[tune_dynamic_shift]",
    "reliability_lambda": "Reliability penalty (lambda)\n[tune_flaky_limits]",
    "exploration_prob": "Exploration probability (p)\n[tune_dynamic_shift]",
    "chunk_size_bytes": "Chunk size\n[tune_dynamic_shift]",
    "num_workers": "Concurrent workers\n[tune_flaky_limits]",
}

_MIB = 1024 * 1024


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def _configure_style() -> None:
    plt.rcParams.update(
        {
            "figure.facecolor": "#fafaf9",
            "axes.facecolor": "#ffffff",
            "axes.edgecolor": "#cbd5e1",
            "axes.linewidth": 0.9,
            "axes.grid": True,
            "grid.color": "#e2e8f0",
            "grid.linewidth": 0.7,
            "grid.alpha": 0.9,
            "axes.axisbelow": True,
            "font.family": "DejaVu Sans",
            "font.size": 9.5,
            "axes.titlesize": 11,
            "axes.titleweight": "bold",
            "axes.labelsize": 9.5,
            "xtick.labelsize": 8.5,
            "ytick.labelsize": 8.5,
            "legend.frameon": True,
            "legend.facecolor": "#ffffff",
            "legend.edgecolor": "#cbd5e1",
            "legend.fontsize": 8.5,
            "savefig.dpi": 150,
            "savefig.facecolor": "#fafaf9",
        }
    )


def _index_ablation(ablation_data: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (row["scenario_id"], row["policy"]): row
        for row in ablation_data["summary"]
    }


def _short_route_name(route_key: str) -> str:
    return route_key.replace("tams-", "").replace("discord:", "Discord:").replace("r2:", "R2:").replace("telegram:", "TG:").replace("seaweedfs:", "SW:")


def _plot_01_completion_time(ablation: dict[str, Any], out_path: Path) -> None:
    scenarios = list(ablation["scenarios"])
    standard = [s for s in scenarios if s != "large_transfers"]
    has_large = "large_transfers" in scenarios
    policies = ("rr", "tams_original", "tams_adaptive")
    idx = _index_ablation(ablation)
    n_rep = ablation["repetitions"]

    if has_large:
        fig, (ax1, ax2) = plt.subplots(
            1, 2, figsize=(13.2, 5.4), gridspec_kw={"width_ratios": [4.3, 1.0]}
        )
    else:
        fig, ax1 = plt.subplots(1, 1, figsize=(11.5, 5.4))
        ax2 = None

    x = np.arange(len(standard))
    width = 0.25
    for i, pol in enumerate(policies):
        means = [idx[(s, pol)]["completion_time_s"]["mean"] for s in standard]
        errs = [idx[(s, pol)]["completion_time_s"]["ci95_half"] for s in standard]
        bars = ax1.bar(
            x + (i - 1) * width,
            means,
            width=width,
            color=POLICY_COLORS[pol],
            label=POLICY_LABELS[pol],
            yerr=errs,
            capsize=2.5,
            error_kw={"elinewidth": 1.0, "ecolor": "#334155"},
            edgecolor="#ffffff",
            linewidth=0.5,
        )
        for bar, val in zip(bars, means):
            ax1.text(
                bar.get_x() + bar.get_width() / 2.0,
                bar.get_height() + 0.12,
                f"{val:.1f}",
                ha="center",
                va="bottom",
                fontsize=6.4,
                color="#334155",
                rotation=90,
            )

    ax1.set_xticks(x)
    ax1.set_xticklabels([SCENARIO_SHORT_LABELS.get(s, s) for s in standard])
    ax1.set_ylabel("Mean Completion Time (seconds, lower is better)")
    ax1.set_title("9 Standard Scenarios (12–20 MiB)")
    ax1.set_ylim(0, max(idx[(s, p)]["completion_time_s"]["mean"] + idx[(s, p)]["completion_time_s"]["ci95_half"] for s in standard for p in policies) * 1.24)
    ax1.legend(loc="upper left", ncol=3)

    if ax2 is not None:
        lx = np.arange(1)
        for i, pol in enumerate(policies):
            val = idx[("large_transfers", pol)]["completion_time_s"]["mean"]
            err = idx[("large_transfers", pol)]["completion_time_s"]["ci95_half"]
            bar = ax2.bar(
                lx + (i - 1) * width,
                [val],
                width=width,
                color=POLICY_COLORS[pol],
                yerr=[err],
                capsize=2.5,
                error_kw={"elinewidth": 1.0, "ecolor": "#334155"},
                edgecolor="#ffffff",
                linewidth=0.5,
            )
            ax2.text(
                bar[0].get_x() + bar[0].get_width() / 2.0,
                val + err + 1.0,
                f"{val:.1f}s",
                ha="center",
                va="bottom",
                fontsize=7.2,
                color="#334155",
                fontweight="bold",
            )
        ax2.set_xticks([0])
        ax2.set_xticklabels(["Large\n128 MiB"])
        ax2.set_title("Scale-Out")
        ax2.set_ylabel("Seconds")
        ax2.set_ylim(0, max(idx[("large_transfers", p)]["completion_time_s"]["mean"] for p in policies) * 1.18)

    fig.suptitle(
        f"Completion Time by Scenario — Mode: Simulated (n={n_rep} repeats, 95% Student-t CI)",
        fontsize=12.5,
        fontweight="bold",
        color="#0f172a",
        y=0.98,
    )
    fig.tight_layout(rect=[0, 0.02, 1, 0.93])
    fig.text(
        0.5,
        0.008,
        "Lower is better. All runs SHA-256 verified. Separate scale panel avoids compressing 1.5–8.4 s scenarios under 57.8 s headerless starvation.",
        ha="center",
        fontsize=7.8,
        color="#475569",
    )
    fig.savefig(out_path)
    plt.close(fig)


def _plot_02_goodput(ablation: dict[str, Any], out_path: Path) -> None:
    scenarios = list(ablation["scenarios"])
    policies = ("rr", "tams_original", "tams_adaptive")
    idx = _index_ablation(ablation)
    n_rep = ablation["repetitions"]

    fig, ax = plt.subplots(figsize=(13.0, 5.5))
    x = np.arange(len(scenarios))
    width = 0.26

    for i, pol in enumerate(policies):
        means = [idx[(s, pol)]["goodput_mbps"]["mean"] for s in scenarios]
        errs = [idx[(s, pol)]["goodput_mbps"]["ci95_half"] for s in scenarios]
        bars = ax.bar(
            x + (i - 1) * width,
            means,
            width=width,
            color=POLICY_COLORS[pol],
            label=POLICY_LABELS[pol],
            yerr=errs,
            capsize=2.5,
            error_kw={"elinewidth": 1.0, "ecolor": "#334155"},
            edgecolor="#ffffff",
            linewidth=0.5,
        )
        for bar, val in zip(bars, means):
            ax.text(
                bar.get_x() + bar.get_width() / 2.0,
                bar.get_height() + 1.5,
                f"{val:.0f}",
                ha="center",
                va="bottom",
                fontsize=6.5,
                color="#334155",
                rotation=90,
            )

    ax.set_xticks(x)
    ax.set_xticklabels([SCENARIO_SHORT_LABELS.get(s, s) for s in scenarios])
    ax.set_ylabel("Useful Verified Goodput (Mbps, higher is better)")
    ax.set_ylim(0, max(idx[(s, p)]["goodput_mbps"]["mean"] + idx[(s, p)]["goodput_mbps"]["ci95_half"] for s in scenarios for p in policies) * 1.18)
    ax.legend(loc="upper right", ncol=3)
    ax.set_title(
        f"Useful Goodput by Scenario — Mode: Simulated (n={n_rep} repeats, 95% Student-t CI)",
        fontsize=12.5,
        fontweight="bold",
        color="#0f172a",
        pad=14,
    )
    fig.tight_layout(rect=[0, 0.025, 1, 0.98])
    fig.text(
        0.5,
        0.008,
        "Higher is better. Goodput measures whole-file SHA-256 verified payload bits divided by total virtual completion time.",
        ha="center",
        fontsize=7.8,
        color="#475569",
    )
    fig.savefig(out_path)
    plt.close(fig)


def _plot_03_route_distribution(ablation: dict[str, Any], out_path: Path) -> None:
    target_scenarios = [
        s for s in ("one_fast_two_slow", "different_chunk_sizes", "large_transfers")
        if s in ablation["scenarios"]
    ]
    policies = ("rr", "tams_original", "tams_adaptive")
    idx = _index_ablation(ablation)
    n_rep = ablation["repetitions"]

    fig, axes = plt.subplots(1, len(target_scenarios), figsize=(13.5, 4.9))
    if len(target_scenarios) == 1:
        axes = [axes]

    for ax, scen in zip(axes, target_scenarios):
        all_routes = sorted(
            {
                rk
                for pol in policies
                for rk in idx[(scen, pol)]["per_route_bytes_mean"].keys()
            }
        )
        y = np.arange(len(policies))
        left = np.zeros(len(policies))
        for r_idx, rk in enumerate(all_routes):
            vals = np.array(
                [idx[(scen, pol)]["per_route_bytes_mean"].get(rk, 0.0) / _MIB for pol in policies]
            )
            ax.barh(
                y,
                vals,
                left=left,
                height=0.58,
                color=ROUTE_COLORS[r_idx % len(ROUTE_COLORS)],
                label=_short_route_name(rk),
                edgecolor="#ffffff",
                linewidth=0.6,
            )
            for j, v in enumerate(vals):
                bar_total = max(sum(idx[(scen, policies[j])]["per_route_bytes_mean"].values()) / _MIB, 1e-6)
                if v / bar_total >= 0.11:
                    ax.text(
                        left[j] + v / 2.0,
                        y[j],
                        f"{v:.1f}",
                        ha="center",
                        va="center",
                        fontsize=7.3,
                        color="#ffffff",
                        fontweight="bold",
                    )
            left += vals
        ax.set_yticks(y)
        ax.set_yticklabels([POLICY_LABELS[p] for p in policies])
        ax.invert_yaxis()
        ax.set_xlabel("Mean Data Sent (MiB)")
        ax.set_title(SCENARIO_AXIS_LABELS.get(scen, scen))
        ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.26), ncol=2, fontsize=7.6)

    fig.suptitle(
        f"Route Workload Distribution (Asymmetric Scenarios) — Mode: Simulated (n={n_rep} repeats)",
        fontsize=12.5,
        fontweight="bold",
        color="#0f172a",
        y=0.98,
    )
    fig.tight_layout(rect=[0, 0.12, 1, 0.93])
    fig.text(
        0.5,
        0.015,
        "Demonstrates headerless-R2 starvation in TAMS Original vs. capacity-proportional placement in TAMS Adaptive.",
        ha="center",
        fontsize=7.8,
        color="#475569",
    )
    fig.savefig(out_path)
    plt.close(fig)


def _plot_04_recovery_timelines(timelines_data: dict[str, Any], out_path: Path) -> None:
    scenarios = ("sudden_slowdown", "temporary_outage", "route_recovery")
    policies = ("rr", "tams_original", "tams_adaptive")
    seed = timelines_data.get("seed", "?")

    fig, axes = plt.subplots(1, 3, figsize=(13.8, 4.6), sharey=False)
    event_annotations: dict[str, list[tuple[str, float, float | None]]] = {
        "sudden_slowdown": [("line", 0.8, None)],
        "temporary_outage": [("band", 0.6, 2.0)],
        "route_recovery": [("line", 0.5, None), ("line", 2.0, None)],
    }
    panel_notes: dict[str, str] = {
        "sudden_slowdown": "R2 drops 6 -> 0.4 MB/s at t=0.8s",
        "temporary_outage": "Discord-1 outage: t=0.6–2.0s",
        "route_recovery": "R2 degrades t=0.5s; recovers t=2.0s",
    }

    for ax, scen in zip(axes, scenarios):
        scen_map = timelines_data["timelines"].get(scen, {})
        for kind, t0, t1 in event_annotations[scen]:
            if kind == "line":
                ax.axvline(t0, color="#dc2626", linestyle="--", linewidth=1.1, alpha=0.8)
            else:
                ax.axvspan(t0, t1, color="#fecaca", alpha=0.45, label="Outage window")
        for pol in policies:
            pts = scen_map.get(pol, [])
            if not pts:
                continue
            ts = [p["t"] for p in pts]
            gps = [p["goodput_mbps"] for p in pts]
            ax.plot(
                ts,
                gps,
                label=POLICY_LABELS[pol],
                color=POLICY_COLORS[pol],
                linewidth=2.0,
                marker="o",
                markersize=2.8,
                alpha=0.92,
            )
        ax.set_title(f"{SCENARIO_AXIS_LABELS[scen]}\n({panel_notes[scen]})", fontsize=9.8)
        ax.set_xlabel("Virtual Time (s)")
        ax.set_ylabel("Cumulative Goodput (Mbps)")
        ax.set_ylim(bottom=0)
        ax.legend(loc="upper right", fontsize=7.6)

    fig.suptitle(
        f"Recovery After Slowdown, Outage & Route Restoration — Mode: Simulated (seed={seed})",
        fontsize=12.5,
        fontweight="bold",
        color="#0f172a",
        y=0.98,
    )
    fig.tight_layout(rect=[0, 0.03, 1, 0.92])
    fig.text(
        0.5,
        0.008,
        "Single representative seeded trace per scenario. Note: TAMS Original avoids headerless R2 early, accidentally reducing exposure when R2 degrades.",
        ha="center",
        fontsize=7.8,
        color="#475569",
    )
    fig.savefig(out_path)
    plt.close(fig)


def _plot_05_retry_counts(ablation: dict[str, Any], out_path: Path) -> None:
    policies = ("rr", "tams_original", "tams_adaptive")
    idx = _index_ablation(ablation)
    n_rep = ablation["repetitions"]

    active_scenarios = [
        s
        for s in ablation["scenarios"]
        if any(
            idx[(s, p)]["retries"]["mean"] > 0 or idx[(s, p)]["rate_limits"]["mean"] > 0
            for p in policies
        )
    ]
    if not active_scenarios:
        active_scenarios = list(ablation["scenarios"])

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(12.2, 4.8))
    x = np.arange(len(active_scenarios))
    width = 0.25

    for i, pol in enumerate(policies):
        retries = [idx[(s, pol)]["retries"]["mean"] for s in active_scenarios]
        rls = [idx[(s, pol)]["rate_limits"]["mean"] for s in active_scenarios]
        b1 = ax1.bar(
            x + (i - 1) * width, retries, width=width, color=POLICY_COLORS[pol],
            label=POLICY_LABELS[pol], edgecolor="#ffffff", linewidth=0.5,
        )
        b2 = ax2.bar(
            x + (i - 1) * width, rls, width=width, color=POLICY_COLORS[pol],
            label=POLICY_LABELS[pol], edgecolor="#ffffff", linewidth=0.5,
        )
        for bar, val in zip(b1, retries):
            ax1.text(bar.get_x() + bar.get_width() / 2.0, val + 0.15, f"{val:.1f}", ha="center", va="bottom", fontsize=7.5, color="#334155")
        for bar, val in zip(b2, rls):
            ax2.text(bar.get_x() + bar.get_width() / 2.0, val + 0.15, f"{val:.1f}", ha="center", va="bottom", fontsize=7.5, color="#334155")

    for ax, title, ylabel in (
        (ax1, "Total Chunk Retries (Outages + 429s)", "Mean Retries per Transfer"),
        (ax2, "HTTP 429 Rate-Limit Responses", "Mean 429 Responses per Transfer"),
    ):
        ax.set_xticks(x)
        ax.set_xticklabels([SCENARIO_SHORT_LABELS.get(s, s) for s in active_scenarios])
        ax.set_title(title)
        ax.set_ylabel(ylabel)
        ax.legend(loc="upper left", fontsize=8)
        top = ax.get_ylim()[1]
        ax.set_ylim(0, max(top * 1.18, 1.0))

    fig.suptitle(
        f"Retry & HTTP 429 Counts (Non-Zero Scenarios) — Mode: Simulated (n={n_rep} repeats)",
        fontsize=12.5,
        fontweight="bold",
        color="#0f172a",
        y=0.98,
    )
    fig.tight_layout(rect=[0, 0.03, 1, 0.92])
    fig.text(
        0.5,
        0.008,
        "Zero-retry scenarios omitted for readability. All remaining 6 scenarios recorded 0.0 mean retries and 0.0 mean 429s across all policies.",
        ha="center",
        fontsize=7.8,
        color="#475569",
    )
    fig.savefig(out_path)
    plt.close(fig)


def _plot_06_improvement_pct(ablation: dict[str, Any], out_path: Path) -> None:
    scenarios = list(ablation["scenarios"])
    idx = _index_ablation(ablation)
    n_rep = ablation["repetitions"]

    gt_vals = [float(idx[(s, "tams_adaptive")]["g_t_pct_vs_rr"] or 0.0) for s in scenarios]
    gb_vals = [float(idx[(s, "tams_adaptive")]["g_b_pct_vs_rr"] or 0.0) for s in scenarios]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.2, 5.4), sharey=True)
    y = np.arange(len(scenarios))

    for ax, vals, title, color_pos, color_neg in (
        (ax1, gt_vals, "Completion Time Improvement G_T (%)", "#0f766e", "#dc2626"),
        (ax2, gb_vals, "Goodput Improvement G_B (%)", "#0284c7", "#dc2626"),
    ):
        colors = [color_neg if v < 0 else (color_pos if v > 0 else "#94a3b8") for v in vals]
        bars = ax.barh(y, vals, height=0.60, color=colors, edgecolor="#ffffff", linewidth=0.5)
        ax.axvline(0.0, color="#0f172a", linewidth=1.1)
        max_abs = max(max(abs(v) for v in vals), 10.0)
        lo = -max_abs * 0.16 if min(vals) >= -5 else min(vals) * 1.25
        hi = max_abs * 1.22
        ax.set_xlim(lo, hi)
        for bar, v in zip(bars, vals):
            offset = max_abs * 0.02
            if v >= 0:
                ax.text(v + offset, bar.get_y() + bar.get_height() / 2.0, f"{v:+.2f}%", va="center", ha="left", fontsize=8.0, color="#0f172a")
            else:
                ax.text(v - offset, bar.get_y() + bar.get_height() / 2.0, f"{v:+.2f}%", va="center", ha="right", fontsize=8.0, color="#991b1b", fontweight="bold")
        ax.set_title(title)
        ax.set_xlabel("Percentage vs. RR (positive = TAMS Adaptive better)")

    ax1.set_yticks(y)
    ax1.set_yticklabels([SCENARIO_AXIS_LABELS.get(s, s) for s in scenarios])
    ax1.invert_yaxis()

    fig.suptitle(
        f"TAMS Adaptive Relative Improvement vs. Round-Robin — Mode: Simulated (n={n_rep} repeats)",
        fontsize=12.5,
        fontweight="bold",
        color="#0f172a",
        y=0.98,
    )
    fig.tight_layout(rect=[0, 0.03, 1, 0.92])
    fig.text(
        0.5,
        0.008,
        "G_T = (T_RR - T_TAMS) / T_RR x 100%; G_B = (B_TAMS - B_RR) / B_RR x 100%. 8 wins, 2 ties (equal_speeds 0.00%, variable_latency -0.20% / -0.24%), 0 losses vs. RR.",
        ha="center",
        fontsize=7.8,
        color="#475569",
    )
    fig.savefig(out_path)
    plt.close(fig)


def _plot_07_ablation(ablation: dict[str, Any], out_path: Path) -> None:
    policies = tuple(ablation["policies"])
    rep_scenarios = [
        s
        for s in (
            "one_fast_two_slow",
            "sudden_slowdown",
            "temporary_outage",
            "rate_limit_responses",
            "route_recovery",
            "different_chunk_sizes",
            "large_transfers",
        )
        if s in ablation["scenarios"]
    ]
    idx = _index_ablation(ablation)
    n_rep = ablation["repetitions"]

    fig, ax = plt.subplots(figsize=(13.6, 5.6))
    x = np.arange(len(rep_scenarios))
    width = 0.13

    for i, pol in enumerate(policies):
        # Normalized speedup ratio: RR mean time / policy mean time (>1.0 = faster than RR)
        ratios = [
            idx[(s, "rr")]["completion_time_s"]["mean"]
            / max(idx[(s, pol)]["completion_time_s"]["mean"], 1e-9)
            for s in rep_scenarios
        ]
        offset = (i - (len(policies) - 1) / 2.0) * width
        bars = ax.bar(
            x + offset,
            ratios,
            width=width,
            color=POLICY_COLORS[pol],
            label=POLICY_LABELS[pol],
            edgecolor="#ffffff",
            linewidth=0.45,
        )
        for bar, val in zip(bars, ratios):
            if val >= 2.2 or pol in ("tams_original", "tams_adaptive"):
                ax.text(
                    bar.get_x() + bar.get_width() / 2.0,
                    val + 0.05,
                    f"{val:.2f}x",
                    ha="center",
                    va="bottom",
                    fontsize=6.2,
                    color="#334155",
                    rotation=90,
                )

    ax.axhline(1.0, color="#0f172a", linestyle="--", linewidth=1.1, label="RR baseline (1.0x)")
    ax.set_xticks(x)
    ax.set_xticklabels([SCENARIO_SHORT_LABELS.get(s, s) for s in rep_scenarios])
    ax.set_ylabel("Speedup Ratio vs. RR (T_RR / T_policy, higher is better)")
    ax.set_ylim(0, max(
        idx[(s, "rr")]["completion_time_s"]["mean"] / max(idx[(s, p)]["completion_time_s"]["mean"], 1e-9)
        for s in rep_scenarios for p in policies
    ) * 1.20)
    ax.legend(loc="upper left", ncol=4, fontsize=8.0)
    ax.set_title(
        f"6-Policy Ablation Speedup vs. Round-Robin — Mode: Simulated (n={n_rep} repeats)",
        fontsize=12.5,
        fontweight="bold",
        color="#0f172a",
        pad=14,
    )
    fig.tight_layout(rect=[0, 0.03, 1, 0.98])
    fig.text(
        0.5,
        0.008,
        "Normalized to RR=1.0x so 128 MiB large_transfers sits cleanly beside 12–20 MiB scenarios. Values < 1.0x indicate slower than RR (e.g., TAMS Original on large_transfers: 0.39x).",
        ha="center",
        fontsize=7.8,
        color="#475569",
    )
    fig.savefig(out_path)
    plt.close(fig)


def _plot_08_sensitivity(sensitivity: dict[str, Any], out_path: Path) -> None:
    params = (
        "ema_alpha",
        "reliability_lambda",
        "exploration_prob",
        "chunk_size_bytes",
        "num_workers",
    )
    n_rep = sensitivity["repetitions"]
    by_param: dict[str, list[dict[str, Any]]] = {p: [] for p in params}
    for row in sensitivity["summary"]:
        p = row["parameter"]
        if p in by_param:
            by_param[p].append(row)

    fig, axes = plt.subplots(2, 3, figsize=(13.6, 8.2))
    flat = axes.ravel()

    for ax, param in zip(flat[:5], params):
        rows = sorted(by_param[param], key=lambda r: r["value"])
        if param == "chunk_size_bytes":
            labels = [f"{int(r['value']) // 1024} KiB" if int(r["value"]) < _MIB else f"{int(r['value']) // _MIB} MiB" for r in rows]
        else:
            labels = [str(r["value"]) for r in rows]
        x = np.arange(len(rows))
        t_means = [r["completion_time_s"]["mean"] for r in rows]
        t_errs = [r["completion_time_s"]["ci95_half"] for r in rows]
        rr_means = [r["rr_mean_time_s"] for r in rows]

        ax.errorbar(
            x, t_means, yerr=t_errs, marker="o", linewidth=2.0, capsize=3.5,
            color=POLICY_COLORS["tams_adaptive"], label="TAMS Adaptive (±95% CI)",
        )
        ax.plot(
            x, rr_means, marker="s", linestyle="--", linewidth=1.6,
            color=POLICY_COLORS["rr"], label="RR baseline",
        )
        ymin = min(min(t_means), min(rr_means))
        ymax = max(max(m + e for m, e in zip(t_means, t_errs)), max(rr_means))
        span = max(ymax - ymin, 0.4)
        for xi, ym, err_m, rr_m, r in zip(x, t_means, t_errs, rr_means, rows):
            gt = r["g_t_pct_vs_rr"]
            top_y = max(ym + err_m, rr_m) + span * 0.08
            ax.text(
                xi,
                top_y,
                f"{gt:+.1f}%",
                ha="center",
                va="bottom",
                fontsize=7.2,
                color="#0f766e" if gt >= 0 else "#991b1b",
                fontweight="bold",
            )
        ax.set_xticks(x)
        ax.set_xticklabels(labels)
        ax.set_title(PARAM_TITLES.get(param, param), fontsize=9.8)
        ax.set_ylabel("Mean Completion Time (s)")
        ax.set_ylim(max(0.0, ymin - span * 0.25), ymax + span * 0.46)
        ax.legend(loc="best", fontsize=7.6)

    # 6th panel: concise disjoint-dataset methodology & defaults card
    info_ax = flat[5]
    info_ax.axis("off")
    info_text = (
        "Disjoint Tuning Dataset\n"
        "-----------------------\n"
        f"Mode: Simulated (n={n_rep} repeats)\n"
        f"Base seed: {sensitivity['base_seed']}\n\n"
        "Tuning scenarios (never in eval):\n"
        "  • tune_dynamic_shift\n"
        "  • tune_flaky_limits\n\n"
        "Selected defaults:\n"
        "  • ema_alpha = 0.25\n"
        "  • reliability_lambda = 1.5\n"
        "  • exploration_prob = 0.05\n"
        "  • chunk_size = 512 KiB\n"
        "  • num_workers = 4\n\n"
        "Honest tradeoffs observed:\n"
        "  • alpha >= 0.5 over-reacts (-11.9%)\n"
        "  • 2 MiB chunks leave too few\n"
        "    probes to amortize (-5.6% vs RR)"
    )
    info_ax.text(
        0.05, 0.92, info_text,
        va="top", ha="left", fontsize=9.2, family="monospace",
        color="#0f172a",
        bbox={"boxstyle": "round,pad=0.6", "facecolor": "#ffffff", "edgecolor": "#cbd5e1", "linewidth": 1.0},
    )

    fig.suptitle(
        f"Parameter Sensitivity Sweeps (Disjoint Tuning Set) — Mode: Simulated (n={n_rep} repeats)",
        fontsize=12.8,
        fontweight="bold",
        color="#0f172a",
        y=0.98,
    )
    fig.tight_layout(rect=[0, 0.025, 1, 0.94])
    fig.text(
        0.5,
        0.008,
        "Labels show G_T (%) vs. RR at each swept parameter value. Tuning scenarios are strictly disjoint from the 10 evaluation scenarios.",
        ha="center",
        fontsize=7.8,
        color="#475569",
    )
    fig.savefig(out_path)
    plt.close(fig)


def generate_phase65_deliverables(
    input_dir: Path = Path("phase64-output"),
    output_dir: Path = Path("phase65-output"),
) -> dict[str, Any]:
    """Export reproducible datasets and render all 8 Phase 65 PNG charts."""
    missing = [name for name in REQUIRED_INPUT_FILES if not (input_dir / name).is_file()]
    if missing:
        raise FileNotFoundError(
            f"Missing Phase 64 input files in {input_dir}: {', '.join(missing)}. "
            "Run: .\\.venv\\Scripts\\python.exe spikes\\phase64_benchmark_ablation.py --repeats 10"
        )

    data_dir = output_dir / "data"
    charts_dir = output_dir / "charts"
    data_dir.mkdir(parents=True, exist_ok=True)
    charts_dir.mkdir(parents=True, exist_ok=True)

    exported_files: dict[str, dict[str, Any]] = {}
    for name in REQUIRED_INPUT_FILES:
        src = input_dir / name
        dst = data_dir / name
        shutil.copy2(src, dst)
        exported_files[name] = {
            "bytes": dst.stat().st_size,
            "sha256": _sha256_file(dst),
        }

    ablation = json.loads((data_dir / "ablation_summary.json").read_text(encoding="utf-8"))
    sensitivity = json.loads((data_dir / "sensitivity_summary.json").read_text(encoding="utf-8"))
    timelines = json.loads((data_dir / "recovery_timelines.json").read_text(encoding="utf-8"))

    _configure_style()
    _plot_01_completion_time(ablation, charts_dir / CHART_FILENAMES[0])
    _plot_02_goodput(ablation, charts_dir / CHART_FILENAMES[1])
    _plot_03_route_distribution(ablation, charts_dir / CHART_FILENAMES[2])
    _plot_04_recovery_timelines(timelines, charts_dir / CHART_FILENAMES[3])
    _plot_05_retry_counts(ablation, charts_dir / CHART_FILENAMES[4])
    _plot_06_improvement_pct(ablation, charts_dir / CHART_FILENAMES[5])
    _plot_07_ablation(ablation, charts_dir / CHART_FILENAMES[6])
    _plot_08_sensitivity(sensitivity, charts_dir / CHART_FILENAMES[7])

    chart_files: dict[str, dict[str, Any]] = {}
    for cname in CHART_FILENAMES:
        cpath = charts_dir / cname
        chart_files[cname] = {
            "bytes": cpath.stat().st_size,
            "sha256": _sha256_file(cpath),
        }

    # Build concise summary manifest strictly from verified Phase 64 data
    idx = _index_ablation(ablation)
    wins = ties = losses = 0
    scenario_outcomes: list[dict[str, Any]] = []
    for s in ablation["scenarios"]:
        ra = idx[(s, "tams_adaptive")]
        rr = idx[(s, "rr")]
        ro = idx[(s, "tams_original")]
        verdict = ra["paired_vs_rr"]["verdict"]
        if verdict == "better":
            wins += 1
        elif verdict == "tie":
            ties += 1
        else:
            losses += 1
        scenario_outcomes.append(
            {
                "scenario_id": s,
                "rr_mean_s": rr["completion_time_s"]["mean"],
                "orig_mean_s": ro["completion_time_s"]["mean"],
                "adaptive_mean_s": ra["completion_time_s"]["mean"],
                "g_t_pct_vs_rr": ra["g_t_pct_vs_rr"],
                "g_b_pct_vs_rr": ra["g_b_pct_vs_rr"],
                "verdict_vs_rr": verdict,
                "verdict_vs_orig": ra["paired_vs_orig"]["verdict"],
            }
        )

    manifest = {
        "schema_version": "1.0",
        "mode": "simulated",
        "repetitions": ablation["repetitions"],
        "ablation_base_seed": ablation["base_seed"],
        "sensitivity_base_seed": sensitivity["base_seed"],
        "tuning_scenarios": sensitivity["tuning_scenarios"],
        "eval_scenarios": ablation["scenarios"],
        "policies": ablation["policies"],
        "tams_adaptive_vs_rr": {"wins": wins, "ties": ties, "losses": losses},
        "scenario_outcomes": scenario_outcomes,
        "exported_data_files": exported_files,
        "generated_charts": chart_files,
    }
    manifest_path = data_dir / "phase65_chart_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate Phase 65 reproducible exports and 8 PNG charts.")
    parser.add_argument("--input-dir", type=Path, default=Path("phase64-output"))
    parser.add_argument("--output-dir", type=Path, default=Path("phase65-output"))
    args = parser.parse_args(argv)

    manifest = generate_phase65_deliverables(args.input_dir, args.output_dir)
    print(f"Phase 65 deliverables generated (mode={manifest['mode']}, n={manifest['repetitions']}):")
    for fname, meta in manifest["exported_data_files"].items():
        print(f"  data/{fname}: {meta['bytes']} bytes (sha256={meta['sha256'][:12]}...)")
    for cname, meta in manifest["generated_charts"].items():
        print(f"  charts/{cname}: {meta['bytes']} bytes (sha256={meta['sha256'][:12]}...)")
    print(f"  tams_adaptive vs rr: {manifest['tams_adaptive_vs_rr']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
