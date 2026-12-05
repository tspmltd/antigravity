#!/usr/bin/env python3
"""
Sentinel Precision Ladder Backtest (Full 202 Trades)
====================================================
Evaluates the discovered physical boundary:
  1. Pullback Shield (Divine Rebound Protection):
     Active IF (SMA10 >= +0.08 AND SMA30 >= +0.05 AND tot_bid >= 20.0 BTC)
  2. Terminal Collapse Ladder:
     - Tier 1: Evaporation / Penetration (tot_bid < 15.0 OR (Drawdown <= -4.5bp AND Pen >= 15.0))
     - Tier 2: Speed Drop (Drawdown <= -5.0bp AND sec <= 60s AND SMA5 < 0.05)
     - Tier 3: Sustained Bleed (Drawdown <= -7.5bp AND SMA30 <= 0.00)

Metrics:
  - Disasters Saved (Target: 6/6)
  - False Exit Rate (Target: < 20.0%)
  - Trade #34 Protected (Target: True)
  - Total Saved PnL (Target: > 0)
  - Average ΔPnL (Target: > +5.0 bp)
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

BASE_DIR = "/home/azureuser/antigravity"
DATA_DIR = os.path.join(BASE_DIR, "data", "mm_research")
AUDIT_FILE = os.path.join(DATA_DIR, "paper_audit_peg2.jsonl")
MICRO_DIR = os.path.join(BASE_DIR, "data", "parquet", "orderbook_micro")
ARTIFACT_DIR = "/home/azureuser/.gemini/antigravity-cli/brain/68fa5b15-3a34-44b5-a222-1f8ec5f39d64"
OUT_JSON = os.path.join(DATA_DIR, "sentinel_precision_ladder_results.json")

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

def simulate_precision_sentinel(trade_ticks, config):
    shield_sma10 = config.get("shield_sma10", 0.08)
    shield_sma30 = config.get("shield_sma30", 0.05)
    shield_cushion = config.get("shield_cushion", 20.0)

    tier1_evap_bid = config.get("tier1_evap_bid", 15.0)
    tier1_rcut = config.get("tier1_rcut", -4.5)
    tier1_pen = config.get("tier1_pen", 15.0)

    tier2_rcut = config.get("tier2_rcut", -5.0)
    tier2_max_sec = config.get("tier2_max_sec", 60.0)
    tier2_max_sma5 = config.get("tier2_max_sma5", 0.05)

    tier3_rcut = config.get("tier3_rcut", -7.5)
    tier3_max_sma30 = config.get("tier3_max_sma30", 0.00)

    results = []

    for tr, df_ticks in trade_ticks:
        t_id = tr.get("trade_id")
        actual_pnl = float(tr["pnl_bp"])
        actual_hold = float(tr["hold_sec"])
        actual_reason = tr.get("exit_reason", "UNKNOWN")
        entry_p = float(tr["entry_price"])
        entry_ms = int(tr["entry_time"] * 1000)
        exit_ms = int(tr["exit_time"] * 1000)

        if df_ticks is None or len(df_ticks) < 2:
            results.append({
                "trade_id": t_id, "actual_pnl": actual_pnl, "rec_pnl": actual_pnl,
                "delta": 0.0, "triggered": False, "reason": actual_reason,
                "actual_hold": actual_hold, "rec_hold": actual_hold, "exit_trigger": "NONE"
            })
            continue

        hold = df_ticks[(df_ticks["timestamp"] >= entry_ms) & (df_ticks["timestamp"] <= exit_ms)].copy()
        if len(hold) == 0:
            hold = df_ticks[df_ticks["timestamp"] >= entry_ms].head(5)

        hold = hold.sort_values("timestamp").reset_index(drop=True)
        ts_arr = hold["timestamp"].values
        mid_arr = hold["mid_price"].values
        refill_arr = hold["refill_rate"].values
        cancel_arr = hold["cancel_rate"].values
        net_drift_arr = refill_arr - cancel_arr
        t_ask_arr = hold["taker_volume_ask"].values
        bid_d1_arr = hold["bid_depth_1"].values
        tot_bid_arr = hold["total_bid_depth"].values

        # Precompute rolling averages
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

        triggered = False
        rec_pnl = actual_pnl
        rec_hold = actual_hold
        rec_reason = actual_reason
        trigger_type = "NONE"

        for i in range(len(hold)):
            t_curr = ts_arr[i]
            sec = (t_curr - entry_ms) / 1000.0
            r_bp = (mid_arr[i] - entry_p) / entry_p * 10000.0
            tot_bid = tot_bid_arr[i]
            pen = t_ask_arr[i] / (bid_d1_arr[i] + 1e-5)

            # 1. Pullback Shield Check
            is_shield_active = (
                (sma10_arr[i] >= shield_sma10) and
                (sma30_arr[i] >= shield_sma30) and
                (tot_bid >= shield_cushion)
            )

            if is_shield_active:
                # Divine Rebound Protected
                continue

            # 2. Ladder Triggers
            # Tier 1: Evaporation / Penetration Shock
            cond_t1_evap = (tot_bid < tier1_evap_bid) and (r_bp <= -2.0)
            cond_t1_pen = (r_bp <= tier1_rcut) and (pen >= tier1_pen)
            if cond_t1_evap or cond_t1_pen:
                triggered = True
                rec_pnl = round(r_bp - 0.5, 2)
                rec_hold = round(sec, 1)
                rec_reason = "SENTINEL_T1_SHOCK"
                trigger_type = "T1_SHOCK"
                break

            # Tier 2: Speed Drop (0-60s)
            cond_t2 = (r_bp <= tier2_rcut) and (sec <= tier2_max_sec) and (sma5_arr[i] < tier2_max_sma5)
            if cond_t2:
                triggered = True
                rec_pnl = round(r_bp - 0.5, 2)
                rec_hold = round(sec, 1)
                rec_reason = "SENTINEL_T2_SPEED_DROP"
                trigger_type = "T2_SPEED"
                break

            # Tier 3: Sustained Bleed
            cond_t3 = (r_bp <= tier3_rcut) and (sma30_arr[i] <= tier3_max_sma30)
            if cond_t3:
                triggered = True
                rec_pnl = round(r_bp - 0.5, 2)
                rec_hold = round(sec, 1)
                rec_reason = "SENTINEL_T3_SUSTAINED_BLEED"
                trigger_type = "T3_BLEED"
                break

        results.append({
            "trade_id": t_id, "actual_pnl": actual_pnl, "rec_pnl": rec_pnl,
            "delta": rec_pnl - actual_pnl, "triggered": triggered, "reason": rec_reason,
            "actual_hold": actual_hold, "rec_hold": rec_hold, "exit_trigger": trigger_type
        })

    df_res = pd.DataFrame(results)
    n_trig = df_res["triggered"].sum()
    n_false = (df_res["triggered"] & (df_res["actual_pnl"] > 0.0)).sum()
    false_rate = n_false / n_trig if n_trig > 0 else 0.0
    tot_saved = df_res["delta"].sum()
    avg_delta = df_res["delta"].mean()

    disasters = df_res[df_res["actual_pnl"] <= -20.0]
    n_disasters_saved = disasters["triggered"].sum()
    disaster_details = []
    for _, d_row in disasters.iterrows():
        disaster_details.append({
            "trade_id": int(d_row["trade_id"]),
            "actual_pnl": float(d_row["actual_pnl"]),
            "rec_pnl": float(d_row["rec_pnl"]),
            "delta": float(d_row["delta"]),
            "triggered": bool(d_row["triggered"]),
            "rec_hold": float(d_row["rec_hold"]),
            "trigger_type": d_row["exit_trigger"]
        })

    tr34 = df_res[df_res["trade_id"] == 34]
    tr34_protected = bool(len(tr34) > 0 and not tr34.iloc[0]["triggered"])

    return {
        "df": df_res,
        "n_triggered": int(n_trig),
        "n_false": int(n_false),
        "false_rate": float(false_rate),
        "total_saved": float(tot_saved),
        "avg_delta": float(avg_delta),
        "disasters_saved_ratio": f"{n_disasters_saved}/{len(disasters)}",
        "n_disasters_saved": int(n_disasters_saved),
        "disasters_total": len(disasters),
        "disaster_details": disaster_details,
        "tr34_protected": tr34_protected
    }

def main():
    print(f"Loading trades from {AUDIT_FILE}...")
    trades = []
    with open(AUDIT_FILE) as f:
        for line in f:
            if "POSITION_EXIT" in line:
                trades.append(json.loads(line)["data"])

    print(f"Loaded {len(trades)} trades.")

    # Cache ticks
    trade_ticks = []
    print("Caching ticks with UTC partition loader...")
    for idx, tr in enumerate(trades):
        entry_ms = int(tr["entry_time"] * 1000)
        exit_ms = int(tr["exit_time"] * 1000)
        df_ticks = get_ticks_window(entry_ms, exit_ms)
        trade_ticks.append((tr, df_ticks))
        if (idx + 1) % 50 == 0:
            print(f"  Processed {idx + 1}/{len(trades)} trades...", flush=True)

    print(f"Completed caching {len(trade_ticks)} trade ticks.", flush=True)

    configs = [
        {
            "name": "Sentinel Precision v1 (T1: 15BTC/15x, T2: -5.0bp/60s, T3: -7.5bp)",
            "shield_sma10": 0.08, "shield_sma30": 0.05, "shield_cushion": 20.0,
            "tier1_evap_bid": 15.0, "tier1_rcut": -4.5, "tier1_pen": 15.0,
            "tier2_rcut": -5.0, "tier2_max_sec": 60.0, "tier2_max_sma5": 0.05,
            "tier3_rcut": -7.5, "tier3_max_sma30": 0.00
        },
        {
            "name": "Sentinel Precision v2 (T1: 18BTC/10x, T2: -4.5bp/60s, T3: -7.0bp)",
            "shield_sma10": 0.07, "shield_sma30": 0.04, "shield_cushion": 20.0,
            "tier1_evap_bid": 18.0, "tier1_rcut": -4.5, "tier1_pen": 10.0,
            "tier2_rcut": -4.5, "tier2_max_sec": 60.0, "tier2_max_sma5": 0.05,
            "tier3_rcut": -7.0, "tier3_max_sma30": 0.02
        },
        {
            "name": "Sentinel Precision v3 (T1: 20BTC/8x, T2: -4.0bp/90s, T3: -6.5bp)",
            "shield_sma10": 0.06, "shield_sma30": 0.04, "shield_cushion": 22.0,
            "tier1_evap_bid": 20.0, "tier1_rcut": -4.0, "tier1_pen": 8.0,
            "tier2_rcut": -4.0, "tier2_max_sec": 90.0, "tier2_max_sma5": 0.04,
            "tier3_rcut": -6.5, "tier3_max_sma30": 0.03
        },
        {
            "name": "Sentinel Precision v4 Strict Defense (T1: 20BTC, T2: -3.5bp/120s, T3: -6.0bp)",
            "shield_sma10": 0.05, "shield_sma30": 0.03, "shield_cushion": 22.0,
            "tier1_evap_bid": 20.0, "tier1_rcut": -3.5, "tier1_pen": 6.0,
            "tier2_rcut": -3.5, "tier2_max_sec": 120.0, "tier2_max_sma5": 0.03,
            "tier3_rcut": -6.0, "tier3_max_sma30": 0.03
        }
    ]

    summary_rows = []
    print("\n" + "="*115)
    print(f"{'Config Name':<46} | {'Trig':<4} | {'False':<5} | {'FalseRate':<9} | {'Disasters':<10} | {'TotalSaved':<11} | {'Avg ΔPnL':<9} | {'#34 Prot':<8}")
    print("="*115)

    for cfg in configs:
        res = simulate_precision_sentinel(trade_ticks, cfg)
        f_rate_str = f"{res['false_rate']*100:.1f}%"
        prot_str = "YES" if res["tr34_protected"] else "NO"
        print(f"{cfg['name']:<46} | {res['n_triggered']:<4} | {res['n_false']:<5} | {f_rate_str:<9} | {res['disasters_saved_ratio']:<10} | {res['total_saved']:+9.1f}bp | {res['avg_delta']:+7.2f}bp | {prot_str:<8}")

        summary_rows.append({
            "name": cfg["name"],
            "triggered": res["n_triggered"],
            "false_exits": res["n_false"],
            "false_rate_pct": round(res["false_rate"] * 100, 1),
            "disasters_saved": res["disasters_saved_ratio"],
            "n_disasters_saved": res["n_disasters_saved"],
            "total_saved_bp": round(res["total_saved"], 1),
            "avg_delta_pnl_bp": round(res["avg_delta"], 2),
            "tr34_protected": res["tr34_protected"],
            "disaster_details": res["disaster_details"]
        })

    with open(OUT_JSON, "w") as f:
        json.dump(summary_rows, f, indent=2)
    print(f"\nSaved results to {OUT_JSON}")

if __name__ == "__main__":
    main()
