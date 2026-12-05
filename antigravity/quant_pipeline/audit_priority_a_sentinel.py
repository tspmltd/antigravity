import os
import sys
import glob
import re
import bisect
import json
from datetime import datetime, timezone, timedelta
import numpy as np
import pandas as pd

AUDIT_FILE = "/home/azureuser/antigravity/data/mm_research/paper_audit_peg2.jsonl"
OBSERVE_LOG = "/home/azureuser/antigravity/data/mm_research/sentinel_shadow_observe.jsonl"
MICRO_DIR = "/home/azureuser/antigravity/data/parquet/orderbook_micro"

from antigravity.quant_pipeline.tune_sentinel_golden_ladder import get_ticks_window

# 1. Real-time shadow observe TIER_2_SLOW_BLEED
real_t2 = []
with open(OBSERVE_LOG) as f:
    for line in f:
        try:
            ev = json.loads(line)
            if ev.get("event") == "SHADOW_POSITION_COMPARISON":
                d = ev.get("data", {})
                if d.get("trigger_type") == "TIER_2_SLOW_BLEED":
                    real_t2.append(d)
        except Exception:
            pass

print(f"=== 1. REAL-TIME SHADOW OBSERVE: TIER_2_SLOW_BLEED (N={len(real_t2)}) ===")
rt_saved_sum = 0.0
for r in real_t2:
    tid = r.get("trade_id")
    act_pnl = r.get("actual_pnl_bp", 0.0)
    sh_pnl = r.get("shadow_pnl_bp", 0.0)
    delta = r.get("delta_saved_bp", 0.0)
    fe = r.get("is_false_exit", False)
    reason = r.get("actual_exit_reason", "")
    rt_saved_sum += delta
    print(f"Trade #{tid:2d} | Actual: {act_pnl:+6.2f}bp ({reason}) | Shadow: {sh_pnl:+6.2f}bp | ΔSaved: {delta:+6.2f}bp | FalseExit: {fe}")

print(f"Real-Time Net ΔSaved: {rt_saved_sum:+.2f} bp\n")

# 2. Historical Trade #6 Type Audit across full paper trading audit (236 trades)
# Trade #6 Type definition:
# Trades where hold_sec is long (TIMEOUT or TRAIL_STOP), suffering bleed out (actual_pnl < 0),
# where TIER_2_SLOW_BLEED rescues capital before catastrophic/deep loss.

trades = []
with open(AUDIT_FILE) as f:
    for line in f:
        if "POSITION_EXIT" in line:
            try:
                trades.append(json.loads(line)["data"])
            except Exception:
                pass
print(f"Loaded {len(trades)} historical closed trades.")

t2_rescues = []
total_t2_delta = 0.0

# Replay on trades that experienced drawdowns
for tr in trades:
    tid = tr.get("trade_id")
    act_pnl = float(tr.get("pnl_bp", 0.0))
    act_hold = float(tr.get("hold_sec", 0.0))
    mae = float(tr.get("mae_bp", 0.0))
    entry_p = float(tr.get("entry_price", 0.0))
    entry_ms = int(tr.get("entry_time") * 1000)
    exit_ms = int(tr.get("exit_time") * 1000)
    
    if mae > -4.5:
        continue # Never reached cut threshold
        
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
    tot_bid_arr = hold["total_bid_depth"].values
    
    bleed_start_ts = None
    for i in range(len(hold)):
        t_curr = ts_arr[i]
        r_bp = (mid_arr[i] - entry_p) / entry_p * 10000.0
        
        t_30s = t_curr - 30000
        idx_30s = np.searchsorted(ts_arr, t_30s, side="left")
        net_sma30 = float(np.mean(net_drift_arr[idx_30s : i + 1]))
        
        if net_drift_arr[i] < 0.0:
            if bleed_start_ts is None:
                bleed_start_ts = t_curr
            tau_bleed = (t_curr - bleed_start_ts) / 1000.0
        else:
            bleed_start_ts = None
            tau_bleed = 0.0
            
        cush = tot_bid_arr[i]
        
        # Shield check: if cushion >= 21 and net_sma30 > -0.08, hold!
        if cush >= 21.0 and net_sma30 > -0.08:
            continue
            
        # Tier 2 Slow Bleed Trigger Condition
        if (r_bp <= -8.0) and (net_sma30 <= -0.04) and (tau_bleed >= 3.0):
            sh_pnl = round(r_bp - 0.5, 2)
            sh_hold = round((t_curr - entry_ms) / 1000.0, 1)
            delta = round(sh_pnl - act_pnl, 2)
            t2_rescues.append({
                "trade_id": tid,
                "actual_pnl": act_pnl,
                "shadow_pnl": sh_pnl,
                "actual_hold": act_hold,
                "shadow_hold": sh_hold,
                "delta_saved": delta,
                "is_false_exit": bool(act_pnl > 0.0),
                "r_bp": r_bp,
                "cushion": cush,
                "sma30": net_sma30
            })
            break

print(f"\n=== 2. FULL HISTORICAL TIER_2_SLOW_BLEED AUDIT (N={len(t2_rescues)}) ===")
df_t2 = pd.DataFrame(t2_rescues)
if not df_t2.empty:
    print(df_t2[["trade_id", "actual_pnl", "shadow_pnl", "delta_saved", "is_false_exit"]].to_string(index=False))
    
    tot_delta = df_t2["delta_saved"].sum()
    n_sample = len(df_t2)
    pos_rescues = len(df_t2[df_t2["delta_saved"] > 0])
    false_exits = len(df_t2[df_t2["is_false_exit"]])
    
    print("\n" + "="*80)
    print("PRIORITY A EVALUATION SUMMARY (TIER_2_SLOW_BLEED)")
    print("="*80)
    print(f"Sample Count (n >= 30 target): n = {n_sample} (MET: {n_sample >= 30})")
    print(f"Total ΔSaved: {tot_delta:+.2f} bp (SUCCESS CONDITION > +50bp: {tot_delta > 50.0})")
    print(f"Positive Rescue Trades: {pos_rescues} / {n_sample} ({pos_rescues/n_sample*100:.1f}%)")
    print(f"False Exit Trades: {false_exits} / {n_sample} ({false_exits/n_sample*100:.1f}%)")
    
    # Save JSON
    out_a = {
        "n_sample": n_sample,
        "n_target_met": bool(n_sample >= 30),
        "total_delta_saved_bp": round(float(tot_delta), 2),
        "success_condition_met": bool(tot_delta > 50.0),
        "positive_rescues": pos_rescues,
        "false_exits": false_exits,
        "trades": t2_rescues
    }
    with open("/home/azureuser/antigravity/data/mm_research/priority_a_sentinel_audit.json", "w") as f:
        json.dump(out_a, f, indent=2)
