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
OBSERVE_LOG = os.path.join(DATA_DIR, "sentinel_shadow_observe.jsonl")
MICRO_DIR = os.path.join(BASE_DIR, "data", "parquet", "orderbook_micro")
CLUSTER_FILE = os.path.join(DATA_DIR, "false_exit_cluster_analysis.json")
OUT_JSON = os.path.join(DATA_DIR, "rebound_survivor_recurrence_audit.json")
OUT_PLOT = "/home/azureuser/.gemini/antigravity-cli/brain/68fa5b15-3a34-44b5-a222-1f8ec5f39d64/cluster_a_false_exit_recurrence.png"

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
    idx_start = max(0, bisect.bisect_left(ts_list, t_start_ms - 35000) - 1)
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

# Load the 7 Rebound Survivors (Cluster A)
with open(CLUSTER_FILE) as f:
    cluster_data = json.load(f)

# Load trade timing from audit
audit_trades = {}
with open(AUDIT_FILE) as f:
    for line in f:
        if "POSITION_EXIT" in line:
            try:
                d = json.loads(line)["data"]
                tid = d.get("trade_id")
                if tid:
                    audit_trades[tid] = d
            except Exception:
                pass

# Trade #3 metadata
audit_trades[3] = {
    "trade_id": 3,
    "entry_price": 12793124.56,
    "entry_time": 1792066565.55,
    "exit_time": 1792067098.89,
    "pnl_bp": 14.36,
    "hold_sec": 533.3,
    "mae_bp": -8.9,
    "exit_reason": "TAKE_PROFIT_15BP"
}

print("Simulating Cluster A (All 7 Divine Rebound Trades) under OLD vs NEW Sentinel...")

detailed_results = []

for t_info in cluster_data["cluster_a_trades"]:
    tid = t_info["trade_id"]
    if tid not in audit_trades:
        continue
    tr = audit_trades[tid]
    
    entry_ms = int(tr["entry_time"] * 1000)
    exit_ms = int(tr["exit_time"] * 1000)
    entry_p = float(tr["entry_price"])
    actual_pnl = float(tr["pnl_bp"])
    actual_hold = float(tr["hold_sec"])
    mae_bp = float(tr["mae_bp"])
    
    df = get_ticks_window(entry_ms - 35000, exit_ms + 10000)
    if df is None:
        continue
    
    hold = df[(df["timestamp"] >= entry_ms) & (df["timestamp"] <= exit_ms)].sort_values("timestamp").reset_index(drop=True)
    if len(hold) < 5:
        continue
        
    ts_arr = hold["timestamp"].values
    mid_arr = hold["mid_price"].values
    refill_arr = hold["refill_rate"].values
    cancel_arr = hold["cancel_rate"].values
    net_drift_arr = refill_arr - cancel_arr
    t_ask_arr = hold["taker_volume_ask"].values
    bid_d1_arr = hold["bid_depth_1"].values
    tot_bid_arr = hold["total_bid_depth"].values
    
    # 1. OLD Sentinel (Pullback Shield only, standard ladder)
    old_trig = False
    old_exit_pnl = actual_pnl
    old_exit_hold = actual_hold
    old_trigger_type = "NONE"
    old_trigger_reason = ""
    bleed_start_ts = None
    
    for i in range(len(hold)):
        t_curr = ts_arr[i]
        r_bp = (mid_arr[i] - entry_p) / entry_p * 10000.0
        
        t_5s = t_curr - 5000
        t_10s = t_curr - 10000
        t_30s = t_curr - 30000
        
        idx_5s = np.searchsorted(ts_arr, t_5s, side="left")
        idx_10s = np.searchsorted(ts_arr, t_10s, side="left")
        idx_30s = np.searchsorted(ts_arr, t_30s, side="left")
        
        net_sma5 = float(np.mean(net_drift_arr[idx_5s : i + 1]))
        net_sma10 = float(np.mean(net_drift_arr[idx_10s : i + 1]))
        net_sma30 = float(np.mean(net_drift_arr[idx_30s : i + 1]))
        
        if net_drift_arr[i] < 0.0:
            if bleed_start_ts is None:
                bleed_start_ts = t_curr
            tau_bleed = (t_curr - bleed_start_ts) / 1000.0
        else:
            bleed_start_ts = None
            tau_bleed = 0.0
            
        pen = t_ask_arr[i] / (bid_d1_arr[i] + 1e-5)
        curr_tot_bid = tot_bid_arr[i]
        adverse_taker = t_ask_arr[i]
        
        # OLD Pullback Shield
        shield_active = (net_sma10 > 0.02) or (net_sma5 > 0.04)
        
        # Evaporated bypass
        is_evap = (curr_tot_bid < 12.0) or (bid_d1_arr[i] < 0.05) or (pen >= 10.0)
        if is_evap:
            shield_active = False
            
        if shield_active:
            continue
            
        # Triggers
        # Tier 1
        if (r_bp <= -4.5) and (pen >= 3.5 or adverse_taker >= 0.40) and (curr_tot_bid <= 22.0) and (net_sma5 <= 0.0):
            old_trig = True
            old_exit_pnl = round(r_bp - 0.5, 2)
            old_exit_hold = round((t_curr - entry_ms) / 1000.0, 1)
            old_trigger_type = "TIER_1_FAST_SHOCK"
            old_trigger_reason = f"FastCut={r_bp:.1f}bp, Pen={pen:.1f}x"
            break
            
        # Tier 2
        if (r_bp <= -8.0) and (net_sma30 <= -0.04) and (tau_bleed >= 3.0):
            old_trig = True
            old_exit_pnl = round(r_bp - 0.5, 2)
            old_exit_hold = round((t_curr - entry_ms) / 1000.0, 1)
            old_trigger_type = "TIER_2_SLOW_BLEED"
            old_trigger_reason = f"SlowCut={r_bp:.1f}bp, SMA30={net_sma30:.3f}, Bleed={tau_bleed:.1f}s"
            break

    # 2. NEW Sentinel (+ Rebound Survivor Shield)
    new_trig = False
    new_exit_pnl = actual_pnl
    new_exit_hold = actual_hold
    new_trigger_type = "NONE"
    new_trigger_reason = ""
    bleed_start_ts = None
    
    for i in range(len(hold)):
        t_curr = ts_arr[i]
        r_bp = (mid_arr[i] - entry_p) / entry_p * 10000.0
        
        t_5s = t_curr - 5000
        t_10s = t_curr - 10000
        t_30s = t_curr - 30000
        
        idx_5s = np.searchsorted(ts_arr, t_5s, side="left")
        idx_10s = np.searchsorted(ts_arr, t_10s, side="left")
        idx_30s = np.searchsorted(ts_arr, t_30s, side="left")
        
        net_sma5 = float(np.mean(net_drift_arr[idx_5s : i + 1]))
        net_sma10 = float(np.mean(net_drift_arr[idx_10s : i + 1]))
        net_sma30 = float(np.mean(net_drift_arr[idx_30s : i + 1]))
        
        if net_drift_arr[i] < 0.0:
            if bleed_start_ts is None:
                bleed_start_ts = t_curr
            tau_bleed = (t_curr - bleed_start_ts) / 1000.0
        else:
            bleed_start_ts = None
            tau_bleed = 0.0
            
        pen = t_ask_arr[i] / (bid_d1_arr[i] + 1e-5)
        curr_tot_bid = tot_bid_arr[i]
        adverse_taker = t_ask_arr[i]
        
        # Pullback + Rebound Survivor Shield
        rebound_active = (curr_tot_bid >= 21.0) and (adverse_taker < 0.20) and (pen < 3.0) and (net_sma30 > -0.08)
        shield_active = (net_sma10 > 0.02) or (net_sma5 > 0.04) or rebound_active
        
        # Evaporated bypass
        is_evap = (curr_tot_bid < 12.0) or (bid_d1_arr[i] < 0.05) or (pen >= 10.0)
        if is_evap:
            shield_active = False
            
        if shield_active:
            continue
            
        # Triggers
        if (r_bp <= -4.5) and (pen >= 3.5 or adverse_taker >= 0.40) and (curr_tot_bid <= 22.0) and (net_sma5 <= 0.0):
            new_trig = True
            new_exit_pnl = round(r_bp - 0.5, 2)
            new_exit_hold = round((t_curr - entry_ms) / 1000.0, 1)
            new_trigger_type = "TIER_1_FAST_SHOCK"
            new_trigger_reason = f"FastCut={r_bp:.1f}bp, Pen={pen:.1f}x"
            break
            
        if (r_bp <= -8.0) and (net_sma30 <= -0.04) and (tau_bleed >= 3.0):
            new_trig = True
            new_exit_pnl = round(r_bp - 0.5, 2)
            new_exit_hold = round((t_curr - entry_ms) / 1000.0, 1)
            new_trigger_type = "TIER_2_SLOW_BLEED"
            new_trigger_reason = f"SlowCut={r_bp:.1f}bp, SMA30={net_sma30:.3f}, Bleed={tau_bleed:.1f}s"
            break

    # Record trade result
    detailed_results.append({
        "trade_id": tid,
        "actual_pnl": actual_pnl,
        "mae_bp": mae_bp,
        "old_triggered": old_trig,
        "old_exit_pnl": old_exit_pnl,
        "old_exit_hold": old_exit_hold,
        "old_trigger_type": old_trigger_type,
        "old_trigger_reason": old_trigger_reason,
        "new_triggered": new_trig,
        "new_exit_pnl": new_exit_pnl,
        "new_exit_hold": new_exit_hold,
        "new_trigger_type": new_trigger_type,
        "new_trigger_reason": new_trigger_reason,
        "opportunity_saved_bp": round(actual_pnl - old_exit_pnl, 2) if old_trig else 0.0,
        "is_false_exit_in_old": bool(old_trig and actual_pnl > 0.0),
        "is_false_exit_in_new": bool(new_trig and actual_pnl > 0.0),
    })

df_det = pd.DataFrame(detailed_results).sort_values("trade_id")

print("\n" + "="*110)
print("CLUSTER A (DIVINE REBOUNDS: ALL 7 TRADES) RECURRENCE AUDIT")
print("="*110)
print(df_det[["trade_id", "actual_pnl", "mae_bp", "old_triggered", "old_trigger_type", "new_triggered", "new_trigger_type", "opportunity_saved_bp"]].to_string(index=False))

old_fe_in_ca = df_det["is_false_exit_in_old"].sum()
new_fe_in_ca = df_det["is_false_exit_in_new"].sum()
total_saved_in_ca = df_det["opportunity_saved_bp"].sum()

print("\n--- CLUSTER A SUMMARY ---")
print(f"Total Divine Rebound Trades: {len(df_det)}")
print(f"OLD Sentinel False Exits (誤爆率): {old_fe_in_ca} / {len(df_det)} ({old_fe_in_ca/len(df_det)*100:.1f}%)")
print(f"NEW Sentinel False Exits (再発率): {new_fe_in_ca} / {len(df_det)} ({new_fe_in_ca/len(df_det)*100:.1f}%)")
print(f"Total Opportunity Profit Saved: +{total_saved_in_ca:.1f} bp")

# Save JSON
with open(OUT_JSON, "w") as f:
    json.dump({
        "cluster_a_trades": df_det.to_dict(orient="records"),
        "total_trades": len(df_det),
        "old_false_exits": int(old_fe_in_ca),
        "old_false_exit_rate_pct": round(old_fe_in_ca/len(df_det)*100, 1),
        "new_false_exits": int(new_fe_in_ca),
        "new_false_exit_rate_pct": round(new_fe_in_ca/len(df_det)*100, 1),
        "total_saved_bp": round(float(total_saved_in_ca), 2)
    }, f, indent=2)

# Visualization
fig, ax = plt.subplots(figsize=(10, 6))
trades_labels = [f"Trade #{r['trade_id']}\n(MAE {r['mae_bp']:.1f}bp)" for _, r in df_det.iterrows()]
x = np.arange(len(trades_labels))
width = 0.35

old_status = [1 if r["old_triggered"] else 0 for _, r in df_det.iterrows()]
new_status = [1 if r["new_triggered"] else 0 for _, r in df_det.iterrows()]

rects1 = ax.bar(x - width/2, old_status, width, label=f"OLD Sentinel (False Exit: {old_fe_in_ca}/{len(df_det)})", color="lightcoral", edgecolor="black")
rects2 = ax.bar(x + width/2, new_status, width, label=f"NEW Sentinel (+ Rebound Shield: {new_fe_in_ca}/{len(df_det)})", color="mediumseagreen", edgecolor="black")

ax.set_ylabel("Exit Decision Status", fontsize=11)
ax.set_yticks([0, 1])
ax.set_yticklabels(["PROTECTED (Kept +15bp Win)", "FALSE EXIT (Cut Early at Loss)"], fontsize=10, weight="bold")
ax.set_title(f"Trade #3 Type (Cluster A) Recurrence Audit\nFalse Exit Rate: {old_fe_in_ca/len(df_det)*100:.1f}% ➔ {new_fe_in_ca/len(df_det)*100:.1f}% (Total Profit Saved: +{total_saved_in_ca:.1f}bp)", fontsize=12, fontweight="bold")
ax.set_xticks(x)
ax.set_xticklabels(trades_labels, fontsize=9)
ax.grid(True, linestyle=":", alpha=0.6)
ax.legend(loc="upper right", fontsize=10)

plt.tight_layout()
plt.savefig(OUT_PLOT, dpi=160)
print(f"Saved plot to {OUT_PLOT}")
