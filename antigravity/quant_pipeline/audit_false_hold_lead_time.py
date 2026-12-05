#!/usr/bin/env python3
"""
False Hold Disaster Trade Lead Time Audit (PEG2-B)
==================================================
Investigates the 6 catastrophic disaster trades:
  - Trade #152 (-62.7 bp)
  - Trade #134 (-41.8 bp)
  - Trade #60  (-36.0 bp)
  - Trade #100 (-34.8 bp)
  - Trade #58  (-22.4 bp) [FALSE HOLD: MISSED BY 30S SHIELD]
  - Trade #147 (-21.0 bp)

Analyzes tick-by-tick micro dynamics from entry to 300s:
  - When did drawdown (r_bp) breach -5bp, -10bp, -15bp?
  - What were NetDrift (instant, SMA5, SMA10, SMA30)?
  - What were Bid Cushion (total_bid_depth, bid_depth_1)?
  - What were Penetration and Taker Ask volume?
  - Why was Trade #58 missed?
  - How can we optimize lead time (Fast Trigger vs Slow Trigger)?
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
JST = timezone(timedelta(hours=9))

def get_parquet_files_for_window(t_start_ms, t_end_ms):
    # Determine UTC dates covering the window
    dt_start = datetime.fromtimestamp(t_start_ms / 1000.0, tz=timezone.utc)
    dt_end = datetime.fromtimestamp(t_end_ms / 1000.0, tz=timezone.utc)
    
    dates = {dt_start.strftime("%Y-%m-%d"), dt_end.strftime("%Y-%m-%d")}
    all_files = []
    for d_str in dates:
        d_path = os.path.join(MICRO_DIR, f"date={d_str}")
        if os.path.exists(d_path):
            files = glob.glob(os.path.join(d_path, "*.parquet"))
            for f in files:
                m = re.search(r"part_(\d+)\.parquet", f)
                if m:
                    all_files.append((int(m.group(1)), f))
    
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

def main():
    print(f"Loading disaster trades from {AUDIT_FILE}...")
    trades = []
    with open(AUDIT_FILE) as f:
        for line in f:
            try:
                d = json.loads(line)
                if d.get("event") == "POSITION_EXIT":
                    data = d["data"]
                    if float(data["pnl_bp"]) <= -20.0:
                        trades.append(data)
            except Exception:
                continue

    trades.sort(key=lambda x: float(x["pnl_bp"]))
    print(f"Loaded {len(trades)} disaster trades (<= -20 bp).")

    trade_profiles = []

    for tr in trades:
        t_id = tr.get("trade_id")
        pnl = float(tr["pnl_bp"])
        entry_p = float(tr["entry_price"])
        entry_ms = int(tr["entry_time"] * 1000)
        exit_ms = int(tr["exit_time"] * 1000)

        # Extract ticks for entry to exit (up to 300s after entry)
        eval_end_ms = min(exit_ms, entry_ms + 300_000)
        df_ticks = get_ticks_window(entry_ms, eval_end_ms)

        if df_ticks is None or len(df_ticks) == 0:
            print(f"Trade #{t_id}: No ticks found!")
            continue

        hold = df_ticks[(df_ticks["timestamp"] >= entry_ms) & (df_ticks["timestamp"] <= eval_end_ms)].copy()
        hold = hold.sort_values("timestamp").reset_index(drop=True)
        hold["elapsed_sec"] = (hold["timestamp"] - entry_ms) / 1000.0
        hold["r_bp"] = (hold["mid_price"] - entry_p) / entry_p * 10000.0
        hold["net_drift"] = hold["refill_rate"] - hold["cancel_rate"]
        hold["penetration"] = hold["taker_volume_ask"] / (hold["bid_depth_1"] + 1e-5)

        # Rolling SMA
        ts_arr = hold["timestamp"].values
        nd_arr = hold["net_drift"].values
        sma5 = []
        sma10 = []
        sma30 = []
        for i, t in enumerate(ts_arr):
            i5 = np.searchsorted(ts_arr, t - 5000, side="left")
            i10 = np.searchsorted(ts_arr, t - 10000, side="left")
            i30 = np.searchsorted(ts_arr, t - 30000, side="left")
            sma5.append(float(np.mean(nd_arr[i5:i+1])))
            sma10.append(float(np.mean(nd_arr[i10:i+1])))
            sma30.append(float(np.mean(nd_arr[i30:i+1])))
        hold["net_drift_sma5"] = sma5
        hold["net_drift_sma10"] = sma10
        hold["net_drift_sma30"] = sma30

        trade_profiles.append({
            "trade": tr,
            "df": hold
        })

    # Detailed Audit of Each Trade
    print("\n" + "="*100)
    print("DETAILED LEAD TIME AUDIT OF 6 CATASTROPHIC TRADES")
    print("="*100)

    audit_summary = []

    for item in trade_profiles:
        tr = item["trade"]
        df = item["df"]
        t_id = tr.get("trade_id")
        pnl = float(tr["pnl_bp"])
        entry_t_str = datetime.fromtimestamp(tr["entry_time"], tz=JST).strftime("%H:%M:%S")

        # Milestones: first time r_bp hit -3bp, -5bp, -10bp, -15bp, -20bp
        m_times = {}
        for cut in [-3.0, -5.0, -8.0, -10.0, -15.0, -20.0]:
            hit = df[df["r_bp"] <= cut]
            if len(hit) > 0:
                t_first = hit["elapsed_sec"].iloc[0]
                m_times[cut] = round(t_first, 1)
            else:
                m_times[cut] = None

        # Min r_bp in first 30s, 60s, 120s, 300s
        min_r = {
            "30s": round(df[df["elapsed_sec"] <= 30]["r_bp"].min(), 2) if len(df[df["elapsed_sec"] <= 30]) > 0 else None,
            "60s": round(df[df["elapsed_sec"] <= 60]["r_bp"].min(), 2) if len(df[df["elapsed_sec"] <= 60]) > 0 else None,
            "120s": round(df[df["elapsed_sec"] <= 120]["r_bp"].min(), 2) if len(df[df["elapsed_sec"] <= 120]) > 0 else None,
            "300s": round(df[df["elapsed_sec"] <= 300]["r_bp"].min(), 2) if len(df[df["elapsed_sec"] <= 300]) > 0 else None,
        }

        # Analyze Trade #58 specifics
        # Inspect conditions during 0-300s
        # Total bid depth min, Penetration max, NetDrift SMA30 min
        min_tot_bid = round(df["total_bid_depth"].min(), 2)
        max_pen = round(df["penetration"].max(), 2)
        min_sma30 = round(df["net_drift_sma30"].min(), 3)
        mean_sma30 = round(df["net_drift_sma30"].mean(), 3)

        # Check why 30s Shield triggered or missed
        # Rule in backtest_pullback_shield_replay.py:
        # cond_loss: r_bp <= r_cut (-10.0)
        # cond_drift: net_sma10 <= 0 and net_sma5 <= 0
        # cond_persistence: tau_bleed >= 3.5s
        # cond_impact: pen >= 3.5 or tot_bid < 26.0
        # shield_active: net_sma10 > 0.02 or net_sma5 > 0.04
        hit_loss = df[df["r_bp"] <= -10.0]
        t_hit_loss = hit_loss["elapsed_sec"].iloc[0] if len(hit_loss) > 0 else "NEVER"

        # Check at each point where r_bp <= -10.0 what blocked the exit:
        block_reasons = []
        if len(hit_loss) > 0:
            for _, row in hit_loss.iterrows():
                sec = row["elapsed_sec"]
                s_active = (row["net_drift_sma10"] > 0.02) or (row["net_drift_sma5"] > 0.04)
                cond_drift = (row["net_drift_sma10"] <= 0.0) and (row["net_drift_sma5"] <= 0.0)
                cond_impact = (row["penetration"] >= 3.5) or (row["total_bid_depth"] < 26.0)
                if s_active:
                    block_reasons.append(f"ShieldActive(sma10={row['net_drift_sma10']:.2f},sma5={row['net_drift_sma5']:.2f}) at {sec:.1f}s")
                elif not cond_drift:
                    block_reasons.append(f"NotBleeding(sma10={row['net_drift_sma10']:.2f},sma5={row['net_drift_sma5']:.2f}) at {sec:.1f}s")
                elif not cond_impact:
                    block_reasons.append(f"NoImpact(pen={row['penetration']:.1f},tot_bid={row['total_bid_depth']:.1f}) at {sec:.1f}s")

        print(f"\n--- Trade #{t_id} (Actual PnL: {pnl:.2f} bp, Entry: {entry_t_str}) ---")
        print(f"  Milestones (sec to hit):")
        for k, v in m_times.items():
            print(f"    {k} bp: {v}s" if v is not None else f"    {k} bp: Not reached in 300s")
        print(f"  Drawdown min: 30s={min_r['30s']}bp, 60s={min_r['60s']}bp, 120s={min_r['120s']}bp, 300s={min_r['300s']}bp")
        print(f"  Micro features: min_tot_bid={min_tot_bid} BTC, max_penetration={max_pen}x, min_sma30={min_sma30}")
        print(f"  Hit -10bp at: {t_hit_loss}")
        if block_reasons:
            print(f"  Sample Block reasons when r_bp <= -10bp: {block_reasons[:3]}")

        audit_summary.append({
            "trade_id": t_id,
            "pnl_bp": pnl,
            "entry_time": entry_t_str,
            "milestones": m_times,
            "min_drawdown": min_r,
            "min_tot_bid": min_tot_bid,
            "max_pen": max_pen,
            "min_sma30": min_sma30,
            "t_hit_10bp": t_hit_loss
        })

    # Save detailed profile data for plotting
    fig, axes = plt.subplots(3, 2, figsize=(16, 12), sharex=True)
    axes = axes.flatten()

    for idx, item in enumerate(trade_profiles):
        ax = axes[idx]
        df = item["df"]
        tr = item["trade"]
        t_id = tr.get("trade_id")
        pnl = float(tr["pnl_bp"])

        # Plot Drawdown r_bp on primary axis
        color = 'tab:red'
        ax.set_xlabel('Elapsed Time (seconds)', fontsize=10)
        ax.set_ylabel('r_bp (Price Return bp)', color=color, fontsize=10)
        l1 = ax.plot(df['elapsed_sec'], df['r_bp'], color=color, linewidth=2, label='Drawdown r_bp')
        ax.tick_params(axis='y', labelcolor=color)
        ax.axhline(y=-5.0, color='gray', linestyle=':', alpha=0.7)
        ax.axhline(y=-10.0, color='darkred', linestyle='--', alpha=0.8, label='-10bp Cutoff')
        ax.set_ylim(-75, 10)
        ax.grid(True, alpha=0.3)

        # Plot Net Drift SMA10 / SMA30 on secondary axis
        ax2 = ax.twinx()
        color2 = 'tab:blue'
        ax2.set_ylabel('Net Drift (Refill - Cancel)', color=color2, fontsize=10)
        l2 = ax2.plot(df['elapsed_sec'], df['net_drift_sma10'], color='tab:cyan', alpha=0.6, linestyle='-.', label='NetDrift SMA10')
        l3 = ax2.plot(df['elapsed_sec'], df['net_drift_sma30'], color=color2, linewidth=1.5, label='NetDrift SMA30')
        ax2.tick_params(axis='y', labelcolor=color2)
        ax2.axhline(y=0.0, color='navy', linestyle='-', alpha=0.5)
        ax2.set_ylim(-0.25, 0.25)

        # Combined Legend
        lines = l1 + l2 + l3
        labels = [l.get_label() for l in lines]
        ax.legend(lines, labels, loc='lower left', fontsize=8)
        ax.set_title(f"Trade #{t_id} (Final PnL: {pnl:.1f} bp)", fontsize=11, fontweight='bold')

    plt.suptitle("Lead Time Profile of 6 Catastrophic Trades: Drawdown vs Net Drift Drift Decay", fontsize=14, fontweight='bold')
    plt.tight_layout()

    out_img = os.path.join(ARTIFACT_DIR, "false_hold_lead_time_profile.png")
    fig.savefig(out_img)
    plt.close(fig)
    print(f"\nSaved profile plot to {out_img}")

    # Output JSON summary
    out_json = os.path.join(DATA_DIR, "false_hold_audit_summary.json")
    with open(out_json, "w") as f:
        json.dump(audit_summary, f, indent=2)
    print(f"Saved audit summary to {out_json}")

if __name__ == "__main__":
    main()
