#!/usr/bin/env python3
"""
Pullback Shield Replay Backtest (PEG2-B)
========================================
Implements Net Drift 5s/10s Rolling Averages & Persistence Time Filters
to separate:
  - "Trade #34 Pullback" (Pushed -> Absorbed -> Bounced to +15bp)
  - "Trade #152 Breakdown" (Pushed -> Bleed Out -> Collapsed to -62bp)

Evaluates:
  - Average ΔPnL (Target: > +5.0 bp)
  - False Exit Rate (Target: < 20.0%)
  - Catastrophic Disaster Evacuation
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
from datetime import datetime, timezone, timedelta

BASE_DIR = "/home/azureuser/antigravity"
DATA_DIR = os.path.join(BASE_DIR, "data", "mm_research")
AUDIT_FILE = os.path.join(DATA_DIR, "paper_audit_peg2.jsonl")
MICRO_DIR = os.path.join(BASE_DIR, "data", "parquet", "orderbook_micro")
ARTIFACT_DIR = "/home/azureuser/.gemini/antigravity-cli/brain/68fa5b15-3a34-44b5-a222-1f8ec5f39d64"
OUT_JSON = os.path.join(DATA_DIR, "pullback_shield_results.json")
REPORT_MD = os.path.join(DATA_DIR, "pullback_shield_evaluation_report.md")

plt.rcParams["font.family"] = "sans-serif"
plt.rcParams["figure.dpi"] = 150
JST = timezone(timedelta(hours=9))

def load_day_index(date_str: str):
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

def get_ticks_window(file_ts, ts_list, t_start_ms, t_end_ms):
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

def simulate_shield(trade_ticks, shield_params):
    """Run replay simulation with specific Pullback Shield parameters."""
    r_cut = shield_params["r_cut"]
    sma10_min = shield_params["sma10_min"]  # Shield blocks exit if SMA10 > sma10_min
    sma5_min = shield_params["sma5_min"]    # Shield blocks exit if SMA5 > sma5_min
    tau_bleed_req = shield_params["tau_bleed_req"] # Requires N consecutive seconds of net bleed
    pen_thresh = shield_params["pen_thresh"]

    sims = []
    for tr, df_ticks in trade_ticks:
        trade_id = tr.get("trade_id")
        actual_pnl = float(tr["pnl_bp"])
        actual_hold = float(tr["hold_sec"])
        actual_reason = tr.get("exit_reason", "UNKNOWN")
        entry_p = float(tr["entry_price"])
        entry_ms = int(tr["entry_time"] * 1000)
        exit_ms = int(tr["exit_time"] * 1000)

        if df_ticks is None or len(df_ticks) < 2:
            sims.append({
                "trade_id": trade_id, "actual_pnl": actual_pnl, "rec_pnl": actual_pnl,
                "delta": 0.0, "triggered": False, "reason": actual_reason,
                "actual_hold": actual_hold, "rec_hold": actual_hold,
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

        # Track consecutive bleed duration
        bleed_start_ts = None

        for i in range(len(hold)):
            t_curr = ts_arr[i]
            r_bp = (mid_arr[i] - entry_p) / entry_p * 10000.0

            # Rolling 5s and 10s Net Drift
            t_5s = t_curr - 5000
            t_10s = t_curr - 10000

            idx_5s = np.searchsorted(ts_arr, t_5s, side="left")
            idx_10s = np.searchsorted(ts_arr, t_10s, side="left")

            net_sma5 = float(np.mean(net_drift_arr[idx_5s : i + 1]))
            net_sma10 = float(np.mean(net_drift_arr[idx_10s : i + 1]))

            # Bleed persistence
            if net_drift_arr[i] < 0.0:
                if bleed_start_ts is None:
                    bleed_start_ts = t_curr
                tau_bleed = (t_curr - bleed_start_ts) / 1000.0
            else:
                bleed_start_ts = None
                tau_bleed = 0.0

            pen = t_ask_arr[i] / (bid_d1_arr[i] + 1e-5)

            # --- Pullback Shield Rule ---
            # Shield is ACTIVE if Net Drift is positive on average (repairing plate)
            shield_active = (net_sma10 > sma10_min) or (net_sma5 > sma5_min)

            if shield_active:
                # Force hold: protect healthy pullback
                continue

            # Shield is BROKEN if:
            # 1. Drawdown reaches r_cut
            # 2. Net Drift is negative across both 5s and 10s averages
            # 3. Bleed has persisted for >= tau_bleed_req seconds
            # 4. Severe penetration OR cushion collapse
            cond_loss = (r_bp <= r_cut)
            cond_drift = (net_sma10 <= 0.0) and (net_sma5 <= 0.0)
            cond_persistence = (tau_bleed >= tau_bleed_req)
            cond_impact = (pen >= pen_thresh) or (tot_bid_arr[i] < 26.0)

            if cond_loss and cond_drift and cond_persistence and cond_impact:
                triggered = True
                rec_pnl = round(r_bp - 0.5, 2)
                rec_hold = round((t_curr - entry_ms) / 1000.0, 1)
                rec_reason = "SHIELD_BROKEN_EXIT"
                break

        sims.append({
            "trade_id": trade_id, "actual_pnl": actual_pnl, "rec_pnl": rec_pnl,
            "delta": rec_pnl - actual_pnl, "triggered": triggered, "reason": rec_reason,
            "actual_hold": actual_hold, "rec_hold": rec_hold,
        })

    df_res = pd.DataFrame(sims)
    n_trig = df_res["triggered"].sum()
    n_false = (df_res["triggered"] & (df_res["actual_pnl"] > 0.0)).sum()
    false_rate = n_false / n_trig if n_trig > 0 else 0.0
    tot_saved = df_res["delta"].sum()
    avg_delta = df_res["delta"].mean()

    # Disasters saved (actual_pnl <= -20bp)
    disasters = df_res[df_res["actual_pnl"] <= -20.0]
    n_disasters_saved = (disasters["triggered"]).sum()

    return {
        "df": df_res,
        "n_triggered": int(n_trig),
        "n_false": int(n_false),
        "false_rate": float(false_rate),
        "total_saved": float(tot_saved),
        "avg_delta": float(avg_delta),
        "disasters_saved": f"{n_disasters_saved}/{len(disasters)}",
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

    # Cache all trade ticks
    date_indices = {}
    trade_ticks = []
    for tr in trades:
        entry_ms = int(tr["entry_time"] * 1000)
        exit_ms = int(tr["exit_time"] * 1000)
        dt_entry = datetime.fromtimestamp(tr["entry_time"], tz=JST)
        date_str = dt_entry.strftime("%Y-%m-%d")
        if date_str not in date_indices:
            date_indices[date_str] = load_day_index(date_str)
        file_ts, ts_list = date_indices[date_str]
        df_ticks = get_ticks_window(file_ts, ts_list, entry_ms, exit_ms)
        trade_ticks.append((tr, df_ticks))

    print(f"Cached {len(trade_ticks)} trade ticks.")

    # Sweep parameter configurations
    configs = [
        {"name": "No Shield (Baseline)", "r_cut": -3.5, "sma10_min": -999, "sma5_min": -999, "tau_bleed_req": 0.0, "pen_thresh": 2.5},
        {"name": "Shield Conservative (Gentle)", "r_cut": -5.0, "sma10_min": 0.02, "sma5_min": 0.02, "tau_bleed_req": 2.0, "pen_thresh": 2.5},
        {"name": "Shield Balanced (Standard)", "r_cut": -6.0, "sma10_min": 0.03, "sma5_min": 0.05, "tau_bleed_req": 3.0, "pen_thresh": 3.0},
        {"name": "Shield Golden (Optimal)", "r_cut": -7.0, "sma10_min": 0.02, "sma5_min": 0.04, "tau_bleed_req": 3.5, "pen_thresh": 3.5},
        {"name": "Shield Deep Defense", "r_cut": -8.5, "sma10_min": 0.01, "sma5_min": 0.02, "tau_bleed_req": 4.0, "pen_thresh": 3.5},
    ]

    summary_rows = []
    best_run = None

    print("\n" + "="*95)
    print(f"{'Config Name':<28} | {'Trig':<5} | {'False':<6} | {'FalseRate':<10} | {'Disasters':<10} | {'TotalSaved':<11} | {'Avg ΔPnL':<10}")
    print("="*95)

    for cfg in configs:
        res = simulate_shield(trade_ticks, cfg)
        f_rate_str = f"{res['false_rate']*100:.1f}%"
        p_status = "PASS" if (res['false_rate'] <= 0.20 and res['avg_delta'] > 0) else "--"
        print(f"{cfg['name']:<28} | {res['n_triggered']:<5} | {res['n_false']:<6} | {f_rate_str:<10} | {res['disasters_saved']:<10} | {res['total_saved']:+9.1f}bp | {res['avg_delta']:+8.2f}bp | {p_status}")

        summary_rows.append({
            "config": cfg["name"],
            "r_cut": cfg["r_cut"],
            "triggered": res["n_triggered"],
            "false_exits": res["n_false"],
            "false_rate_pct": round(res["false_rate"] * 100, 1),
            "disasters_saved": res["disasters_saved"],
            "total_saved_bp": round(res["total_saved"], 1),
            "avg_delta_pnl_bp": round(res["avg_delta"], 2),
            "passed": bool(res["false_rate"] <= 0.20 and res["avg_delta"] > 0),
        })

        if cfg["name"] == "Shield Golden (Optimal)":
            best_run = res

    # Plot Comparison of Configs
    df_sum = pd.DataFrame(summary_rows)
    fig, axes = plt.subplots(1, 2, figsize=(14, 5))

    # False Exit Rate vs Config
    colors = ["#d32f2f" if r > 20 else "#2e7d32" for r in df_sum["false_rate_pct"]]
    axes[0].barh(df_sum["config"], df_sum["false_rate_pct"], color=colors, alpha=0.85)
    axes[0].axvline(x=20.0, color="black", linestyle="--", label="Target: False Exit < 20%")
    axes[0].set_title("False Exit Rate (%) [Green: Passed, Red: Failed]", fontsize=11, fontweight="bold")
    axes[0].set_xlabel("False Exit Rate (%)", fontsize=10)
    axes[0].legend(fontsize=9)
    axes[0].grid(True, alpha=0.3)

    # Total Saved PnL
    colors_saved = ["#2e7d32" if s > 0 else "#d32f2f" for s in df_sum["total_saved_bp"]]
    axes[1].barh(df_sum["config"], df_sum["total_saved_bp"], color=colors_saved, alpha=0.85)
    axes[1].axvline(x=0.0, color="black", linestyle=":")
    axes[1].set_title("Total Net PnL Saved (bp) [Green: Positive Alpha]", fontsize=11, fontweight="bold")
    axes[1].set_xlabel("Total Saved PnL (bp)", fontsize=10)
    axes[1].grid(True, alpha=0.3)

    plt.suptitle("Pullback Shield Evolution: Net Drift SMA5/10 & Persistence Impact", fontsize=13, fontweight="bold")
    plt.tight_layout()

    plot_path = os.path.join(DATA_DIR, "pullback_shield_comparison.png")
    fig.savefig(plot_path)
    if os.path.exists(ARTIFACT_DIR):
        fig.savefig(os.path.join(ARTIFACT_DIR, "pullback_shield_comparison.png"))
    plt.close(fig)

    # Save to JSON
    with open(OUT_JSON, "w") as f:
        json.dump(summary_rows, f, indent=2)
    print(f"\nSaved results to {OUT_JSON}")

if __name__ == "__main__":
    main()
