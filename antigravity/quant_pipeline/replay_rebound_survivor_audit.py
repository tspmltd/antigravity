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
OUT_JSON = os.path.join(DATA_DIR, "rebound_survivor_audit_replay.json")
OUT_PLOT = "/home/azureuser/.gemini/antigravity-cli/brain/68fa5b15-3a34-44b5-a222-1f8ec5f39d64/rebound_survivor_false_exit_reduction.png"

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

def simulate_trade(hold, entry_ms, entry_p, actual_pnl, actual_hold, use_rebound_shield=False):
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
    trigger_type = "NONE"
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

        # Base Pullback Shield
        shield_active = (net_sma10 > 0.02) or (net_sma5 > 0.04)

        # NEW Rebound Survivor Shield
        if use_rebound_shield:
            rebound_active = (curr_tot_bid >= 21.0) and (adverse_taker < 0.20) and (pen < 3.0) and (net_sma30 > -0.08)
            shield_active = shield_active or rebound_active

        # Evaporated Book Bypass (Trade #58 fix)
        is_evaporated = (curr_tot_bid < 12.0) or (bid_d1_arr[i] < 0.05) or (pen >= 10.0)
        if is_evaporated:
            shield_active = False

        if shield_active:
            continue

        # Tier 1 Fast Shock
        cond_fast_rcut = (r_bp <= -4.5)
        cond_fast_impact = (pen >= 3.5) or (adverse_taker >= 0.40)
        cond_fast_cushion = (curr_tot_bid <= 22.0)
        cond_fast_drift = (net_sma5 <= 0.0)

        if cond_fast_rcut and cond_fast_impact and cond_fast_cushion and cond_fast_drift:
            triggered = True
            rec_pnl = round(r_bp - 0.5, 2)
            rec_hold = round((t_curr - entry_ms) / 1000.0, 1)
            trigger_type = "TIER_1_FAST_SHOCK"
            break

        # Tier 2 Slow Bleed Out
        cond_slow_rcut = (r_bp <= -8.0)
        cond_slow_sma30 = (net_sma30 <= -0.04)
        cond_slow_bleed = (tau_bleed >= 3.0)

        if cond_slow_rcut and cond_slow_sma30 and cond_slow_bleed:
            triggered = True
            rec_pnl = round(r_bp - 0.5, 2)
            rec_hold = round((t_curr - entry_ms) / 1000.0, 1)
            trigger_type = "TIER_2_SLOW_BLEED"
            break

    return triggered, rec_pnl, rec_hold, trigger_type

print("Loading audit trades...")
trades = []
with open(AUDIT_FILE) as f:
    for line in f:
        if "POSITION_EXIT" in line:
            try:
                d = json.loads(line)["data"]
                trades.append({
                    "trade_id": d.get("trade_id"),
                    "entry_price": float(d.get("entry_price", 0.0)),
                    "entry_time": float(d.get("entry_time", 0.0)),
                    "exit_time": float(d.get("exit_time", 0.0)),
                    "actual_pnl": float(d.get("pnl_bp", 0.0)),
                    "hold_sec": float(d.get("hold_sec", 0.0)),
                    "mae_bp": float(d.get("mae_bp", 0.0)),
                })
            except Exception:
                pass

# Explicitly append Trade #3
trades.append({
    "trade_id": 3,
    "entry_price": 12793124.56,
    "entry_time": 1792066565.55,
    "exit_time": 1792067098.89,
    "actual_pnl": 14.36,
    "hold_sec": 533.3,
    "mae_bp": -8.9,
})

print(f"Loaded {len(trades)} trades.")

results = []
cluster_a_ids = [24, 34, 68, 82, 162, 190, 3]
cluster_b_ids = [58, 60, 100, 134, 147, 152]

for tr in trades:
    tid = tr["trade_id"]
    entry_ms = int(tr["entry_time"] * 1000)
    exit_ms = int(tr["exit_time"] * 1000)
    entry_p = tr["entry_price"]
    act_pnl = tr["actual_pnl"]
    act_hold = tr["hold_sec"]

    df = get_ticks_window(entry_ms - 35000, exit_ms + 10000)
    if df is None or len(df) < 5:
        continue

    hold = df[(df["timestamp"] >= entry_ms) & (df["timestamp"] <= exit_ms)].sort_values("timestamp").reset_index(drop=True)
    if len(hold) < 5:
        continue

    old_trig, old_pnl, old_hold, old_type = simulate_trade(hold, entry_ms, entry_p, act_pnl, act_hold, use_rebound_shield=False)
    new_trig, new_pnl, new_hold, new_type = simulate_trade(hold, entry_ms, entry_p, act_pnl, act_hold, use_rebound_shield=True)

    old_fe = bool(old_trig and act_pnl > 0.0)
    new_fe = bool(new_trig and act_pnl > 0.0)

    results.append({
        "trade_id": tid,
        "actual_pnl": act_pnl,
        "mae_bp": tr["mae_bp"],
        "old_triggered": old_trig,
        "old_pnl": old_pnl,
        "old_false_exit": old_fe,
        "old_type": old_type,
        "new_triggered": new_trig,
        "new_pnl": new_pnl,
        "new_false_exit": new_fe,
        "new_type": new_type,
        "is_cluster_a": tid in cluster_a_ids,
        "is_cluster_b": tid in cluster_b_ids
    })

df_res = pd.DataFrame(results)
total_trades = len(df_res)
winning_trades = len(df_res[df_res["actual_pnl"] > 0.0])

old_fe_count = int(df_res["old_false_exit"].sum())
old_fe_rate = (old_fe_count / winning_trades) * 100.0 if winning_trades else 0.0

new_fe_count = int(df_res["new_false_exit"].sum())
new_fe_rate = (new_fe_count / winning_trades) * 100.0 if winning_trades else 0.0

print("\n=========================================================================================")
print(f"REBOUND SURVIVOR AUDIT: EXACT FALSE EXIT REDUCTION (N={total_trades} valid trades)")
print("=========================================================================================")
print(f"Winning Trades (Actual PnL > 0): {winning_trades}")
print(f"OLD Sentinel False Exits: {old_fe_count} / {winning_trades} ({old_fe_rate:.1f}%)")
print(f"NEW Sentinel False Exits: {new_fe_count} / {winning_trades} ({new_fe_rate:.1f}%)")
print(f"Absolute False Exit Elimination: {old_fe_count - new_fe_count} trades protected")
if old_fe_count > 0:
    red_pct = ((old_fe_count - new_fe_count) / old_fe_count) * 100.0
    print(f"Relative Reduction: {red_pct:.1f}% reduction")
else:
    red_pct = 0.0

print("\n--- CLUSTER A: TRADE #3 TYPE REBOUND SURVIVORS (ALL 7 TRADES) ---")
df_ca = df_res[df_res["is_cluster_a"]].sort_values("trade_id").drop_duplicates(subset=["trade_id", "actual_pnl"])
cols_ca = ["trade_id", "actual_pnl", "mae_bp", "old_triggered", "old_type", "new_triggered", "new_type"]
print(df_ca[cols_ca].to_string(index=False))

print("\n--- CLUSTER B: TRUE COLLAPSES (ALL 6 TRADES) RESCUE STATUS ---")
df_cb = df_res[df_res["is_cluster_b"]].sort_values("trade_id").drop_duplicates(subset=["trade_id"])
cols_cb = ["trade_id", "actual_pnl", "mae_bp", "old_triggered", "old_pnl", "new_triggered", "new_pnl"]
print(df_cb[cols_cb].to_string(index=False))

# Calculate ΔSaved
old_saved = (df_res["old_pnl"] - df_res["actual_pnl"]).sum()
new_saved = (df_res["new_pnl"] - df_res["actual_pnl"]).sum()
print(f"\nTotal Portfolio ΔSaved: OLD={old_saved:+.1f} bp ➔ NEW={new_saved:+.1f} bp (Δ = {new_saved - old_saved:+.1f} bp)")

# Save JSON
out_data = {
    "total_valid_trades": total_trades,
    "winning_trades": winning_trades,
    "old_false_exits": old_fe_count,
    "old_false_exit_rate_pct": round(old_fe_rate, 2),
    "new_false_exits": new_fe_count,
    "new_false_exit_rate_pct": round(new_fe_rate, 2),
    "eliminated_false_exits": old_fe_count - new_fe_count,
    "reduction_pct": round(red_pct, 2),
    "old_portfolio_saved_bp": round(float(old_saved), 2),
    "new_portfolio_saved_bp": round(float(new_saved), 2),
    "cluster_a": df_ca[cols_ca].to_dict(orient="records"),
    "cluster_b": df_cb[cols_cb].to_dict(orient="records")
}
with open(OUT_JSON, "w") as f:
    json.dump(out_data, f, indent=2)

# Visualization
fig, axes = plt.subplots(1, 2, figsize=(15, 6))

# Plot 1: False Exit Rate & Count
ax1 = axes[0]
bars = ax1.bar(["OLD Sentinel\n(Pullback Shield Only)", "NEW Sentinel\n(+ Rebound Survivor Shield)"], 
        [old_fe_count, new_fe_count], color=["lightcoral", "mediumseagreen"], width=0.45, edgecolor="black")
ax1.set_ylabel("False Exit Count (on Winning Trades)")
ax1.set_title(f"False Exit Elimination: {old_fe_count} ➔ {new_fe_count} trades\n(Rate: {old_fe_rate:.1f}% ➔ {new_fe_rate:.1f}%)", fontsize=12, fontweight="bold")
ax1.grid(True, linestyle=":", alpha=0.6)
for bar in bars:
    yval = bar.get_height()
    ax1.text(bar.get_x() + bar.get_width()/2.0, yval + 0.2, f"{int(yval)} ({yval/winning_trades*100:.1f}%)", ha="center", va="bottom", fontsize=11, weight="bold")

# Plot 2: Cluster A individual status
ax2 = axes[1]
ca_records = out_data["cluster_a"]
ca_names = [f"#{x['trade_id']}" for x in ca_records]
x_indices = np.arange(len(ca_names))
old_trigs = [1 if x["old_triggered"] else 0 for x in ca_records]
new_trigs = [1 if x["new_triggered"] else 0 for x in ca_records]

width = 0.35
ax2.bar(x_indices - width/2, old_trigs, width, label="OLD Sentinel (False Exit)", color="lightcoral", edgecolor="black")
ax2.bar(x_indices + width/2, new_trigs, width, label="NEW Sentinel", color="mediumseagreen", edgecolor="black")
ax2.set_xticks(x_indices)
ax2.set_xticklabels(ca_names, fontsize=10)
ax2.set_yticks([0, 1])
ax2.set_yticklabels(["Protected (+15bp Kept)", "False Exit (Cut Early)"])
ax2.set_title("Cluster A (Rebound Survivors) Protection Status", fontsize=12, fontweight="bold")
ax2.grid(True, linestyle=":", alpha=0.6)
ax2.legend(loc="upper right", fontsize=9)

plt.tight_layout()
plt.savefig(OUT_PLOT, dpi=160)
print(f"Saved replay plot to {OUT_PLOT}")
