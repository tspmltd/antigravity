#!/usr/bin/env python3
"""
BREAKDOWN Precursor Trajectory & Early Warning Score Analysis
============================================================
Extracts microstructure feature evolution at:
  - T-15s (15s before event)
  - T-10s (10s before event)
  - T-5s  (5s before event)
  - T_0   (Event / breakdown drop onset)

Compares:
  - L2: BREAKDOWN (売られ続ける)
  - L1: RECOVER   (売られても戻る)
  - L0: RESILIENT (売られない/即反発)

Objective:
  Discover the "Beginning of Collapse" (崩壊の始まり) and construct
  the Early Warning Precursor Score.
"""

import os
import sys
import glob
import re
import bisect
import json
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import seaborn as sns

BASE_DIR = "/home/azureuser/antigravity"
DATA_DIR = os.path.join(BASE_DIR, "data", "mm_research", "recovery_capacity_dataset")
FULL_DATASET = os.path.join(DATA_DIR, "recovery_capacity_full_dataset.parquet")
MICRO_DIR = os.path.join(BASE_DIR, "data", "parquet", "orderbook_micro")
ARTIFACT_DIR = "/home/azureuser/.gemini/antigravity-cli/brain/68fa5b15-3a34-44b5-a222-1f8ec5f39d64"
OUT_JSON = os.path.join(DATA_DIR, "breakdown_precursors_results.json")

plt.rcParams["font.family"] = "sans-serif"
plt.rcParams["figure.dpi"] = 150

# Target features to track over T-15, T-10, T-5, T0
TRACK_FEATURES = [
    "refill_rate",
    "cancel_rate",
    "refill_net",
    "refill_cancel_ratio",
    "total_bid_depth",
    "total_ask_depth",
    "depth_ratio",
    "bid_depth_1",
    "imbalance",
    "micro_dev_bp",
    "taker_volume_ask",
    "taker_total_volume",
    "taker_ask_to_bid_depth",
]

def load_day_file_index(date_str: str):
    """Build sorted timestamp index of parquet files for a given date."""
    d_path = os.path.join(MICRO_DIR, f"date={date_str}")
    files = sorted(glob.glob(os.path.join(d_path, "*.parquet")))
    file_ts = []
    for f in files:
        m = re.search(r"part_(\d+)\.parquet", f)
        if m:
            file_ts.append((int(m.group(1)), f))
    file_ts.sort(key=lambda x: x[0])
    ts_list = [x[0] for x in file_ts]
    return file_ts, ts_list

def get_ticks_around(file_ts, ts_list, t_target, window_ms=25000):
    """Load ticks covering [t_target - window_ms, t_target + 5000]."""
    t_min = t_target - window_ms
    t_max = t_target + 5000

    idx_start = max(0, bisect.bisect_left(ts_list, t_min) - 1)
    idx_end = min(len(file_ts), bisect.bisect_right(ts_list, t_max) + 1)

    candidate_files = [file_ts[i][1] for i in range(idx_start, idx_end)]
    dfs = []
    for cf in candidate_files:
        try:
            sub = pd.read_parquet(cf, columns=[
                "timestamp", "mid_price", "micro_price", "micro_dev",
                "bid_depth_1", "ask_depth_1", "total_bid_depth", "total_ask_depth",
                "imbalance", "taker_volume_bid", "taker_volume_ask", "taker_aggressiveness",
                "cancel_rate", "refill_rate"
            ])
            dfs.append(sub)
        except Exception:
            continue
    if not dfs:
        return None
    df_window = pd.concat(dfs, ignore_index=True).sort_values("timestamp").reset_index(drop=True)
    return df_window

def compute_row_features(row):
    """Compute derived physics features for a single tick."""
    eps = 1e-5
    refill = float(row.get("refill_rate", 0.0))
    cancel = float(row.get("cancel_rate", 0.0))
    bid_d1 = float(row.get("bid_depth_1", 0.0))
    ask_d1 = float(row.get("ask_depth_1", 0.0))
    tot_bid = float(row.get("total_bid_depth", 0.0))
    tot_ask = float(row.get("total_ask_depth", 0.0))
    t_ask = float(row.get("taker_volume_ask", 0.0))
    t_bid = float(row.get("taker_volume_bid", 0.0))
    mid = float(row.get("mid_price", 1.0))
    mdev = float(row.get("micro_dev", 0.0))

    return {
        "refill_rate": refill,
        "cancel_rate": cancel,
        "refill_net": refill - cancel,
        "refill_cancel_ratio": refill / (cancel + eps),
        "total_bid_depth": tot_bid,
        "total_ask_depth": tot_ask,
        "depth_ratio": bid_d1 / (ask_d1 + eps),
        "bid_depth_1": bid_d1,
        "imbalance": float(row.get("imbalance", 0.0)),
        "micro_dev_bp": (mdev / mid) * 10000.0 if mid > 0 else 0.0,
        "taker_volume_ask": t_ask,
        "taker_total_volume": t_ask + t_bid,
        "taker_ask_to_bid_depth": t_ask / (bid_d1 + eps),
    }

def main():
    print(f"Loading reference dataset: {FULL_DATASET}")
    df_full = pd.read_parquet(FULL_DATASET)

    # Focus on high-quality recent dates (2026-10-08 to 2026-10-15)
    recent_dates = [d for d in sorted(df_full["date"].unique()) if d >= "2026-10-08"]
    print(f"Target dates: {recent_dates}")
    df_sub = df_full[df_full["date"].isin(recent_dates)].copy()

    # Sample up to 250 events per class across recent dates
    samples_per_class = 250
    sampled_dfs = []
    for lbl in [0, 1, 2]:
        lbl_df = df_sub[df_sub["target_label"] == lbl]
        n_take = min(samples_per_class, len(lbl_df))
        sampled_dfs.append(lbl_df.sample(n=n_take, random_state=42))
    df_events = pd.concat(sampled_dfs, ignore_index=True)
    print(f"Sampled events: {len(df_events)} (L0={len(sampled_dfs[0])}, L1={len(sampled_dfs[1])}, L2={len(sampled_dfs[2])})")

    # Group events by date for efficient file access
    grouped = df_events.groupby("date")

    trajectories = [] # stores dict per sample with feature values at t-15, t-10, t-5, t0

    for date_str, group in grouped:
        print(f"\nProcessing date: {date_str} ({len(group)} events)...")
        file_ts, ts_list = load_day_file_index(date_str)
        if not file_ts:
            print(f"No files for {date_str}")
            continue

        for _, ev in group.iterrows():
            t0 = ev["timestamp"]
            lbl = ev["target_label"]

            df_ticks = get_ticks_around(file_ts, ts_list, t0, window_ms=25000)
            if df_ticks is None or len(df_ticks) < 4:
                continue

            ts_arr = df_ticks["timestamp"].values

            # Target timestamps: T-15, T-10, T-5, T0
            t_targets = {
                "t_minus_15": t0 - 15000,
                "t_minus_10": t0 - 10000,
                "t_minus_5":  t0 - 5000,
                "t_zero":     t0,
            }

            sample_entry = {
                "date": date_str,
                "t0": t0,
                "target_label": int(lbl),
                "mae_15": float(ev.get("mae_15", 0.0)),
            }

            valid = True
            for point_name, target_t in t_targets.items():
                # find closest tick in df_ticks (up to target_t)
                idx = np.searchsorted(ts_arr, target_t, side="right") - 1
                if idx < 0 or idx >= len(df_ticks):
                    valid = False
                    break
                closest_row = df_ticks.iloc[idx].to_dict()
                feat_dict = compute_row_features(closest_row)
                for f, v in feat_dict.items():
                    sample_entry[f"{f}__{point_name}"] = v

            if valid:
                trajectories.append(sample_entry)

    df_traj = pd.DataFrame(trajectories)
    print(f"\nSuccessfully extracted trajectories for {len(df_traj)} events.")
    print("Events by class:")
    print(df_traj["target_label"].value_counts())

    # Aggregate by class (Mean and Median)
    points = ["t_minus_15", "t_minus_10", "t_minus_5", "t_zero"]
    class_labels = {0: "L0: RESILIENT", 1: "L1: RECOVER", 2: "L2: BREAKDOWN"}

    results_table = []

    for feat in TRACK_FEATURES:
        feat_res = {"feature": feat}
        for lbl_id, lbl_name in class_labels.items():
            sub = df_traj[df_traj["target_label"] == lbl_id]
            traj_mean = [float(sub[f"{feat}__{p}"].mean()) for p in points]
            traj_median = [float(sub[f"{feat}__{p}"].median()) for p in points]
            delta_15_to_0 = traj_mean[-1] - traj_mean[0]
            delta_15_to_5 = traj_mean[2] - traj_mean[0] # Precursor shift before T0

            feat_res[f"{lbl_name}_mean"] = traj_mean
            feat_res[f"{lbl_name}_median"] = traj_median
            feat_res[f"{lbl_name}_delta"] = delta_15_to_0
            feat_res[f"{lbl_name}_precursor_delta"] = delta_15_to_5

        results_table.append(feat_res)

    # Print summary table of trajectories
    print("\n" + "="*110)
    print(f"{'Feature':<22} | {'Class':<14} | {'T-15s':<8} | {'T-10s':<8} | {'T-5s':<8} | {'T_0 (Drop)':<10} | {'Δ Precursor (-15s -> -5s)':<20}")
    print("="*110)

    for item in results_table:
        feat = item["feature"]
        for lbl_id, lbl_name in class_labels.items():
            means = item[f"{lbl_name}_mean"]
            prec_delta = item[f"{lbl_name}_precursor_delta"]
            prefix = feat if lbl_id == 0 else ""
            print(f"{prefix:<22} | {lbl_name:<14} | {means[0]:8.4f} | {means[1]:8.4f} | {means[2]:8.4f} | {means[3]:10.4f} | {prec_delta:+10.4f}")
        print("-" * 110)

    # Plot Key Precursor Trajectories
    fig, axes = plt.subplots(2, 3, figsize=(16, 10))
    time_points_sec = [-15, -10, -5, 0]
    plot_feats = [
        ("refill_rate", "Refill Rate (再補充速度)"),
        ("cancel_rate", "Cancel Rate (キャンセル速度)"),
        ("refill_net", "Refill Net (純補充 = Refill - Cancel)"),
        ("total_bid_depth", "Total Bid Depth (累積買板クッション)"),
        ("taker_total_volume", "Taker Total Volume (成行出来高実弾)"),
        ("depth_ratio", "Depth Ratio (買い最良 / 売り最良 比率)"),
    ]

    colors = {0: "#4caf50", 1: "#2196f3", 2: "#f44336"}

    for idx, (f_col, title) in enumerate(plot_feats):
        ax = axes[idx // 3, idx % 3]
        for lbl_id, lbl_name in class_labels.items():
            sub = df_traj[df_traj["target_label"] == lbl_id]
            means = [sub[f"{f_col}__{p}"].mean() for p in points]
            sems = [sub[f"{f_col}__{p}"].sem() for p in points]
            ax.errorbar(time_points_sec, means, yerr=sems, label=lbl_name, color=colors[lbl_id], marker="o", linewidth=2.2, capsize=3)

        ax.set_title(title, fontsize=11, fontweight="bold")
        ax.set_xlabel("Seconds to Drop / Onset (s)", fontsize=10)
        ax.set_xticks(time_points_sec)
        ax.axvline(x=0, color="gray", linestyle="--", alpha=0.6)
        ax.grid(True, alpha=0.3)
        if idx == 0:
            ax.legend(fontsize=9, loc="best")

    plt.suptitle("Microstructure Precursor Trajectory: 15s Before Breakdown vs Pullback vs Resilience", fontsize=14, fontweight="bold")
    plt.tight_layout()
    plot_path = os.path.join(DATA_DIR, "breakdown_precursor_trajectories.png")
    fig.savefig(plot_path)
    if os.path.exists(ARTIFACT_DIR):
        fig.savefig(os.path.join(ARTIFACT_DIR, "breakdown_precursor_trajectories.png"))
    plt.close(fig)

    # Save to JSON
    with open(OUT_JSON, "w") as f:
        json.dump({
            "sample_counts": df_traj["target_label"].value_counts().to_dict(),
            "trajectories": results_table,
        }, f, indent=2)
    print(f"\nSaved trajectory results to {OUT_JSON}")

if __name__ == "__main__":
    main()
