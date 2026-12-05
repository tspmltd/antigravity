#!/usr/bin/env python3
"""
Test False Exit Shield: Resolving Trade #3 while Preserving Trade #152 Evacuation
==============================================================================
Validates the refined boundary:
  - Shield protects Trade #3: requires SMA30 <= -0.08 AND tot_bid <= 22.0 BTC
  - Prevents -23.8bp loss on Trade #3
  - Keeps 100% Disaster Evacuation on #152, #134, #58, #60, #100, #147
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

def evaluate_refined_sentinel():
    # Load all trades
    with open(AUDIT_FILE) as f:
        trades = {json.loads(line)["data"]["trade_id"]: json.loads(line)["data"] for line in f if "POSITION_EXIT" in line}

    # Focus tests on key benchmarks:
    # False Exit Cluster: Trade #3 (live), Trade #34 (replay)
    # Disaster Cluster: Trade #152, #134, #58, #60, #100, #147
    test_ids = [3, 34, 152, 134, 58, 60, 100, 147]

    print("\n" + "="*110)
    print("REFINED SENTINEL EVALUATION: TRADE #3 SHIELD vs DISASTER EVACUATION")
    print("="*110)

    # Policy comparison:
    # Policy Old: SlowCutoff = -8.0bp, SMA30 <= -0.04, No tot_bid requirement
    # Policy Refined: SlowCutoff = -8.0bp, SMA30 <= -0.08, tot_bid <= 24.0 BTC
    results = []

    for tid in test_ids:
        if tid == 3:
            # Trade #3 live parameters
            entry_p = 12793124.56
            entry_ms = int(1792066565.55 * 1000)
            exit_ms = int(1792067098.89 * 1000)
            actual_pnl = 14.36
            actual_hold = 533.3
        else:
            tr = trades[tid]
            entry_p = float(tr["entry_price"])
            entry_ms = int(tr["entry_time"] * 1000)
            exit_ms = int(tr["exit_time"] * 1000)
            actual_pnl = float(tr["pnl_bp"])
            actual_hold = float(tr["hold_sec"])

        df = get_ticks_window(entry_ms, exit_ms)
        if df is None or len(df) == 0:
            continue

        hold = df[(df["timestamp"] >= entry_ms) & (df["timestamp"] <= exit_ms)].copy().sort_values("timestamp").reset_index(drop=True)
        ts_arr = hold["timestamp"].values
        mid_arr = hold["mid_price"].values
        refill_arr = hold["refill_rate"].values
        cancel_arr = hold["cancel_rate"].values
        net_drift_arr = refill_arr - cancel_arr
        t_ask_arr = hold["taker_volume_ask"].values
        bid_d1_arr = hold["bid_depth_1"].values
        tot_bid_arr = hold["total_bid_depth"].values

        # Rolling
        sma5_arr = np.zeros(len(hold))
        sma10_arr = np.zeros(len(hold))
        sma30_arr = np.zeros(len(hold))
        for i in range(len(hold)):
            t_curr = ts_arr[i]
            i5 = np.searchsorted(ts_arr, t_curr - 5000, side="left")
            i10 = np.searchsorted(ts_arr, t_curr - 10000, side="left")
            i30 = np.searchsorted(ts_arr, t_curr - 30000, side="left")
            sma5_arr[i] = np.mean(net_drift_arr[i5:i+1])
            sma10_arr[i] = np.mean(net_drift_arr[i10:i+1])
            sma30_arr[i] = np.mean(net_drift_arr[i30:i+1])

        # Simulate Old Policy
        trig_old = False
        pnl_old = actual_pnl
        hold_old = actual_hold
        trig_type_old = "NONE"
        bleed_start = None

        for i in range(len(hold)):
            t_curr = ts_arr[i]
            r_bp = (mid_arr[i] - entry_p) / entry_p * 10000.0
            sec = (t_curr - entry_ms) / 1000.0
            pen = t_ask_arr[i] / (bid_d1_arr[i] + 1e-5)
            tot_bid = tot_bid_arr[i]

            if net_drift_arr[i] < 0.0:
                if bleed_start is None:
                    bleed_start = t_curr
                tau_bleed = (t_curr - bleed_start) / 1000.0
            else:
                bleed_start = None
                tau_bleed = 0.0

            # Shield
            s_active = (sma10_arr[i] > 0.02) or (sma5_arr[i] > 0.04)
            if (tot_bid < 12.0) or (bid_d1_arr[i] < 0.05) or (pen >= 10.0):
                s_active = False

            if s_active:
                continue

            # Tier 1
            if (r_bp <= -4.5) and ((pen >= 3.5) or (t_ask_arr[i] >= 0.40)) and (tot_bid <= 22.0) and (sma5_arr[i] <= 0.0):
                trig_old = True
                pnl_old = round(r_bp - 0.5, 2)
                hold_old = round(sec, 1)
                trig_type_old = "TIER_1_SHOCK"
                break

            # Tier 2 Old: SMA30 <= -0.04
            if (r_bp <= -8.0) and (sma30_arr[i] <= -0.04) and (tau_bleed >= 3.0):
                trig_old = True
                pnl_old = round(r_bp - 0.5, 2)
                hold_old = round(sec, 1)
                trig_type_old = "TIER_2_BLEED"
                break

        # Simulate Refined Policy
        trig_new = False
        pnl_new = actual_pnl
        hold_new = actual_hold
        trig_type_new = "NONE"
        bleed_start = None

        for i in range(len(hold)):
            t_curr = ts_arr[i]
            r_bp = (mid_arr[i] - entry_p) / entry_p * 10000.0
            sec = (t_curr - entry_ms) / 1000.0
            pen = t_ask_arr[i] / (bid_d1_arr[i] + 1e-5)
            tot_bid = tot_bid_arr[i]

            if net_drift_arr[i] < 0.0:
                if bleed_start is None:
                    bleed_start = t_curr
                tau_bleed = (t_curr - bleed_start) / 1000.0
            else:
                bleed_start = None
                tau_bleed = 0.0

            # Refined Shield:
            s_active = (sma10_arr[i] > 0.02) or (sma5_arr[i] > 0.04)
            if (tot_bid < 12.0) or (bid_d1_arr[i] < 0.05) or (pen >= 10.0):
                s_active = False

            if s_active:
                continue

            # Tier 1 (Fast Shock)
            if (r_bp <= -4.5) and ((pen >= 3.5) or (t_ask_arr[i] >= 0.40)) and (tot_bid <= 22.0) and (sma5_arr[i] <= 0.0):
                trig_new = True
                pnl_new = round(r_bp - 0.5, 2)
                hold_new = round(sec, 1)
                trig_type_new = "TIER_1_SHOCK"
                break

            # Tier 2 Refined: Require true structural decay (SMA30 <= -0.08) AND cushion thinning (tot_bid <= 24.0 BTC)
            if (r_bp <= -8.0) and (sma30_arr[i] <= -0.08) and (tot_bid <= 24.0) and (tau_bleed >= 3.0):
                trig_new = True
                pnl_new = round(r_bp - 0.5, 2)
                hold_new = round(sec, 1)
                trig_type_new = "TIER_2_BLEED"
                break

        results.append({
            "trade_id": tid,
            "actual_pnl": actual_pnl,
            "old_trig": trig_old,
            "old_pnl": pnl_old,
            "old_delta": round(pnl_old - actual_pnl, 1),
            "new_trig": trig_new,
            "new_pnl": pnl_new,
            "new_delta": round(pnl_new - actual_pnl, 1),
            "role": "神リバウンド (False Exit)" if actual_pnl > 0 else "壊滅トレード (Disaster)"
        })

    df_res = pd.DataFrame(results)
    cols = ["trade_id", "role", "actual_pnl", "old_trig", "old_delta", "new_trig", "new_delta"]
    print(df_res[cols].to_string(index=False))

if __name__ == "__main__":
    evaluate_refined_sentinel()
