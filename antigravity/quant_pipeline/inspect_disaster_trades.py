#!/usr/bin/env python3
"""
Inspect Catastrophic Trades Micro Dynamics
===========================================
Outputs second-by-second details of the 6 catastrophic trades
to discover exact breakdown triggers and lead times.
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

BASE_DIR = "/home/azureuser/antigravity"
DATA_DIR = os.path.join(BASE_DIR, "data", "mm_research")
AUDIT_FILE = os.path.join(DATA_DIR, "paper_audit_peg2.jsonl")
MICRO_DIR = os.path.join(BASE_DIR, "data", "parquet", "orderbook_micro")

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

def get_ticks_window(t_start_ms, t_end_ms):
    dt_start = datetime.fromtimestamp(t_start_ms / 1000.0, tz=timezone.utc)
    dt_end = datetime.fromtimestamp(t_end_ms / 1000.0, tz=timezone.utc)
    dates = {dt_start.strftime("%Y-%m-%d"), dt_end.strftime("%Y-%m-%d")}
    all_files = []
    for d_str in dates:
        all_files.extend(get_day_files(d_str))
    all_files.sort(key=lambda x: x[0])
    ts_list = [x[0] for x in all_files]
    if not all_files:
        return None

    idx_start = max(0, bisect.bisect_left(ts_list, t_start_ms - 25000) - 1)
    idx_end = min(len(all_files), bisect.bisect_right(ts_list, t_end_ms + 10000) + 1)
    candidate_files = [all_files[i][1] for i in range(idx_start, idx_end)]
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

def main():
    target_ids = [134, 152, 100, 60, 58, 147]
    trades = {}
    with open(AUDIT_FILE) as f:
        for line in f:
            if "POSITION_EXIT" in line:
                d = json.loads(line)["data"]
                if d.get("trade_id") in target_ids:
                    trades[d["trade_id"]] = d

    print(f"Loaded {len(trades)} target trades.")

    for tid in target_ids:
        tr = trades[tid]
        pnl = float(tr["pnl_bp"])
        entry_p = float(tr["entry_price"])
        entry_ms = int(tr["entry_time"] * 1000)
        dt_entry = datetime.fromtimestamp(tr["entry_time"], tz=timezone(timedelta(hours=9)))
        print("\n" + "="*90)
        print(f"TRADE #{tid} | Actual PnL: {pnl:.2f} bp | Entry: {dt_entry.strftime('%Y-%m-%d %H:%M:%S')} JST | Entry Price: {entry_p:.1f}")
        print("="*90)

        df = get_ticks_window(entry_ms, entry_ms + 180_000)
        if df is None or len(df) == 0:
            print("  No ticks found!")
            continue

        hold = df[(df["timestamp"] >= entry_ms) & (df["timestamp"] <= entry_ms + 180_000)].copy()
        hold["sec"] = (hold["timestamp"] - entry_ms) / 1000.0
        hold["r_bp"] = (hold["mid_price"] - entry_p) / entry_p * 10000.0
        hold["net_drift"] = hold["refill_rate"] - hold["cancel_rate"]
        hold["penetration"] = hold["taker_volume_ask"] / (hold["bid_depth_1"] + 1e-5)

        # Rolling 5s and 30s
        ts_arr = hold["timestamp"].values
        nd_arr = hold["net_drift"].values
        sma5 = []
        sma30 = []
        for i, t in enumerate(ts_arr):
            i5 = np.searchsorted(ts_arr, t - 5000, side="left")
            i30 = np.searchsorted(ts_arr, t - 30000, side="left")
            sma5.append(float(np.mean(nd_arr[i5:i+1])))
            sma30.append(float(np.mean(nd_arr[i30:i+1])))
        hold["sma5"] = sma5
        hold["sma30"] = sma30

        # Sample at ~3 second intervals or when r_bp changes significantly
        sampled = []
        last_sec = -99
        for idx, row in hold.iterrows():
            if row["sec"] - last_sec >= 4.0 or abs(row["r_bp"]) >= 10.0 and (row["sec"] - last_sec >= 1.0):
                sampled.append(row)
                last_sec = row["sec"]

        df_sample = pd.DataFrame(sampled)
        cols = ["sec", "mid_price", "r_bp", "net_drift", "sma5", "sma30", "taker_volume_ask", "bid_depth_1", "total_bid_depth", "penetration"]
        print(df_sample[cols].head(25).to_string(index=False, formatters={
            "sec": "{:.1f}s".format,
            "mid_price": "{:.1f}".format,
            "r_bp": "{:+.2f}bp".format,
            "net_drift": "{:+.2f}".format,
            "sma5": "{:+.2f}".format,
            "sma30": "{:+.2f}".format,
            "taker_volume_ask": "{:.2f}".format,
            "bid_depth_1": "{:.2f}".format,
            "total_bid_depth": "{:.1f}".format,
            "penetration": "{:.1f}x".format
        }))

if __name__ == "__main__":
    main()
