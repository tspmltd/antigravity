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
VETO_FILE = os.path.join(DATA_DIR, "micro_veto_audit.jsonl")
MICRO_DIR = os.path.join(BASE_DIR, "data", "parquet", "orderbook_micro")
CLUSTER_FILE = os.path.join(DATA_DIR, "false_exit_cluster_analysis.json")
OUT_PLOT = "/home/azureuser/.gemini/antigravity-cli/brain/68fa5b15-3a34-44b5-a222-1f8ec5f39d64/rebound_vs_fake_breakout_overlay.png"
OUT_JSON = os.path.join(DATA_DIR, "fake_breakout_rebound_overlay.json")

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

print("Loading Fake Breakout Veto episodes from micro_veto_audit.jsonl...")
veto_candidates = []
with open(VETO_FILE) as f:
    for line in f:
        try:
            r = json.loads(line)
            if (r.get("veto_reason") == "FAKE_BREAKOUT" and 
                r.get("cf_status") == "VALID" and 
                r.get("candidate_action") in ["buy", "sell"] and 
                r.get("candidate_action") == r.get("decision_action")):
                
                cf_pnl = r.get("counterfactual_pnl_30s")
                if cf_pnl is not None:
                    veto_candidates.append(r)
        except Exception:
            pass

print(f"Total valid FAKE_BREAKOUT episodes with 30s PnL: {len(veto_candidates)}")

# Sample recent 100 Opportunity Cost (pnl >= 3.0bp) and 100 Saved Capital (pnl <= -3.0bp)
opp_pool = [x for x in veto_candidates if (x.get("counterfactual_pnl_30s") or 0.0) >= 3.0]
sav_pool = [x for x in veto_candidates if (x.get("counterfactual_pnl_30s") or 0.0) <= -3.0]

print(f"Opportunity Cost candidates (pnl >= +3bp): {len(opp_pool)}")
print(f"Saved Capital candidates (pnl <= -3bp): {len(sav_pool)}")

# Take recent 80 of each for micro tick feature extraction
sample_opp = opp_pool[-80:]
sample_sav = sav_pool[-80:]

def extract_veto_micro(r, category):
    t_ms = r["timestamp_ms"]
    side = r["would_enter_side"].lower()
    df = get_ticks_window(t_ms - 30000, t_ms + 10000)
    if df is None or len(df) < 5:
        return None
    
    # Tick at or immediately before veto
    sub_prior = df[df["timestamp"] <= t_ms]
    if sub_prior.empty:
        return None
    current_tick = sub_prior.iloc[-1]
    
    # 30s rolling net drift
    t_30s = t_ms - 30000
    sub_30s = df[(df["timestamp"] >= t_30s) & (df["timestamp"] <= t_ms)].copy()
    sub_30s["net_drift"] = sub_30s["refill_rate"] - sub_30s["cancel_rate"]
    sma30 = sub_30s["net_drift"].mean() if not sub_30s.empty else 0.0
    
    if side == "buy":
        cushion = float(current_tick["total_bid_depth"])
        adverse_taker = float(current_tick["taker_volume_ask"])
        d1 = float(current_tick["bid_depth_1"])
    else:
        cushion = float(current_tick["total_ask_depth"])
        adverse_taker = float(current_tick["taker_volume_bid"])
        d1 = float(current_tick["ask_depth_1"])
        
    pen = adverse_taker / (d1 + 1e-5)
    
    return {
        "episode_id": r["episode_id"],
        "category": category,
        "side": side,
        "cf_pnl_30s": r["counterfactual_pnl_30s"],
        "cushion": cushion,
        "sma30": sma30,
        "pen": pen,
        "taker": adverse_taker,
        "imbalance": r.get("imbalance", 0.0)
    }

print("Extracting micro features for FAKE_BREAKOUT episodes...")
veto_features = []
for r in sample_opp:
    mf = extract_veto_micro(r, "FB_Opportunity_Cost (+Surge)")
    if mf:
        veto_features.append(mf)

for r in sample_sav:
    mf = extract_veto_micro(r, "FB_Saved_Capital (-Collapse)")
    if mf:
        veto_features.append(mf)

df_fb = pd.DataFrame(veto_features)
print(f"Successfully extracted micro features for {len(df_fb)} FAKE_BREAKOUT episodes.")

# Load Cluster A (Rebound Survivors) and Cluster B (True Collapses)
with open(CLUSTER_FILE) as f:
    cluster_data = json.load(f)

rebound_trades = []
for t in cluster_data["cluster_a_trades"]:
    rebound_trades.append({
        "id": f"Trade #{t['trade_id']}",
        "category": "Rebound Survivor (Trade #3 Type)",
        "pnl": t["actual_pnl"],
        "cushion": t["min_cushion"],
        "sma30": t["mean_sma30"],
        "pen": t["max_pen"],
        "taker": t["max_taker_ask"],
        "is_trade3": (t["trade_id"] == 3)
    })

collapse_trades = []
for t in cluster_data["cluster_b_trades"]:
    collapse_trades.append({
        "id": f"Trade #{t['trade_id']}",
        "category": "True Collapse (Trade #152 Type)",
        "pnl": t["actual_pnl"],
        "cushion": t["min_cushion"],
        "sma30": t["min_sma30"],
        "pen": t["max_pen"],
        "taker": t["max_taker_ask"],
        "is_trade3": False
    })

# Compute Summary Statistics
print("\n=========================================================================================")
print("CROSS-STRATEGY COMPARISON: REBOUND SURVIVOR vs FAKE BREAKOUT VETO")
print("=========================================================================================")

summary_stats = {}
if not df_fb.empty:
    for cat in ["FB_Opportunity_Cost (+Surge)", "FB_Saved_Capital (-Collapse)"]:
        sub = df_fb[df_fb["category"] == cat]
        summary_stats[cat] = {
            "count": len(sub),
            "mean_cushion": sub["cushion"].mean(),
            "mean_sma30": sub["sma30"].mean(),
            "median_pen": sub["pen"].median(),
            "mean_taker": sub["taker"].mean(),
            "mean_cf_pnl": sub["cf_pnl_30s"].mean()
        }

df_reb = pd.DataFrame(rebound_trades)
summary_stats["Rebound Survivor (Trade #3 Type)"] = {
    "count": len(df_reb),
    "mean_cushion": df_reb["cushion"].mean(),
    "mean_sma30": df_reb["sma30"].mean(),
    "median_pen": df_reb["pen"].median(),
    "mean_taker": df_reb["taker"].mean(),
    "mean_cf_pnl": df_reb["pnl"].mean()
}

df_col = pd.DataFrame(collapse_trades)
summary_stats["True Collapse (Trade #152 Type)"] = {
    "count": len(df_col),
    "mean_cushion": df_col["cushion"].mean(),
    "mean_sma30": df_col["sma30"].mean(),
    "median_pen": df_col["pen"].median(),
    "mean_taker": df_col["taker"].mean(),
    "mean_cf_pnl": df_col["pnl"].mean()
}

print(pd.DataFrame(summary_stats).T.to_string())

# Save analysis to JSON
with open(OUT_JSON, "w") as f:
    json.dump({
        "summary_stats": summary_stats,
        "fb_records_count": len(df_fb),
        "cluster_a_count": len(df_reb),
        "cluster_b_count": len(df_col)
    }, f, indent=2)

# Visualization
fig, axes = plt.subplots(1, 2, figsize=(16, 7))

# Subplot 1: Cushion vs SMA30 (Refill Persistence)
ax1 = axes[0]
if not df_fb.empty:
    sub_opp = df_fb[df_fb["category"] == "FB_Opportunity_Cost (+Surge)"]
    sub_sav = df_fb[df_fb["category"] == "FB_Saved_Capital (-Collapse)"]
    
    ax1.scatter(sub_opp["cushion"], sub_opp["sma30"], color="deepskyblue", alpha=0.45, s=60, label=f"4AGENT FB Opportunity Cost (N={len(sub_opp)})")
    ax1.scatter(sub_sav["cushion"], sub_sav["sma30"], color="lightcoral", alpha=0.45, s=60, marker="x", label=f"4AGENT FB Saved Capital (N={len(sub_sav)})")

# Overlay Rebound Survivors and Collapses
for r in rebound_trades:
    if r["is_trade3"]:
        ax1.scatter(r["cushion"], r["sma30"], color="blue", edgecolors="black", s=220, marker="*", zorder=6, label="Trade #3 (False Exit)")
        ax1.annotate("Trade #3 (Actual +14.4bp)", (r["cushion"]+0.5, r["sma30"]+0.005), fontsize=10, weight="bold", color="darkblue")
    else:
        ax1.scatter(r["cushion"], r["sma30"], color="blue", edgecolors="black", s=130, marker="o", zorder=5)

for c in collapse_trades:
    ax1.scatter(c["cushion"], c["sma30"], color="crimson", edgecolors="black", s=150, marker="X", zorder=5)
    ax1.annotate(c["id"], (c["cushion"]+0.5, c["sma30"]+0.005), fontsize=9, color="darkred", weight="bold")

ax1.axvline(21.0, color="orange", linestyle="--", linewidth=1.5, label="Rebound Cushion Threshold (21 BTC)")
ax1.axhline(0.0, color="gray", linestyle=":", alpha=0.7)
ax1.set_title("Cushion vs Refill Persistence (SMA30 Net Drift)\nRebound Survivor & Fake Breakout Clustering", fontsize=12, fontweight="bold")
ax1.set_xlabel("Orderbook Cushion Depth (BTC)")
ax1.set_ylabel("30s Net Drift (Refill - Cancel)")
ax1.grid(True, linestyle=":", alpha=0.6)
ax1.legend(loc="lower left", fontsize=8)

# Subplot 2: Adverse Taker Volume vs 30s PnL Outcome
ax2 = axes[1]
if not df_fb.empty:
    ax2.scatter(sub_opp["taker"], sub_opp["cf_pnl_30s"], color="deepskyblue", alpha=0.5, s=60, label="FB Opportunity Cost (+Surge)")
    ax2.scatter(sub_sav["taker"], sub_sav["cf_pnl_30s"], color="lightcoral", alpha=0.5, s=60, marker="x", label="FB Saved Capital (-Drop)")

for r in rebound_trades:
    if r["is_trade3"]:
        ax2.scatter(r["taker"], r["pnl"], color="blue", edgecolors="black", s=220, marker="*", zorder=6, label="Trade #3 (Actual +14.4bp)")
        ax2.annotate("Trade #3 (+14.4bp)", (r["taker"]+0.05, r["pnl"]+0.5), fontsize=10, weight="bold", color="darkblue")
    else:
        ax2.scatter(r["taker"], r["pnl"], color="blue", edgecolors="black", s=130, marker="o", zorder=5)

for c in collapse_trades:
    ax2.scatter(c["taker"], c["pnl"], color="crimson", edgecolors="black", s=150, marker="X", zorder=5)
    ax2.annotate(c["id"], (c["taker"]+0.05, c["pnl"]+0.5), fontsize=9, color="darkred", weight="bold")

ax2.axvline(0.20, color="purple", linestyle="--", linewidth=1.5, label="Seller Exhaustion Line (0.20 BTC)")
ax2.axhline(0.0, color="gray", linestyle=":", alpha=0.7)
ax2.set_title("Adverse Taker Volume vs Trade / Counterfactual PnL\nSeller Exhaustion Separates Rebound from Ruin", fontsize=12, fontweight="bold")
ax2.set_xlabel("Adverse Taker Volume (BTC)")
ax2.set_ylabel("PnL (bp)")
ax2.grid(True, linestyle=":", alpha=0.6)
ax2.legend(loc="upper right", fontsize=8)

plt.tight_layout()
plt.savefig(OUT_PLOT, dpi=160)
print(f"Saved overlay plot to {OUT_PLOT}")
