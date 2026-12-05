#!/usr/bin/env python3
"""
Boundary Discovery: Trade #34 (Divine Rebound) vs 6 Catastrophic Disasters
========================================================================
Compares micro features during drawdown (-4bp to -12bp) to discover
the exact physical boundary separating "Recoverable Pullback" from "Terminal Collapse".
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
from antigravity.quant_pipeline.inspect_disaster_trades import get_ticks_window, AUDIT_FILE

def get_drawdown_window_features(trade_id, trade_data):
    entry_p = float(trade_data["entry_price"])
    entry_ms = int(trade_data["entry_time"] * 1000)
    exit_ms = int(trade_data["exit_time"] * 1000)
    
    df = get_ticks_window(entry_ms, exit_ms)
    if df is None or len(df) == 0:
        return None
    hold = df[(df["timestamp"] >= entry_ms) & (df["timestamp"] <= exit_ms)].copy()
    hold["sec"] = (hold["timestamp"] - entry_ms) / 1000.0
    hold["r_bp"] = (hold["mid_price"] - entry_p) / entry_p * 10000.0
    hold["net_drift"] = hold["refill_rate"] - hold["cancel_rate"]
    hold["penetration"] = hold["taker_volume_ask"] / (hold["bid_depth_1"] + 1e-5)
    
    ts_arr = hold["timestamp"].values
    nd_arr = hold["net_drift"].values
    sma5 = [float(np.mean(nd_arr[np.searchsorted(ts_arr, t - 5000, side="left"):i+1])) for i, t in enumerate(ts_arr)]
    sma10 = [float(np.mean(nd_arr[np.searchsorted(ts_arr, t - 10000, side="left"):i+1])) for i, t in enumerate(ts_arr)]
    sma30 = [float(np.mean(nd_arr[np.searchsorted(ts_arr, t - 30000, side="left"):i+1])) for i, t in enumerate(ts_arr)]
    hold["sma5"] = sma5
    hold["sma10"] = sma10
    hold["sma30"] = sma30
    
    # Extract rows where r_bp is in the danger zone: [-10.0, -4.0]
    danger = hold[(hold["r_bp"] <= -4.0) & (hold["r_bp"] >= -12.0)]
    if len(danger) == 0:
        # If no ticks in [-12, -4], take deepest 10%
        danger = hold.nsmallest(max(5, int(len(hold) * 0.1)), "r_bp")
        
    return {
        "trade_id": trade_id,
        "actual_pnl": float(trade_data["pnl_bp"]),
        "n_danger_ticks": len(danger),
        "mean_r_bp": float(danger["r_bp"].mean()),
        "min_r_bp": float(danger["r_bp"].min()),
        "mean_sma5": float(danger["sma5"].mean()),
        "mean_sma10": float(danger["sma10"].mean()),
        "mean_sma30": float(danger["sma30"].mean()),
        "min_sma30": float(danger["sma30"].min()),
        "mean_tot_bid": float(danger["total_bid_depth"].mean()),
        "min_tot_bid": float(danger["total_bid_depth"].min()),
        "mean_bid_d1": float(danger["bid_depth_1"].mean()),
        "min_bid_d1": float(danger["bid_depth_1"].min()),
        "max_penetration": float(danger["penetration"].max()),
        "mean_penetration": float(danger["penetration"].mean()),
        "max_taker_ask": float(danger["taker_volume_ask"].max()),
    }

def main():
    trades = {}
    with open(AUDIT_FILE) as f:
        for line in f:
            if "POSITION_EXIT" in line:
                d = json.loads(line)["data"]
                trades[d["trade_id"]] = d

    all_ids = [34, 134, 152, 58, 100, 147, 60]
    rows = []
    for tid in all_ids:
        res = get_drawdown_window_features(tid, trades[tid])
        if res:
            rows.append(res)

    df_comp = pd.DataFrame(rows)
    print("\n" + "="*120)
    print("PHYSICAL BOUNDARY: Trade #34 (Rebound) vs 6 Disasters in Danger Zone (Drawdown -4bp to -12bp)")
    print("="*120)
    cols = ["trade_id", "actual_pnl", "min_r_bp", "mean_sma5", "mean_sma10", "mean_sma30", "min_sma30", "min_tot_bid", "min_bid_d1", "max_penetration", "max_taker_ask"]
    print(df_comp[cols].to_string(index=False, formatters={
        "actual_pnl": "{:+.1f}bp".format,
        "min_r_bp": "{:+.1f}bp".format,
        "mean_sma5": "{:+.3f}".format,
        "mean_sma10": "{:+.3f}".format,
        "mean_sma30": "{:+.3f}".format,
        "min_sma30": "{:+.3f}".format,
        "min_tot_bid": "{:.1f} BTC".format,
        "min_bid_d1": "{:.3f} BTC".format,
        "max_penetration": "{:.1f}x".format,
        "max_taker_ask": "{:.2f} BTC".format,
    }))

if __name__ == "__main__":
    main()
