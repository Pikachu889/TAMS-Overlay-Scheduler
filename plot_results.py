"""Metrics computation and 300-DPI visualization entry point for Phase 4.

This script reads real experimental CSV logs exported by ``telemetry.py``
(``results_rr.csv`` and ``results_tams.csv``) and generates:
    1. ``cumulative_transfer.png`` — Staircase plot of Cumulative MB vs. Time (s)
    2. ``request_outcomes.png`` — Grouped bar chart of HTTP 2xx vs. HTTP 429
    3. ``summary_comparison.csv`` — Mean & Std table across runs

Input Validation:
    Refuses to draw misleading charts if either CSV is missing, empty, or lacks
    the required telemetry columns or valid transfer events.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

REQUIRED_COLUMNS: frozenset[str] = frozenset(
    {
        "run_id",
        "scheduler",
        "chunk_id",
        "endpoint_id",
        "status_code",
        "bytes_sent",
        "dispatch_time",
        "completion_time",
        "latency_ms",
        "retry_after",
    }
)


def load_and_validate_csv(path: Path, expected_scheduler: str) -> pd.DataFrame:
    """Load a telemetry CSV and validate its schema and contents."""
    if not path.is_file():
        raise FileNotFoundError(
            f"Missing input CSV '{path}'. Run Phase 3 experiments before plotting."
        )

    try:
        df = pd.read_csv(path)
    except pd.errors.EmptyDataError as exc:
        raise ValueError(f"Input CSV '{path}' is empty.") from exc

    if df.empty:
        raise ValueError(f"Input CSV '{path}' contains zero recorded events.")

    missing_cols = sorted(REQUIRED_COLUMNS - set(df.columns))
    if missing_cols:
        raise ValueError(
            f"Input CSV '{path}' is missing required column(s): {', '.join(missing_cols)}"
        )

    for col in ("status_code", "bytes_sent", "dispatch_time", "completion_time", "latency_ms"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
        if df[col].isna().any():
            raise ValueError(
                f"Input CSV '{path}' contains non-numeric or missing values in '{col}'."
            )

    if not (df["scheduler"] == expected_scheduler).all():
        raise ValueError(
            f"Input CSV '{path}' expected scheduler='{expected_scheduler}', "
            f"found {df['scheduler'].unique().tolist()}."
        )

    success_rows = df[(df["status_code"] >= 200) & (df["status_code"] < 300)]
    if success_rows.empty:
        raise ValueError(
            f"Input CSV '{path}' has no successful (HTTP 2xx) chunk transfers."
        )

    return df


def compute_run_metrics(df: pd.DataFrame) -> pd.DataFrame:
    """Compute per-run upload Goodput (Mbps), Penalty Rate (%), and Transfer Time (s).

    Note: Goodput is computed from HTTP 2xx-acknowledged payload bytes; it does
    not verify remote storage persistence or retrieval/reconstruction.
    """
    records: list[dict[str, float | str | int]] = []
    for run_id, group in df.groupby("run_id", sort=True):
        start_ts = float(group["dispatch_time"].min())
        end_ts = float(group["completion_time"].max())
        transfer_time_s = max(1e-9, end_ts - start_ts)

        success_mask = (group["status_code"] >= 200) & (group["status_code"] < 300)
        acked_bytes = int(group.loc[success_mask, "bytes_sent"].sum())
        total_attempts = int(len(group))
        penalty_count = int((group["status_code"] == 429).sum())

        goodput_mbps = (acked_bytes * 8.0) / (transfer_time_s * 1_000_000.0)
        penalty_rate_pct = (penalty_count / total_attempts) * 100.0 if total_attempts else 0.0

        avg_reroute_ms = float("nan")
        if "reroute_latency_ms" in group.columns:
            reroutes = pd.to_numeric(group["reroute_latency_ms"], errors="coerce").dropna()
            if not reroutes.empty:
                avg_reroute_ms = float(reroutes.mean())

        records.append(
            {
                "run_id": str(run_id),
                "scheduler": str(group["scheduler"].iloc[0]),
                "transfer_time_s": transfer_time_s,
                "goodput_mbps": goodput_mbps,
                "penalty_rate_pct": penalty_rate_pct,
                "success_count": int(success_mask.sum()),
                "penalty_count": penalty_count,
                "avg_reroute_latency_ms": avg_reroute_ms,
            }
        )
    return pd.DataFrame(records)


def plot_cumulative_transfer(
    rr_df: pd.DataFrame,
    tams_df: pd.DataFrame,
    output_path: Path,
    dpi: int,
) -> None:
    """Plot every run as a faint staircase and the across-run mean prominently."""
    fig, ax = plt.subplots(figsize=(8, 4.8))

    for label, df, color in (
        ("Baseline Round-Robin", rr_df, "#d62728"),
        ("TAMS (Token-Aware)", tams_df, "#1f77b4"),
    ):
        trajectories: list[tuple[np.ndarray, np.ndarray]] = []

        for _, run_df in df.groupby("run_id", sort=True):
            t0 = float(run_df["dispatch_time"].min())
            ok_df = run_df[
                (run_df["status_code"] >= 200) & (run_df["status_code"] < 300)
            ].sort_values("completion_time")

            elapsed_s = np.concatenate(
                ([0.0], (ok_df["completion_time"].to_numpy(dtype=float) - t0))
            )
            cumulative_mb = np.concatenate(
                (
                    [0.0],
                    ok_df["bytes_sent"].to_numpy(dtype=float).cumsum()
                    / (1024.0 * 1024.0),
                )
            )
            trajectories.append((elapsed_s, cumulative_mb))

            # Show run-to-run variation without allowing 20 lines to dominate.
            ax.step(
                elapsed_s,
                cumulative_mb,
                where="post",
                color=color,
                alpha=0.16,
                linewidth=0.8,
            )

        # Align each run at its first dispatch. At each observed completion time,
        # calculate the across-run mean and standard deviation of cumulative MB.
        time_grid = np.unique(np.concatenate([times for times, _ in trajectories]))
        run_values = []
        for times, values in trajectories:
            indices = np.maximum(0, np.searchsorted(times, time_grid, side="right") - 1)
            run_values.append(values[indices])
        cumulative_matrix = np.vstack(run_values)
        mean_mb = cumulative_matrix.mean(axis=0)
        std_mb = (
            cumulative_matrix.std(axis=0, ddof=1)
            if len(trajectories) > 1
            else np.zeros_like(mean_mb)
        )

        ax.fill_between(
            time_grid,
            np.maximum(0.0, mean_mb - std_mb),
            mean_mb + std_mb,
            step="post",
            color=color,
            alpha=0.10,
            linewidth=0,
        )
        ax.step(
            time_grid,
            mean_mb,
            where="post",
            label=f"{label} mean ({len(trajectories)} runs)",
            color=color,
            linewidth=2.4,
        )

    ax.set_title("Cumulative Data Transferred Over Time (All Runs)")
    ax.set_xlabel("Elapsed Time (s)")
    ax.set_ylabel("Cumulative Data Uploaded (MB)")
    ax.grid(True, linestyle="--", alpha=0.4)
    ax.legend()
    fig.tight_layout()
    fig.savefig(output_path, dpi=dpi)
    plt.close(fig)


def plot_request_outcomes(
    rr_df: pd.DataFrame,
    tams_df: pd.DataFrame,
    output_path: Path,
    dpi: int,
) -> None:
    """Plot grouped bar chart of HTTP 2xx Successes vs. HTTP 429 Penalties."""
    schedulers = ["Baseline Round-Robin", "TAMS"]
    success_counts = [
        int(((rr_df["status_code"] >= 200) & (rr_df["status_code"] < 300)).sum()),
        int(((tams_df["status_code"] >= 200) & (tams_df["status_code"] < 300)).sum()),
    ]
    penalty_counts = [
        int((rr_df["status_code"] == 429).sum()),
        int((tams_df["status_code"] == 429).sum()),
    ]

    x = [0, 1]
    width = 0.35
    fig, ax = plt.subplots(figsize=(7, 4.5))
    bars_ok = ax.bar([i - width / 2 for i in x], success_counts, width, label="HTTP 2xx Success", color="#2ca02c")
    bars_429 = ax.bar([i + width / 2 for i in x], penalty_counts, width, label="HTTP 429 Penalty", color="#d62728")

    ax.bar_label(bars_ok, padding=3)
    ax.bar_label(bars_429, padding=3)
    ax.set_xticks(x)
    ax.set_xticklabels(schedulers)
    ax.set_ylabel("Total HTTP Requests")
    ax.set_title("Request Outcome Breakdown Across All Runs")
    ax.grid(True, axis="y", linestyle="--", alpha=0.4)
    ax.legend()
    fig.tight_layout()
    fig.savefig(output_path, dpi=dpi)
    plt.close(fig)


def build_summary_table(rr_runs: pd.DataFrame, tams_runs: pd.DataFrame) -> pd.DataFrame:
    """Build Mean & Std comparison table across runs."""
    rows: list[dict[str, str | float]] = []
    for name, runs in (("baseline_rr", rr_runs), ("tams", tams_runs)):
        rows.append(
            {
                "scheduler": name,
                "runs": int(len(runs)),
                "goodput_mean_mbps": float(runs["goodput_mbps"].mean()),
                "goodput_std_mbps": float(runs["goodput_mbps"].std(ddof=1) if len(runs) > 1 else 0.0),
                "penalty_rate_mean_pct": float(runs["penalty_rate_pct"].mean()),
                "penalty_rate_std_pct": float(runs["penalty_rate_pct"].std(ddof=1) if len(runs) > 1 else 0.0),
                "transfer_time_mean_s": float(runs["transfer_time_s"].mean()),
                "transfer_time_std_s": float(runs["transfer_time_s"].std(ddof=1) if len(runs) > 1 else 0.0),
            }
        )
    return pd.DataFrame(rows)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate Phase 3 telemetry CSVs and generate Phase 4 charts."
    )
    parser.add_argument(
        "--rr-csv",
        type=Path,
        default=Path("results_rr.csv"),
        help="Path to Baseline Round-Robin CSV (default: results_rr.csv).",
    )
    parser.add_argument(
        "--tams-csv",
        type=Path,
        default=Path("results_tams.csv"),
        help="Path to TAMS CSV (default: results_tams.csv).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("figures"),
        help="Directory for generated 300-DPI PNGs and summary CSV (default: figures/).",
    )
    parser.add_argument(
        "--dpi",
        type=int,
        default=300,
        help="Output image DPI (default: 300).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        rr_df = load_and_validate_csv(args.rr_csv, "baseline_rr")
        tams_df = load_and_validate_csv(args.tams_csv, "tams")
    except (FileNotFoundError, ValueError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    args.output_dir.mkdir(parents=True, exist_ok=True)
    rr_runs = compute_run_metrics(rr_df)
    tams_runs = compute_run_metrics(tams_df)
    summary_df = build_summary_table(rr_runs, tams_runs)

    summary_path = args.output_dir / "summary_comparison.csv"
    summary_df.to_csv(summary_path, index=False)

    plot_cumulative_transfer(
        rr_df, tams_df, args.output_dir / "cumulative_transfer.png", args.dpi
    )
    plot_request_outcomes(
        rr_df, tams_df, args.output_dir / "request_outcomes.png", args.dpi
    )

    print(summary_df.to_string(index=False))
    print(f"[OK] Saved charts and summary to {args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
