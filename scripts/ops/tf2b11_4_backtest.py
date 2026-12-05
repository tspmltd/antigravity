#!/usr/bin/env python3
"""TF2B11.4 Simple Backtest.

Continuous backtest over all observations using the derived state conditions.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tf2b10_mfe_state import bisect_left, obs_ts, parse_trades
from tf2b11_market_state import load_observations, pct, tercile, mean, rnd, HORIZON_S, MFE_BP

COOLDOWN_S = 10.0 # Don't fire again within 10 seconds
SPREAD_COST_BP = 1.0 # Assume some slippage/spread cost if necessary, but we'll report gross mid-to-mid for now.

def label_continuous_path(mids: list[tuple[float, float]], entry_ts: float, entry_px: float):
    window120 = [(ts, mid) for ts, mid in mids if entry_ts < ts <= entry_ts + 120.0]
    
    if not window120:
        return None
        
    marks120 = [(mid - entry_px) / entry_px * 1e4 for _, mid in window120]
    mfe = max(marks120)
    mae = min(marks120)
    ret120 = marks120[-1]
    
    return {
        "yes": mfe >= MFE_BP,
        "mfe": mfe,
        "mae": mae,
        "ret120": ret120,
    }

def main() -> None:
    obs = load_observations()
    times = [row["ts"] for row in obs]
    mids = [(row["ts"], row["mid"]) for row in obs]
    
    # We need the cuts from the original trades to match the state definition
    trades = parse_trades()
    labeled_trades = []
    for trade in trades:
        idx = bisect_left(times, trade["entry_ts"] + 1e-6) - 1
        if idx >= 0 and trade["entry_ts"] - times[idx] <= 20.0:
            labeled_trades.append(obs[idx])
            
    half = len(labeled_trades) // 2
    early = labeled_trades[:half]
    
    features = ["bid_depth", "imb", "ask_depth"]
    cuts = {}
    for feat in features:
        usable = [row[feat] for row in early if row.get(feat) is not None]
        cuts[feat] = (pct(usable, 1/3), pct(usable, 2/3))

    def is_high(row, feat):
        if row.get(feat) is None: return False
        return tercile(row[feat], cuts[feat][0], cuts[feat][1]) == "high"

    def is_low(row, feat):
        if row.get(feat) is None: return False
        return tercile(row[feat], cuts[feat][0], cuts[feat][1]) == "low"

    conditions = {
        "State A (High Bid Depth + High Imb + Low Ask Depth)": lambda r: is_high(r, "bid_depth") and is_high(r, "imb") and is_low(r, "ask_depth"),
        "State B (High Bid Depth + High Imb)": lambda r: is_high(r, "bid_depth") and is_high(r, "imb"),
        "High Imb + Low Ask Depth (State A simplified)": lambda r: is_high(r, "imb") and is_low(r, "ask_depth"),
        "High Imb only (State B simplified)": lambda r: is_high(r, "imb"),
    }

    print(f"{'Condition':<50} | {'Trades':>6} | {'Hit%':>6} | {'MFE bp':>6} | {'MAE bp':>6} | {'Ret120 bp':>9} | {'Total Ret':>9}")
    print("-" * 110)

    for cond_name, cond_func in conditions.items():
        bt_trades = []
        last_entry_ts = 0.0
        
        for row in obs:
            if row["ts"] < last_entry_ts + COOLDOWN_S:
                continue
            
            if cond_func(row):
                entry_ts = row["ts"]
                entry_px = row["mid"]
                
                path = label_continuous_path(mids, entry_ts, entry_px)
                if path:
                    bt_trades.append(path)
                    last_entry_ts = entry_ts

        if not bt_trades:
            print(f"{cond_name:<50} |      0 |      - |      - |      - |         - |         -")
            continue
            
        n = len(bt_trades)
        hit_rate = sum(1 for t in bt_trades if t["yes"]) / n
        avg_mfe = mean([t["mfe"] for t in bt_trades])
        avg_mae = mean([t["mae"] for t in bt_trades])
        avg_ret120 = mean([t["ret120"] for t in bt_trades])
        total_ret = sum(t["ret120"] for t in bt_trades)
        
        print(f"{cond_name:<50} | {n:>6} | {hit_rate*100:>5.1f}% | {avg_mfe:>6.2f} | {avg_mae:>6.2f} | {avg_ret120:>9.2f} | {total_ret:>9.2f}")

if __name__ == "__main__":
    main()
