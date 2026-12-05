#!/usr/bin/env python3
"""
Daily TF2B_10.15 Paper Lane Performance Aggregator (CSR-594)
============================================================
Tracks:
- PnL (bp)
- Profit Factor (PF)
- Max Drawdown (MDD bp)
- Timeout Ratio (%)
"""

import os
import json
from datetime import datetime, timezone, timedelta
from collections import Counter
from typing import Dict, Any, List

AUDIT_FILE = "/home/azureuser/antigravity/data/mm_research/paper_audit_peg2.jsonl"
OUT_FILE = "/home/azureuser/antigravity/data/mm_research/tf2b_paper_daily_summary.json"
JST = timezone(timedelta(hours=9))


def load_trades() -> List[Dict[str, Any]]:
    trades = []
    if not os.path.exists(AUDIT_FILE):
        return []
    with open(AUDIT_FILE, "r", encoding="utf-8") as f:
        for line in f:
            if "POSITION_EXIT" in line:
                try:
                    trades.append(json.loads(line)["data"])
                except Exception:
                    pass
    return trades


def evaluate_window(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not trades:
        return {
            "trades": 0,
            "pnl_bp": 0.0,
            "pf": 0.0,
            "mdd_bp": 0.0,
            "timeout_ratio_pct": 0.0,
            "win_rate_pct": 0.0,
        }

    pnls = [float(t.get("pnl_bp", 0.0)) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    reasons = Counter(t.get("exit_reason") for t in trades)

    tot_pnl = sum(pnls)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else 999.0

    # MDD calculation
    cum = 0.0
    peak = 0.0
    mdd = 0.0
    for p in pnls:
        cum += p
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > mdd:
            mdd = dd

    n_total = len(trades)
    timeout_cnt = reasons.get("MAX_HOLD_TIMEOUT", 0)
    timeout_ratio = round((timeout_cnt / n_total) * 100.0, 1)
    win_rate = round((len(wins) / n_total) * 100.0, 1)

    return {
        "trades": n_total,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": win_rate,
        "pnl_bp": round(tot_pnl, 2),
        "gross_profit_bp": round(gross_win, 2),
        "gross_loss_bp": round(gross_loss, 2),
        "pf": pf,
        "mdd_bp": round(mdd, 2),
        "timeout_count": timeout_cnt,
        "timeout_ratio_pct": timeout_ratio,
        "reasons": dict(reasons),
    }


def run_daily_summary():
    trades = load_trades()
    now_jst = datetime.now(JST)
    today_str = now_jst.strftime("%Y-%m-%d")

    # Group by date
    by_day = {}
    for t in trades:
        dt = datetime.fromtimestamp(t.get("entry_time", 0), JST)
        d_str = dt.strftime("%Y-%m-%d")
        by_day.setdefault(d_str, []).append(t)

    daily_results = {}
    for d_str, d_trades in by_day.items():
        daily_results[d_str] = evaluate_window(d_trades)

    # Active window (since 2026-10-15)
    recent_trades = [t for t in trades if datetime.fromtimestamp(t.get("entry_time", 0), JST).strftime("%Y-%m-%d") >= "2026-10-15"]
    cumulative = evaluate_window(recent_trades)

    payload = {
        "updated_at_jst": now_jst.strftime("%Y-%m-%d %H:%M:%S JST"),
        "today_stats": daily_results.get(today_str, evaluate_window([])),
        "cumulative_since_1015": cumulative,
        "history_by_day": daily_results,
    }

    os.makedirs(os.path.dirname(OUT_FILE), exist_ok=True)
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)

    print(f"=== TF2B_10.15 Paper Summary ({today_str}) ===")
    t_today = payload["today_stats"]
    print(f"PnL: {t_today['pnl_bp']:+.2f} bp")
    print(f"PF: {t_today['pf']:.2f}")
    print(f"MDD: -{t_today['mdd_bp']:.2f} bp")
    print(f"Timeout比率: {t_today['timeout_ratio_pct']:.1f}% ({t_today.get('timeout_count', 0)}/{t_today['trades']}件)")
    print(f"Saved to {OUT_FILE}")


if __name__ == "__main__":
    run_daily_summary()
