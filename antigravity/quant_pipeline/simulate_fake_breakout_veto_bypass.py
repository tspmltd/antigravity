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
OUT_JSON = os.path.join(DATA_DIR, "fake_breakout_veto_bypass_sim.json")
OUT_PLOT = "/home/azureuser/.gemini/antigravity-cli/brain/68fa5b15-3a34-44b5-a222-1f8ec5f39d64/fake_breakout_veto_bypass_performance.png"

from antigravity.quant_pipeline.liquidity_truth_layer import LiquidityTruthLayer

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

# We will sample 300 recent episodes (150 Opportunity Cost + 150 Saved Capital)
opp_pool = [x for x in veto_candidates if (x.get("counterfactual_pnl_30s") or 0.0) >= 1.0]
sav_pool = [x for x in veto_candidates if (x.get("counterfactual_pnl_30s") or 0.0) <= -1.0]

print(f"Opportunity Cost candidates (pnl >= +1bp): {len(opp_pool)}")
print(f"Saved Capital candidates (pnl <= -1bp): {len(sav_pool)}")

sample_episodes = opp_pool[-150:] + sav_pool[-150:]

truth_layer = LiquidityTruthLayer(
    cushion_core_min=21.0,
    adverse_taker_max=0.20,
    penetration_max=3.0,
    sma30_min=-0.08
)

simulation_results = []
print(f"Simulating Liquidity Truth Layer Veto Bypass on {len(sample_episodes)} episodes...")

for r in sample_episodes:
    t_ms = r["timestamp_ms"]
    side = r["would_enter_side"].lower()
    cf_pnl = float(r["counterfactual_pnl_30s"])
    verdict_orig = r.get("verdict", "UNKNOWN")
    
    df = get_ticks_window(t_ms - 30000, t_ms + 10000)
    if df is None or len(df) < 5:
        continue
        
    sub_prior = df[df["timestamp"] <= t_ms]
    if sub_prior.empty:
        continue
    current_tick = sub_prior.iloc[-1]
    
    t_30s = t_ms - 30000
    sub_30s = df[(df["timestamp"] >= t_30s) & (df["timestamp"] <= t_ms)].copy()
    sub_30s["net_drift"] = sub_30s["refill_rate"] - sub_30s["cancel_rate"]
    sma30 = float(sub_30s["net_drift"].mean()) if not sub_30s.empty else 0.0
    
    if side == "buy":
        cushion = float(current_tick["total_bid_depth"])
        adverse_taker = float(current_tick["taker_volume_ask"])
        d1 = float(current_tick["bid_depth_1"])
    else:
        cushion = float(current_tick["total_ask_depth"])
        adverse_taker = float(current_tick["taker_volume_bid"])
        d1 = float(current_tick["ask_depth_1"])
        
    pen = adverse_taker / (d1 + 1e-5)
    
    # Evaluate via Liquidity Truth Layer
    verdict = truth_layer.evaluate(
        cushion_btc=cushion,
        adverse_taker_btc=adverse_taker,
        penetration=pen,
        sma30=sma30,
        bid_depth_1=d1
    )
    
    # If shield_bypass is True, Veto is lifted and order enters!
    would_bypass = verdict.should_bypass_veto
    
    simulation_results.append({
        "episode_id": r["episode_id"],
        "side": side,
        "original_verdict": verdict_orig,
        "cf_pnl_30s": cf_pnl,
        "cushion": cushion,
        "sma30": sma30,
        "adverse_taker": adverse_taker,
        "pen": pen,
        "cluster_type": verdict.cluster_type,
        "survivor_core": verdict.survivor_core,
        "would_bypass_veto": would_bypass,
        "recovered_profit_bp": cf_pnl if (would_bypass and cf_pnl > 0) else 0.0,
        "adverse_loss_bp": -cf_pnl if (would_bypass and cf_pnl < 0) else 0.0,
    })

df_sim = pd.DataFrame(simulation_results)
print(f"Successfully simulated {len(df_sim)} episodes.")

# Breakdown by Opportunity Cost vs Saved Capital
opp_subset = df_sim[df_sim["cf_pnl_30s"] > 0]
sav_subset = df_sim[df_sim["cf_pnl_30s"] < 0]

opp_total = len(opp_subset)
opp_bypassed = len(opp_subset[opp_subset["would_bypass_veto"]])
opp_bypass_rate = (opp_bypassed / opp_total * 100.0) if opp_total else 0.0
opp_recovered_bp = opp_subset[opp_subset["would_bypass_veto"]]["cf_pnl_30s"].sum()

sav_total = len(sav_subset)
sav_bypassed = len(sav_subset[sav_subset["would_bypass_veto"]]) # false bypass
sav_correctly_vetoed = sav_total - sav_bypassed
sav_veto_hold_rate = (sav_correctly_vetoed / sav_total * 100.0) if sav_total else 0.0
sav_leak_loss_bp = abs(sav_subset[sav_subset["would_bypass_veto"]]["cf_pnl_30s"].sum())

net_gain_bp = opp_recovered_bp - sav_leak_loss_bp

print("\n=========================================================================================")
print("FAKE BREAKOUT VETO BYPASS SIMULATION RESULTS (Liquidity Truth Layer)")
print("=========================================================================================")
print(f"1. Opportunity Cost Recovery (本来勝ちトレードの奪還):")
print(f"   • Total Opportunities: {opp_total} episodes")
print(f"   • Successfully Bypassed: {opp_bypassed} / {opp_total} ({opp_bypass_rate:.1f}%)")
print(f"   • Total Profit Recovered: +{opp_recovered_bp:.1f} bp (Avg: +{opp_recovered_bp/opp_bypassed:.2f} bp/trade)")
print(f"\n2. Saved Capital Defense (反転下落トレードの遮断維持):")
print(f"   • Total Danger Episodes: {sav_total} episodes")
print(f"   • Correctly Vetoed (Saved): {sav_correctly_vetoed} / {sav_total} ({sav_veto_hold_rate:.1f}%)")
print(f"   • Leakage Loss (False Bypass): -{sav_leak_loss_bp:.1f} bp")
print(f"\n3. Net Strategy PnL Impact:")
print(f"   • NET GAIN: +{net_gain_bp:.1f} bp (回収利益 - 漏洩損失)")
print(f"   • Profit Factor: {opp_recovered_bp / (sav_leak_loss_bp + 1e-5):.2f}")

# Save JSON
out_summary = {
    "sample_size": len(df_sim),
    "opportunity_recovery": {
        "total": opp_total,
        "bypassed": opp_bypassed,
        "bypass_rate_pct": round(opp_bypass_rate, 1),
        "recovered_profit_bp": round(float(opp_recovered_bp), 2)
    },
    "danger_defense": {
        "total": sav_total,
        "correctly_vetoed": sav_correctly_vetoed,
        "veto_hold_rate_pct": round(sav_veto_hold_rate, 1),
        "leakage_loss_bp": round(float(sav_leak_loss_bp), 2)
    },
    "net_gain_bp": round(float(net_gain_bp), 2),
    "profit_factor": round(float(opp_recovered_bp / (sav_leak_loss_bp + 1e-5)), 2)
}
with open(OUT_JSON, "w") as f:
    json.dump(out_summary, f, indent=2)

# Visualization
fig, axes = plt.subplots(1, 2, figsize=(15, 6))

# Plot 1: Recovery vs Leakage bar chart
ax1 = axes[0]
bars1 = ax1.bar(["Recovered Profit\n(From Opportunity Cost)", "Leakage Loss\n(From Dangerous Dip)", "NET STRATEGY GAIN\n(Pure Alpha)"], 
        [opp_recovered_bp, -sav_leak_loss_bp, net_gain_bp], 
        color=["deepskyblue", "crimson", "limegreen"], width=0.45, edgecolor="black")
ax1.set_ylabel("PnL Impact (bp)", fontsize=11)
ax1.axhline(0, color="gray", linestyle=":", alpha=0.7)
ax1.set_title(f"Liquidity Truth Layer Veto Bypass PnL Impact\nNet Gain: +{net_gain_bp:.1f} bp (Profit Factor: {out_summary['profit_factor']:.2f})", fontsize=12, fontweight="bold")
ax1.grid(True, linestyle=":", alpha=0.6)
for bar in bars1:
    y = bar.get_height()
    va = "bottom" if y >= 0 else "top"
    ax1.text(bar.get_x() + bar.get_width()/2.0, y + (10 if y>=0 else -20), f"{y:+.1f}bp", ha="center", va=va, fontsize=11, weight="bold")

# Plot 2: Scatter plot of Bypassed vs Vetoed Episodes
ax2 = axes[1]
bypassed_df = df_sim[df_sim["would_bypass_veto"]]
vetoed_df = df_sim[~df_sim["would_bypass_veto"]]

ax2.scatter(bypassed_df["cushion"], bypassed_df["cf_pnl_30s"], color="deepskyblue", alpha=0.7, s=70, label=f"Bypassed by Shield (N={len(bypassed_df)})")
ax2.scatter(vetoed_df["cushion"], vetoed_df["cf_pnl_30s"], color="crimson", alpha=0.5, s=70, marker="x", label=f"Veto Maintained (N={len(vetoed_df)})")

ax2.axvline(21.0, color="orange", linestyle="--", linewidth=1.5, label="Cushion Floor (21 BTC)")
ax2.axhline(0.0, color="gray", linestyle=":", alpha=0.7)
ax2.set_xlabel("Orderbook Cushion Depth (BTC)", fontsize=11)
ax2.set_ylabel("30s Counterfactual PnL (bp)", fontsize=11)
ax2.set_title("Veto Bypass vs Veto Maintained by Cushion Depth", fontsize=12, fontweight="bold")
ax2.grid(True, linestyle=":", alpha=0.6)
ax2.legend(loc="upper left", fontsize=9)

plt.tight_layout()
plt.savefig(OUT_PLOT, dpi=160)
print(f"Saved simulation plot to {OUT_PLOT}")
