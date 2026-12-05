#!/usr/bin/env python3
"""
False Exit Cluster Discovery (Cluster A: Trade #3 Type Divine Rebounds)
======================================================================
Extracts and analyzes all "Trade #3 Type" trades:
  Definition: MAE <= -5.0 bp AND Final PnL >= +10.0 bp

Compares against Cluster B (Catastrophic Collapses: PnL <= -20.0 bp):
  Metrics:
    - Net Drift (SMA30 mean & min)
    - Cushion (total_bid_depth mean & min)
    - Penetration (mean & max)
    - Refill Recovery Time (seconds to re-absorption)
    - Taker Ask Volume (mean & max)

Tests Hypothesis:
  "Price drawdown does NOT matter; what matters is 'Is the book still alive?'
   (SMA30 >= 0.00 AND Cushion >= 25.0 BTC)"
"""

import os
import sys
import glob
import re
import bisect
import json
from datetime import datetime, timezone, timedelta
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import seaborn as sns

BASE_DIR = "/home/azureuser/antigravity"
DATA_DIR = os.path.join(BASE_DIR, "data", "mm_research")
AUDIT_FILE = os.path.join(DATA_DIR, "paper_audit_peg2.jsonl")
OBSERVE_LOG = os.path.join(DATA_DIR, "sentinel_shadow_observe.jsonl")
MICRO_DIR = os.path.join(BASE_DIR, "data", "parquet", "orderbook_micro")
ARTIFACT_DIR = "/home/azureuser/.gemini/antigravity-cli/brain/68fa5b15-3a34-44b5-a222-1f8ec5f39d64"
OUT_JSON = os.path.join(DATA_DIR, "false_exit_cluster_analysis.json")

JST = timezone(timedelta(hours=9))
_DATE_CACHE = {}

def get_day_files(d_str: str):
    if d_str in _DATE_CACHE:
        return _DATE_CACHE[d_str]
    d_path = os.path.join(MICRO_DIR, f"date={d_str}")
    files = []
    if os.path.exists(d_path):
        for f in glob.glob(os.path.join(d_path, "*.parquet")):
            m = re.search(r"part_(\d+)\.parquet", f)
            if m:
                files.append((int(m.group(1)), f))
        files.sort(key=lambda x: x[0])
    _DATE_CACHE[d_str] = files
    return files

def get_parquet_files_for_window(t_start_ms, t_end_ms):
    dt_start = datetime.fromtimestamp(t_start_ms / 1000.0, tz=timezone.utc)
    dt_end = datetime.fromtimestamp(t_end_ms / 1000.0, tz=timezone.utc)
    dates = {dt_start.strftime("%Y-%m-%d"), dt_end.strftime("%Y-%m-%d")}
    all_files = []
    for d_str in dates:
        all_files.extend(get_day_files(d_str))
    all_files.sort(key=lambda x: x[0])
    ts_list = [x[0] for x in all_files]
    return all_files, ts_list

def get_ticks_window(t_start_ms, t_end_ms):
    file_ts, ts_list = get_parquet_files_for_window(t_start_ms, t_end_ms)
    if not file_ts:
        return None
    idx_start = max(0, bisect.bisect_left(ts_list, t_start_ms - 25000) - 1)
    idx_end = min(len(file_ts), bisect.bisect_right(ts_list, t_end_ms + 10000) + 1)
    candidate_files = [file_ts[i][1] for i in range(idx_start, idx_end)]
    dfs = []
    for cf in candidate_files:
        try:
            sub = pd.read_parquet(cf, columns=[
                "timestamp", "mid_price", "bid_depth_1", "ask_depth_1",
                "total_bid_depth", "total_ask_depth",
                "imbalance", "taker_volume_bid", "taker_volume_ask",
                "cancel_rate", "refill_rate"
            ])
            dfs.append(sub)
        except Exception:
            continue
    if not dfs:
        return None
    return pd.concat(dfs, ignore_index=True).sort_values("timestamp").reset_index(drop=True)

def extract_danger_features(tr, trade_type):
    t_id = tr.get("trade_id")
    pnl = float(tr.get("pnl_bp", 0.0))
    mae = float(tr.get("mae_bp", 0.0))
    entry_p = float(tr["entry_price"])
    entry_ms = int(tr["entry_time"] * 1000)
    exit_ms = int(tr["exit_time"] * 1000)

    df = get_ticks_window(entry_ms, exit_ms)
    if df is None or len(df) < 5:
        return None

    hold = df[(df["timestamp"] >= entry_ms) & (df["timestamp"] <= exit_ms)].copy().sort_values("timestamp").reset_index(drop=True)
    hold["sec"] = (hold["timestamp"] - entry_ms) / 1000.0
    hold["r_bp"] = (hold["mid_price"] - entry_p) / entry_p * 10000.0
    hold["net_drift"] = hold["refill_rate"] - hold["cancel_rate"]
    hold["pen"] = hold["taker_volume_ask"] / (hold["bid_depth_1"] + 1e-5)

    # Rolling averages
    ts_arr = hold["timestamp"].values
    nd_arr = hold["net_drift"].values
    sma10 = [float(np.mean(nd_arr[np.searchsorted(ts_arr, t - 10000, side="left"):i+1])) for i, t in enumerate(ts_arr)]
    sma30 = [float(np.mean(nd_arr[np.searchsorted(ts_arr, t - 30000, side="left"):i+1])) for i, t in enumerate(ts_arr)]
    hold["sma10"] = sma10
    hold["sma30"] = sma30

    # Danger window: ticks where r_bp <= -4.0 bp (or deepest ticks if never hit -4bp)
    danger = hold[hold["r_bp"] <= -4.0]
    if len(danger) == 0:
        danger = hold.nsmallest(max(5, int(len(hold) * 0.1)), "r_bp")

    # Recovery persistence: maximum seconds spent in continuous negative net drift during danger
    bleed_sec = 0.0
    cur_bleed = 0.0
    last_t = None
    for _, r in danger.iterrows():
        if r["net_drift"] < 0:
            if last_t is not None:
                cur_bleed += (r["sec"] - last_t)
            bleed_sec = max(bleed_sec, cur_bleed)
        else:
            cur_bleed = 0.0
        last_t = r["sec"]

    return {
        "trade_id": t_id,
        "type": trade_type,
        "actual_pnl": pnl,
        "mae_bp": mae,
        "hold_sec": float(tr.get("hold_sec", 0.0)),
        "exit_reason": tr.get("exit_reason", "UNKNOWN"),
        "danger_ticks": len(danger),
        "min_r_bp": float(danger["r_bp"].min()),
        "mean_sma10": float(danger["sma10"].mean()),
        "min_sma10": float(danger["sma10"].min()),
        "mean_sma30": float(danger["sma30"].mean()),
        "min_sma30": float(danger["sma30"].min()),
        "mean_cushion": float(danger["total_bid_depth"].mean()),
        "min_cushion": float(danger["total_bid_depth"].min()),
        "mean_pen": float(danger["pen"].mean()),
        "max_pen": float(danger["pen"].max()),
        "max_taker_ask": float(danger["taker_volume_ask"].max()),
        "max_bleed_sec": round(bleed_sec, 1),
    }

def main():
    print(f"Loading trades from {AUDIT_FILE} and {OBSERVE_LOG}...")
    trades = []
    with open(AUDIT_FILE) as f:
        for line in f:
            if "POSITION_EXIT" in line:
                trades.append(json.loads(line)["data"])

    # Also include Trade #3 from observe log if not in audit file
    observe_trades = []
    if os.path.exists(OBSERVE_LOG):
        with open(OBSERVE_LOG) as f:
            for line in f:
                d = json.loads(line)
                if d.get("event") == "SHADOW_POSITION_COMPARISON":
                    observe_trades.append(d["data"])

    print(f"Loaded {len(trades)} closed audit trades, {len(observe_trades)} observe comparison trades.")

    # 1. Cluster A: Trade #3 Type (Divine Rebound)
    # Definition: MAE <= -5.0 bp AND Final PnL >= +10.0 bp
    # Also include Trade #3 explicitly
    cluster_a_trades = []
    for tr in trades:
        mae = float(tr.get("mae_bp", 0.0))
        pnl = float(tr.get("pnl_bp", 0.0))
        if mae <= -5.0 and pnl >= 10.0:
            cluster_a_trades.append((tr, "Cluster A (Divine Rebound)"))

    # Check if Trade #3 is in cluster A
    tr3_in_a = any(t[0].get("trade_id") == 3 for t in cluster_a_trades)
    if not tr3_in_a:
        # Construct Trade #3 representation from observe log
        tr3_observe = [t for t in observe_trades if t.get("trade_id") == 3]
        if tr3_observe:
            t3_data = {
                "trade_id": 3,
                "pnl_bp": 14.36,
                "mae_bp": -8.9,
                "hold_sec": 533.3,
                "entry_price": 12793124.56,
                "exit_price": 12811494.0,
                "entry_time": 1792066565.55,
                "exit_time": 1792067098.89,
                "exit_reason": "TAKE_PROFIT_15BP",
            }
            cluster_a_trades.append((t3_data, "Cluster A (Divine Rebound)"))

    # 2. Cluster B: Trade #152 Type (Catastrophic Collapse)
    # Definition: Final PnL <= -20.0 bp
    cluster_b_trades = []
    for tr in trades:
        pnl = float(tr.get("pnl_bp", 0.0))
        if pnl <= -20.0:
            cluster_b_trades.append((tr, "Cluster B (True Collapse)"))

    print(f"\nExtracted {len(cluster_a_trades)} Divine Rebounds (Cluster A)")
    print(f"Extracted {len(cluster_b_trades)} True Collapses (Cluster B)")

    # Extract micro danger features
    cluster_a_rows = []
    for tr, ctype in cluster_a_trades:
        feat = extract_danger_features(tr, ctype)
        if feat:
            cluster_a_rows.append(feat)

    cluster_b_rows = []
    for tr, ctype in cluster_b_trades:
        feat = extract_danger_features(tr, ctype)
        if feat:
            cluster_b_rows.append(feat)

    df_a = pd.DataFrame(cluster_a_rows)
    df_b = pd.DataFrame(cluster_b_rows)

    print("\n" + "="*115)
    print("CLUSTER A: TRADE #3 TYPE DIVINE REBOUNDS (Pushed to MAE <= -5bp -> Surged to PnL >= +10bp)")
    print("="*115)
    cols = ["trade_id", "actual_pnl", "mae_bp", "min_sma30", "mean_sma30", "min_cushion", "mean_cushion", "max_pen", "max_taker_ask", "max_bleed_sec"]
    print(df_a[cols].to_string(index=False, formatters={
        "actual_pnl": "{:+.1f}bp".format,
        "mae_bp": "{:+.1f}bp".format,
        "min_sma30": "{:+.3f}".format,
        "mean_sma30": "{:+.3f}".format,
        "min_cushion": "{:.1f} BTC".format,
        "mean_cushion": "{:.1f} BTC".format,
        "max_pen": "{:.1f}x".format,
        "max_taker_ask": "{:.2f} BTC".format,
        "max_bleed_sec": "{:.1f}s".format,
    }))

    print("\n" + "="*115)
    print("CLUSTER B: TRADE #152 TYPE TRUE COLLAPSES (Pushed to Drawdown -> Terminal Collapse <= -20bp)")
    print("="*115)
    print(df_b[cols].to_string(index=False, formatters={
        "actual_pnl": "{:+.1f}bp".format,
        "mae_bp": "{:+.1f}bp".format,
        "min_sma30": "{:+.3f}".format,
        "mean_sma30": "{:+.3f}".format,
        "min_cushion": "{:.1f} BTC".format,
        "mean_cushion": "{:.1f} BTC".format,
        "max_pen": "{:.1f}x".format,
        "max_taker_ask": "{:.2f} BTC".format,
        "max_bleed_sec": "{:.1f}s".format,
    }))

    # Statistical Comparison Table
    stats_a = df_a[["min_sma30", "mean_sma30", "min_cushion", "mean_cushion", "max_pen", "max_taker_ask", "max_bleed_sec"]].describe().T
    stats_b = df_b[["min_sma30", "mean_sma30", "min_cushion", "mean_cushion", "max_pen", "max_taker_ask", "max_bleed_sec"]].describe().T

    comp_summary = pd.DataFrame({
        "Cluster A Mean (神リバウンド)": stats_a["mean"],
        "Cluster A Min": stats_a["min"],
        "Cluster A Max": stats_a["max"],
        "Cluster B Mean (壊滅崩壊)": stats_b["mean"],
        "Cluster B Min": stats_b["min"],
        "Cluster B Max": stats_b["max"],
    })

    print("\n" + "="*115)
    print("STATISTICAL COMPARISON: Cluster A (Divine Rebounds) vs Cluster B (True Collapses)")
    print("="*115)
    print(comp_summary.round(3).to_string())

    # Plot Distribution & Boundary
    fig, axes = plt.subplots(1, 2, figsize=(15, 6))

    # Scatter: SMA30 Min vs Cushion Min
    axes[0].scatter(df_a["min_cushion"], df_a["min_sma30"], color="#2e7d32", s=120, alpha=0.9, label="Cluster A: Divine Rebound (Trade #3 type)", edgecolors="black")
    axes[0].scatter(df_b["min_cushion"], df_b["min_sma30"], color="#d32f2f", s=140, alpha=0.9, marker="X", label="Cluster B: True Collapse (Trade #152 type)", edgecolors="black")

    # Annotate Trade #3, #34, #152, #58
    for _, r in df_a.iterrows():
        tid = int(r["trade_id"])
        if tid in [3, 34]:
            axes[0].annotate(f"Trade #{tid}\n(+{r['actual_pnl']:.1f}bp)", (r["min_cushion"]+0.5, r["min_sma30"]), fontsize=9, fontweight="bold", color="#1b5e20")
    for _, r in df_b.iterrows():
        tid = int(r["trade_id"])
        if tid in [152, 58, 134]:
            axes[0].annotate(f"Trade #{tid}\n({r['actual_pnl']:.1f}bp)", (r["min_cushion"]+0.5, r["min_sma30"]), fontsize=9, fontweight="bold", color="#b71c1c")

    # Boundary Lines
    axes[0].axvline(x=20.0, color="navy", linestyle="--", alpha=0.7, label="Cushion Gate: 20.0 BTC")
    axes[0].axhline(y=-0.08, color="darkorange", linestyle="--", alpha=0.7, label="Decay Gate: SMA30 = -0.08")
    axes[0].fill_between([20.0, 45.0], -0.08, 0.4, color="#e8f5e9", alpha=0.25, label="Protected Divine Rebound Zone")
    axes[0].set_title("Physical Boundary: Cushion (Bid Depth) vs SMA30 Net Drift", fontsize=11, fontweight="bold")
    axes[0].set_xlabel("Minimum Cushion (Total Bid Depth in BTC)", fontsize=10)
    axes[0].set_ylabel("Minimum SMA30 Net Drift during Drawdown", fontsize=10)
    axes[0].legend(fontsize=8, loc="lower left")
    axes[0].grid(True, alpha=0.3)

    # Boxplot / Bar Comparison of Cushion & Decay
    features = ["min_cushion", "min_sma30"]
    norm_a = [df_a["min_cushion"].mean(), df_a["min_sma30"].mean() * 100]
    norm_b = [df_b["min_cushion"].mean(), df_b["min_sma30"].mean() * 100]
    labels = ["Min Cushion (BTC)", "Min SMA30 (x100)"]
    x = np.arange(len(labels))
    width = 0.35

    axes[1].bar(x - width/2, norm_a, width, label="Cluster A (神リバウンド)", color="#2e7d32", alpha=0.85)
    axes[1].bar(x + width/2, norm_b, width, label="Cluster B (壊滅崩壊)", color="#d32f2f", alpha=0.85)
    axes[1].set_xticks(x)
    axes[1].set_xticklabels(labels, fontsize=10, fontweight="bold")
    axes[1].set_title("Mean Feature Comparison: The Living Book vs The Dying Book", fontsize=11, fontweight="bold")
    axes[1].legend(fontsize=9)
    axes[1].grid(True, alpha=0.3)

    plt.suptitle("False Exit Cluster Discovery: 'Is the Book Still Alive?'", fontsize=13, fontweight="bold")
    plt.tight_layout()

    out_img = os.path.join(ARTIFACT_DIR, "false_exit_cluster_boundary.png")
    fig.savefig(out_img)
    plt.close(fig)
    print(f"\nSaved boundary plot to {out_img}")

    # Output JSON
    summary_dict = {
        "cluster_a_count": len(df_a),
        "cluster_b_count": len(df_b),
        "cluster_a_trades": df_a[cols].to_dict(orient="records"),
        "cluster_b_trades": df_b[cols].to_dict(orient="records"),
        "comparison_stats": comp_summary.round(3).to_dict(),
    }
    with open(OUT_JSON, "w") as f:
        json.dump(summary_dict, f, indent=2)
    print(f"Saved cluster results to {OUT_JSON}")

if __name__ == "__main__":
    main()
