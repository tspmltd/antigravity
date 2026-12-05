#!/usr/bin/env python3
"""
Phase B: Drop Onset Precursor Dataset Generator
==============================================
Generates high-resolution multi-horizon precursor dataset for:
  - T_drop - 15s
  - T_drop - 10s
  - T_drop - 5s
  - T_drop - 1s (Critical: 1 second before collapse)
  - T_drop (Onset)

Computes core variables for Early Warning Score (Collapse Early Warning):
  1. -ΔRefill (Refill deceleration)
  2. ΔCancel (Cancel surge)
  3. Penetration (Taker ask to bid depth)
  4. AskDepthGrowth (Upper wall accumulation)
"""

import os
import sys
import glob
import re
import bisect
import json
import numpy as np
import pandas as pd

BASE_DIR = "/home/azureuser/antigravity"
DATA_DIR = os.path.join(BASE_DIR, "data", "mm_research", "recovery_capacity_dataset")
MICRO_DIR = os.path.join(BASE_DIR, "data", "parquet", "orderbook_micro")
FULL_DATASET = os.path.join(DATA_DIR, "recovery_capacity_full_dataset.parquet")
OUT_PARQUET = os.path.join(DATA_DIR, "drop_onset_precursors_15_10_5_1s.parquet")
OUT_JSON = os.path.join(DATA_DIR, "drop_onset_precursors_summary.json")

def load_day_file_index(date_str: str):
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

def get_ticks_around(file_ts, ts_list, t_target, window_ms=30000):
    t_min = t_target - window_ms
    t_max = t_target + 10000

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
    return pd.concat(dfs, ignore_index=True).sort_values("timestamp").reset_index(drop=True)

def compute_tick_metrics(row):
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
        "penetration": t_ask / (bid_d1 + eps),
        "total_bid_depth": tot_bid,
        "total_ask_depth": tot_ask,
        "bid_depth_1": bid_d1,
        "ask_depth_1": ask_d1,
        "depth_ratio": bid_d1 / (ask_d1 + eps),
        "imbalance": float(row.get("imbalance", 0.0)),
        "micro_dev_bp": (mdev / mid) * 10000.0 if mid > 0 else 0.0,
        "taker_volume_ask": t_ask,
        "taker_total_volume": t_ask + t_bid,
    }

def main():
    print(f"Loading full dataset from {FULL_DATASET}...")
    df_full = pd.read_parquet(FULL_DATASET)

    # Focus on dates with validated refill/cancel stream (2026-10-08 onwards)
    recent_dates = [d for d in sorted(df_full["date"].unique()) if d >= "2026-10-08"]
    print(f"Target dates: {recent_dates}")
    df_sub = df_full[df_full["date"].isin(recent_dates) & df_full["target_label"].isin([1, 2])].copy()
    print(f"Total drop candidates (L1 & L2): {len(df_sub)}")

    # Sample balanced events: up to 350 of L1, 350 of L2
    l1_df = df_sub[df_sub["target_label"] == 1]
    l2_df = df_sub[df_sub["target_label"] == 2]
    n_sample = min(350, len(l1_df), len(l2_df))
    sampled = pd.concat([
        l1_df.sample(n=n_sample, random_state=42),
        l2_df.sample(n=n_sample, random_state=42),
    ]).sort_values("timestamp").reset_index(drop=True)
    print(f"Processing {len(sampled)} balanced drop events...")

    rows = []
    for date_str, grp in sampled.groupby("date"):
        print(f"Processing date {date_str} ({len(grp)} events)...")
        file_ts, ts_list = load_day_file_index(date_str)
        if not file_ts:
            continue

        for _, ev in grp.iterrows():
            t0 = ev["timestamp"]
            lbl = ev["target_label"]
            mid0 = ev["mid_price"]

            # Load ticks covering [t0 - 20s, t0 + 20s]
            df_ticks = get_ticks_around(file_ts, ts_list, t0, window_ms=25000)
            if df_ticks is None or len(df_ticks) < 10:
                continue

            # Identify exact T_drop (first time mid drops by >= 1.0 bp from t0)
            ts_arr = df_ticks["timestamp"].values
            mid_arr = df_ticks["mid_price"].values

            fut_mask = ts_arr >= t0
            if not np.any(fut_mask):
                continue

            rets = (mid_arr[fut_mask] - mid0) / mid0 * 10000.0
            drop_idxs = np.where(rets <= -1.0)[0]
            if len(drop_idxs) == 0:
                continue

            t_drop = ts_arr[fut_mask][drop_idxs[0]]

            # Ensure we have history before t_drop
            df_past = get_ticks_around(file_ts, ts_list, t_drop, window_ms=30000)
            if df_past is None:
                continue
            past_ts = df_past["timestamp"].values

            # Target horizons relative to t_drop: -15s, -10s, -5s, -1s, 0s
            horizons = {
                "m15": t_drop - 15000,
                "m10": t_drop - 10000,
                "m5":  t_drop - 5000,
                "m1":  t_drop - 1000,  # 1s before drop!
                "m0":  t_drop,
            }

            row_data = {
                "date": date_str,
                "t0": t0,
                "t_drop": t_drop,
                "target_label": int(lbl),
                "mae_15": float(ev.get("mae_15", 0.0)),
            }

            valid = True
            h_metrics = {}
            for h_name, target_t in horizons.items():
                idx = np.searchsorted(past_ts, target_t, side="right") - 1
                if idx < 0 or idx >= len(df_past):
                    valid = False
                    break
                m = compute_tick_metrics(df_past.iloc[idx].to_dict())
                h_metrics[h_name] = m
                for k, v in m.items():
                    row_data[f"{k}__{h_name}"] = v

            if not valid:
                continue

            # Derive Early Warning Dynamics:
            # 1. -ΔRefill (from -10s to -1s)
            delta_refill_10_to_1 = h_metrics["m1"]["refill_rate"] - h_metrics["m10"]["refill_rate"]
            row_data["minus_delta_refill_10_1"] = -delta_refill_10_to_1

            # 2. ΔCancel (from -10s to -1s)
            delta_cancel_10_to_1 = h_metrics["m1"]["cancel_rate"] - h_metrics["m10"]["cancel_rate"]
            row_data["delta_cancel_10_1"] = delta_cancel_10_to_1

            # 3. Penetration at -1s
            row_data["penetration_1s"] = h_metrics["m1"]["penetration"]

            # 4. AskDepthGrowth (from -10s to -1s)
            ask_growth_10_to_1 = h_metrics["m1"]["total_ask_depth"] - h_metrics["m10"]["total_ask_depth"]
            row_data["ask_depth_growth_10_1"] = ask_growth_10_to_1

            # Net Drift (Refill - Cancel velocity)
            row_data["net_drift_10_1"] = delta_refill_10_to_1 - delta_cancel_10_to_1

            rows.append(row_data)

    df_precursors = pd.DataFrame(rows)
    print(f"\nSuccessfully built Precursor Dataset: {len(df_precursors)} samples")
    print("Label distribution in precursor dataset:")
    print(df_precursors["target_label"].value_counts())

    # Save Parquet
    df_precursors.to_parquet(OUT_PARQUET, index=False)
    print(f"Saved parquet to {OUT_PARQUET}")

    # Compute Statistical Comparison of Warning Score Components (L1 vs L2)
    l1 = df_precursors[df_precursors["target_label"] == 1]
    l2 = df_precursors[df_precursors["target_label"] == 2]

    stats_summary = {
        "n_samples": {"L1_RECOVER": len(l1), "L2_BREAKDOWN": len(l2)},
        "components": {
            "minus_delta_refill_10_1": {
                "L1_mean": float(l1["minus_delta_refill_10_1"].mean()),
                "L1_median": float(l1["minus_delta_refill_10_1"].median()),
                "L2_mean": float(l2["minus_delta_refill_10_1"].mean()),
                "L2_median": float(l2["minus_delta_refill_10_1"].median()),
            },
            "delta_cancel_10_1": {
                "L1_mean": float(l1["delta_cancel_10_1"].mean()),
                "L1_median": float(l1["delta_cancel_10_1"].median()),
                "L2_mean": float(l2["delta_cancel_10_1"].mean()),
                "L2_median": float(l2["delta_cancel_10_1"].median()),
            },
            "penetration_1s": {
                "L1_mean": float(l1["penetration_1s"].mean()),
                "L1_median": float(l1["penetration_1s"].median()),
                "L2_mean": float(l2["penetration_1s"].mean()),
                "L2_median": float(l2["penetration_1s"].median()),
            },
            "ask_depth_growth_10_1": {
                "L1_mean": float(l1["ask_depth_growth_10_1"].mean()),
                "L1_median": float(l1["ask_depth_growth_10_1"].median()),
                "L2_mean": float(l2["ask_depth_growth_10_1"].mean()),
                "L2_median": float(l2["ask_depth_growth_10_1"].median()),
            },
            "net_drift_10_1": {
                "L1_mean": float(l1["net_drift_10_1"].mean()),
                "L1_median": float(l1["net_drift_10_1"].median()),
                "L2_mean": float(l2["net_drift_10_1"].mean()),
                "L2_median": float(l2["net_drift_10_1"].median()),
            }
        }
    }

    with open(OUT_JSON, "w") as f:
        json.dump(stats_summary, f, indent=2)
    print(f"Saved summary to {OUT_JSON}")

    print("\n--- Summary of Early Warning Components (10s -> 1s before Drop) ---")
    for k, v in stats_summary["components"].items():
        print(f"{k:<25} | L1 (戻る) Mean: {v['L1_mean']:+8.4f} (Med: {v['L1_median']:+8.4f}) vs L2 (崩壊) Mean: {v['L2_mean']:+8.4f} (Med: {v['L2_median']:+8.4f})")

if __name__ == "__main__":
    main()
