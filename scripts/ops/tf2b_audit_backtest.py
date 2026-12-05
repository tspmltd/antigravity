#!/usr/bin/env python3
"""TF2B Board Auditor Offline Simulation (Step 1).

Evaluates whether pre-entry board context (flow, micro-price dev, cancel/refill, past return)
can filter out 'mom_dead' exits while retaining 'fade_tp' wins.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

JST = timezone(timedelta(hours=9))
BASE_DIR = Path("/home/azureuser/antigravity")
OBS_FILE = BASE_DIR / "data/tf2bp_shadow/observations/date=2026-10-12/observations.jsonl"
LOG_FILE = BASE_DIR / "logs/dryrun_umm_tf2bp_24h.log"

def load_observations(obs_path: Path) -> List[Dict[str, Any]]:
    obs = []
    if not obs_path.exists():
        return obs
    with open(obs_path, "r", encoding="utf-8") as f:
        for line in f:
            d = json.loads(line)
            dt = datetime.strptime(d["timestamp"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=JST)
            d["epoch"] = dt.timestamp()
            obs.append(d)
    obs.sort(key=lambda x: x["epoch"])
    return obs

def load_trades(log_path: Path) -> List[Dict[str, Any]]:
    entry_re = re.compile(r"\[(.*?)\] \[TF2B_10_10\] 📥 新規エントリー: BUY @ ¥([0-9,]+) \((.*?)\)")
    exit_re = re.compile(r"\[(.*?)\] \[TF2B_10_10\] 📤 エグジット/キャンセル \(exit\): PnL: ([+-]?[0-9.]+)円 \(([+-]?[0-9.]+)bp\) @ ¥([0-9,]+) \((.*?)\)")
    
    trades = []
    current = None
    with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            m_entry = entry_re.search(line)
            if m_entry:
                dt = datetime.strptime(m_entry.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST)
                current = {
                    "entry_time": m_entry.group(1),
                    "entry_epoch": dt.timestamp(),
                    "entry_px": float(m_entry.group(2).replace(",", "")),
                    "entry_reason": m_entry.group(3),
                }
            m_exit = exit_re.search(line)
            if m_exit and current:
                trades.append({
                    **current,
                    "exit_time": m_exit.group(1),
                    "pnl_bp": float(m_exit.group(3)),
                    "exit_reason": m_exit.group(5),
                })
                current = None
    return trades

class BoardAuditorRule:
    """Mock rule-based heuristics representing HydraFusion Auditor judgment.
    
    Criteria for Approval:
    1. Past trend not heavily downtrending: past_mid_return_60s_bp > -1.0 bp
    2. Absorption / Flow confirmation: not heavy persistent sell dump (flow_delta180 > -0.50 or p60 > +1.0)
    3. Not severe micro-price discount under mid (avoiding falling knife spoofing)
    """
    @staticmethod
    def audit(context_obs: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not context_obs:
            return {"approved": False, "score": 0, "reason": "NO_CONTEXT"}
            
        last = context_obs[-1]
        p60 = last.get("past_mid_return_60s_bp", 0.0) or 0.0
        p180 = last.get("past_mid_return_180s_bp", 0.0) or 0.0
        flow180 = last.get("flow_delta180", 0.0) or 0.0
        micro_dev = last.get("micro_dev", 0.0) or 0.0
        
        # 1. Falling Knife / Momentum Dead indicator:
        # If past 60s is clearly negative and past 180s is strongly negative -> high risk of momentum stall
        falling_knife = (p60 < -1.0 and p180 < -2.0)
        
        # 2. Heavy sell flow with negative trend:
        sell_dump = (flow180 < -0.40 and p60 < 0.0)
        
        # 3. Micro price discount:
        heavy_discount = (micro_dev < -800.0)
        
        reasons = []
        if falling_knife: reasons.append(f"FALLING_KNIFE(p60={p60:.1f}, p180={p180:.1f})")
        if sell_dump: reasons.append(f"SELL_DUMP(flow180={flow180:.2f})")
        if heavy_discount: reasons.append(f"MICRO_DISCOUNT(dev={micro_dev:.0f})")
        
        approved = len(reasons) == 0
        confidence = 90 if approved else 25
        
        return {
            "approved": approved,
            "confidence": confidence,
            "reasons": reasons,
            "p60": p60,
            "p180": p180,
            "flow180": flow180,
            "micro_dev": micro_dev
        }

def main():
    obs = load_observations(OBS_FILE)
    trades = load_trades(LOG_FILE)
    
    print(f"Loaded {len(obs)} observations and {len(trades)} trades.")
    print("=" * 100)
    print(f"{'Trade Time':<19} | {'Exit':<8} | {'PnL (bp)':>8} | {'Auditor Verdict':<10} | {'Reasons / Context':<45}")
    print("-" * 100)
    
    audited_trades = []
    
    for t in trades:
        sub = [o for o in obs if t["entry_epoch"] - 120.0 <= o["epoch"] <= t["entry_epoch"]]
        if not sub:
            continue
            
        verdict = BoardAuditorRule.audit(sub)
        audited_trades.append({**t, "verdict": verdict})
        
        verdict_str = "🟢 PASS" if verdict["approved"] else "🔴 REJECT"
        reason_str = ", ".join(verdict["reasons"]) if verdict["reasons"] else f"p60={verdict['p60']:+.1f}bp, flow={verdict['flow180']:+.2f}"
        print(f"{t['entry_time']:<19} | {t['exit_reason']:<8} | {t['pnl_bp']:>+7.2f}bp | {verdict_str:<10} | {reason_str:<45}")
        
    print("=" * 100)
    
    # Statistical analysis of Auditor
    total = len(audited_trades)
    mom_dead_total = sum(1 for t in audited_trades if t["exit_reason"] == "mom_dead")
    fade_tp_total = sum(1 for t in audited_trades if t["exit_reason"] == "fade_tp")
    
    pass_trades = [t for t in audited_trades if t["verdict"]["approved"]]
    reject_trades = [t for t in audited_trades if not t["verdict"]["approved"]]
    
    mom_dead_rejected = sum(1 for t in reject_trades if t["exit_reason"] == "mom_dead")
    fade_tp_passed = sum(1 for t in pass_trades if t["exit_reason"] == "fade_tp")
    fade_tp_rejected = sum(1 for t in reject_trades if t["exit_reason"] == "fade_tp")
    
    raw_pnl = sum(t["pnl_bp"] for t in audited_trades)
    audited_pnl = sum(t["pnl_bp"] for t in pass_trades)
    
    print("\n[Auditor Performance Summary]")
    print(f"Total Evaluated Trades:       {total}")
    print(f"  Raw Total PnL:              {raw_pnl:+.2f} bp")
    print(f"  Audited Total PnL:          {audited_pnl:+.2f} bp  ({audited_pnl - raw_pnl:+.2f} bp 改善)")
    print(f"mom_dead (失速) 排除率:        {mom_dead_rejected} / {mom_dead_total} ({mom_dead_rejected/mom_dead_total*100:.1f}%)")
    print(f"fade_tp (利確) 保持率:        {fade_tp_passed} / {fade_tp_total} ({fade_tp_passed/fade_tp_total*100:.1f}%)")
    print(f"誤却下された利確 (False Reject): {fade_tp_rejected} 件")

if __name__ == "__main__":
    main()
