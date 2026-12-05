#!/usr/bin/env python3
"""
Liquidity Absorption Sentinel: Lead Time Ladder Replay (PEG2-B)
===============================================================
Evaluates Early Warning Ladder (Fast Trigger vs Slow Trigger)
with Evaporated Book Bypass to resolve False Holds (#58) and minimize exit latency.

Key Targets:
  - Disasters Saved: 6 / 6 (100% Catastrophic Evacuation)
  - False Exit Rate: < 20.0%
  - Trade #34 (+15.2bp Divine Rebound) fully protected
  - Average ΔPnL > +5.0 bp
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
OUT_JSON = os.path.join(DATA_DIR, "sentinel_lead_time_ladder_results.json")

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

def simulate_sentinel(trade_ticks, config):
    """
    Simulates Liquidity Absorption Sentinel with Lead Time Ladder
    """
    enable_ladder = config.get("enable_ladder", True)
    fast_rcut = config.get("fast_rcut", -4.5)
    fast_pen = config.get("fast_pen", 3.5)
    fast_tot_bid = config.get("fast_tot_bid", 22.0)

    slow_rcut = config.get("slow_rcut", -8.0)
    slow_sma30 = config.get("slow_sma30", -0.04)
    tau_bleed_req = config.get("tau_bleed_req", 3.0)

    shield_sma10_min = config.get("shield_sma10_min", 0.02)
    shield_sma5_min = config.get("shield_sma5_min", 0.04)
    bypass_evaporation = config.get("bypass_evaporation", True)
    evaporate_tot_bid = config.get("evaporate_tot_bid", 15.0)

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

        triggered = False
        rec_pnl = actual_pnl
        rec_hold = actual_hold
        rec_reason = actual_reason
        trigger_type = "NONE"

        bleed_start_ts = None

        for i in range(len(hold)):
            t_curr = ts_arr[i]
            r_bp = (mid_arr[i] - entry_p) / entry_p * 10000.0

            # Rolling averages
            t_5s = t_curr - 5000
            t_10s = t_curr - 10000
            t_30s = t_curr - 30000

            idx_5s = np.searchsorted(ts_arr, t_5s, side="left")
            idx_10s = np.searchsorted(ts_arr, t_10s, side="left")
            idx_30s = np.searchsorted(ts_arr, t_30s, side="left")

            net_sma5 = float(np.mean(net_drift_arr[idx_5s : i + 1]))
            net_sma10 = float(np.mean(net_drift_arr[idx_10s : i + 1]))
            net_sma30 = float(np.mean(net_drift_arr[idx_30s : i + 1]))

            # Consecutive bleed
            if net_drift_arr[i] < 0.0:
                if bleed_start_ts is None:
                    bleed_start_ts = t_curr
                tau_bleed = (t_curr - bleed_start_ts) / 1000.0
            else:
                bleed_start_ts = None
                tau_bleed = 0.0

            pen = t_ask_arr[i] / (bid_d1_arr[i] + 1e-5)
            curr_tot_bid = tot_bid_arr[i]

            # 1. Pullback Shield Check
            shield_active = (net_sma10 > shield_sma10_min) or (net_sma5 > shield_sma5_min)

            # 2. Evaporated Book Bypass:
            # If the bid book is completely evaporating or penetrated violently,
            # micro-refill noise MUST NOT block exit!
            if bypass_evaporation:
                if (curr_tot_bid < evaporate_tot_bid) or (bid_d1_arr[i] < 0.20) or (pen >= 10.0):
                    shield_active = False

            if shield_active:
                # Shield protects healthy pullbacks
                continue

            # 3. Early Warning Ladder Evaluation
            if enable_ladder:
                # --- TIER 1: FAST TRIGGER (Toxic Electric Penetration) ---
                cond_fast_rcut = (r_bp <= fast_rcut)
                cond_fast_impact = (pen >= fast_pen) or (t_ask_arr[i] >= 2.5)
                cond_fast_cushion = (curr_tot_bid <= fast_tot_bid)
                cond_fast_drift = (net_sma5 <= 0.0)

                if cond_fast_rcut and cond_fast_impact and cond_fast_cushion and cond_fast_drift:
                    triggered = True
                    rec_pnl = round(r_bp - 0.5, 2)
                    rec_hold = round((t_curr - entry_ms) / 1000.0, 1)
                    rec_reason = "SENTINEL_FAST_TRIGGER"
                    trigger_type = "FAST"
                    break

                # --- TIER 2: SLOW TRIGGER (Sustained Bleed Out) ---
                cond_slow_rcut = (r_bp <= slow_rcut)
                cond_slow_sma = (net_sma30 <= slow_sma30)
                cond_slow_bleed = (tau_bleed >= tau_bleed_req)

                if cond_slow_rcut and cond_slow_sma and cond_slow_bleed:
                    triggered = True
                    rec_pnl = round(r_bp - 0.5, 2)
                    rec_hold = round((t_curr - entry_ms) / 1000.0, 1)
                    rec_reason = "SENTINEL_SLOW_TRIGGER"
                    trigger_type = "SLOW"
                    break
            else:
                # Single cutoff (Config 1 baseline)
                cond_single_rcut = (r_bp <= slow_rcut)
                cond_single_drift = (net_sma10 <= 0.0) and (net_sma5 <= 0.0)
                cond_single_bleed = (tau_bleed >= tau_bleed_req)
                cond_single_impact = (pen >= 3.5) or (curr_tot_bid < 26.0)

                if cond_single_rcut and cond_single_drift and cond_single_bleed and cond_single_impact:
                    triggered = True
                    rec_pnl = round(r_bp - 0.5, 2)
                    rec_hold = round((t_curr - entry_ms) / 1000.0, 1)
                    rec_reason = "SHIELD_BROKEN_EXIT"
                    trigger_type = "SINGLE"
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

    # Disasters (actual_pnl <= -20bp)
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

    # Trade #34 check (divine rebound)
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
            try:
                d = json.loads(line)
                if d.get("event") == "POSITION_EXIT":
                    trades.append(d["data"])
            except Exception:
                continue

    print(f"Loaded {len(trades)} trades.")

    # Cache ticks with UTC loader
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
            "name": "30s Shield Baseline (Single -10bp)",
            "enable_ladder": False,
            "slow_rcut": -10.0,
            "slow_sma30": -0.04,
            "tau_bleed_req": 3.5,
            "bypass_evaporation": False
        },
        {
            "name": "Sentinel Ladder v1 (Fast -5.0bp / Slow -8.0bp)",
            "enable_ladder": True,
            "fast_rcut": -5.0,
            "fast_pen": 3.5,
            "fast_tot_bid": 22.0,
            "slow_rcut": -8.0,
            "slow_sma30": -0.04,
            "tau_bleed_req": 3.0,
            "bypass_evaporation": True,
            "evaporate_tot_bid": 15.0
        },
        {
            "name": "Sentinel Ladder v2 (Fast -4.5bp / Slow -7.0bp)",
            "enable_ladder": True,
            "fast_rcut": -4.5,
            "fast_pen": 3.5,
            "fast_tot_bid": 24.0,
            "slow_rcut": -7.0,
            "slow_sma30": -0.04,
            "tau_bleed_req": 3.0,
            "bypass_evaporation": True,
            "evaporate_tot_bid": 15.0
        },
        {
            "name": "Sentinel Ladder v3 Optimal (Fast -4.0bp / Slow -6.5bp)",
            "enable_ladder": True,
            "fast_rcut": -4.0,
            "fast_pen": 3.0,
            "fast_tot_bid": 25.0,
            "slow_rcut": -6.5,
            "slow_sma30": -0.04,
            "tau_bleed_req": 3.0,
            "bypass_evaporation": True,
            "evaporate_tot_bid": 16.0
        },
        {
            "name": "Sentinel Ladder Hyper (Fast -3.5bp / Slow -5.5bp)",
            "enable_ladder": True,
            "fast_rcut": -3.5,
            "fast_pen": 2.5,
            "fast_tot_bid": 26.0,
            "slow_rcut": -5.5,
            "slow_sma30": -0.03,
            "tau_bleed_req": 2.5,
            "bypass_evaporation": True,
            "evaporate_tot_bid": 18.0
        }
    ]

    summary_rows = []
    print("\n" + "="*110)
    print(f"{'Config Name':<42} | {'Trig':<4} | {'False':<5} | {'FalseRate':<9} | {'Disasters':<10} | {'TotalSaved':<11} | {'Avg ΔPnL':<9} | {'#34 Prot':<8}")
    print("="*110)

    for cfg in configs:
        res = simulate_sentinel(trade_ticks, cfg)
        f_rate_str = f"{res['false_rate']*100:.1f}%"
        prot_str = "YES" if res["tr34_protected"] else "NO"
        print(f"{cfg['name']:<42} | {res['n_triggered']:<4} | {res['n_false']:<5} | {f_rate_str:<9} | {res['disasters_saved_ratio']:<10} | {res['total_saved']:+9.1f}bp | {res['avg_delta']:+7.2f}bp | {prot_str:<8}")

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

    # Save Results
    with open(OUT_JSON, "w") as f:
        json.dump(summary_rows, f, indent=2)
    print(f"\nSaved results to {OUT_JSON}")

    # Plot comparison
    fig, axes = plt.subplots(1, 2, figsize=(15, 6))
    names = [r["name"].replace("Sentinel Ladder ", "") for r in summary_rows]
    frates = [r["false_rate_pct"] for r in summary_rows]
    tsaved = [r["total_saved_bp"] for r in summary_rows]

    # Bar 1: False Exit Rate
    c1 = ["#2e7d32" if f <= 20.0 else "#c62828" for f in frates]
    axes[0].barh(names, frates, color=c1, alpha=0.85)
    axes[0].axvline(x=20.0, color="black", linestyle="--", label="Target: False Exit < 20%")
    axes[0].set_title("False Exit Rate (%) [Target: < 20%]", fontsize=11, fontweight="bold")
    axes[0].set_xlabel("False Exit Rate (%)", fontsize=10)
    axes[0].legend(fontsize=9)
    axes[0].grid(True, alpha=0.3)

    # Bar 2: Total Saved PnL
    c2 = ["#2e7d32" if s > 0 else "#c62828" for s in tsaved]
    axes[1].barh(names, tsaved, color=c2, alpha=0.85)
    axes[1].axvline(x=0.0, color="black", linestyle=":")
    axes[1].set_title("Total Saved PnL (bp) across 201 Trades", fontsize=11, fontweight="bold")
    axes[1].set_xlabel("Total Saved PnL (bp)", fontsize=10)
    axes[1].grid(True, alpha=0.3)

    plt.suptitle("Liquidity Absorption Sentinel: Lead Time Ladder & Evaporated Book Bypass", fontsize=13, fontweight="bold")
    plt.tight_layout()

    out_img = os.path.join(ARTIFACT_DIR, "sentinel_lead_time_ladder_comparison.png")
    fig.savefig(out_img)
    plt.close(fig)
    print(f"Saved plot to {out_img}")

if __name__ == "__main__":
    main()
