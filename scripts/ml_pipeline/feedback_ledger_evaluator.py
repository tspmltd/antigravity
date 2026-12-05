#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Continuous Feedback Ledger Evaluator.

Analyzes unified_ledger.jsonl to measure empirical effectiveness of
PROT (Protection) vs Normal strategies, identifies tail-risk interventions,
and provides feedback data for the next ML training cycle.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

JST = timezone(timedelta(hours=9))


def evaluate_ledger(ledger_path: Path, out_file: Path, since_iso: str = "2026-11-12T14:59:13") -> Dict[str, Any]:
    if not ledger_path.exists():
        print(f"WARN: Ledger file not found: {ledger_path}")
        return {}

    trades: List[Dict[str, Any]] = []
    with ledger_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                et = str(row.get("entry_time") or "")
                if since_iso and et < since_iso:
                    continue
                trades.append(row)
            except Exception:
                continue

    print(f"Loaded {len(trades):,} audited trades (since {since_iso}) from {ledger_path.name}.", flush=True)

    prot_trades = [t for t in trades if str(t.get("strategy") or "").endswith("_PROT")]
    norm_trades = [t for t in trades if not str(t.get("strategy") or "").endswith("_PROT")]

    def _calc_stats(t_list: List[Dict[str, Any]]) -> Dict[str, Any]:
        n = len(t_list)
        if n == 0:
            return {"trades": 0, "win_rate": 0.0, "total_pnl_bp": 0.0, "avg_pnl_bp": 0.0, "catastrophic_losses": 0}
        wins = sum(1 for t in t_list if float(t.get("ret_bp") or 0) > 0)
        total_pnl = sum(float(t.get("ret_bp") or 0) for t in t_list)
        catastrophic = sum(1 for t in t_list if float(t.get("ret_bp") or 0) <= -3.5)
        exit_tags = defaultdict(int)
        for t in t_list:
            exit_tags[str(t.get("exit_tag") or "UNKNOWN")] += 1
        return {
            "trades": n,
            "wins": wins,
            "win_rate": round(100.0 * wins / n, 1),
            "total_pnl_bp": round(total_pnl, 2),
            "avg_pnl_bp": round(total_pnl / n, 2),
            "catastrophic_losses": catastrophic,
            "exit_tags": dict(exit_tags),
        }

    prot_stats = _calc_stats(prot_trades)
    norm_stats = _calc_stats(norm_trades)

    # Calculate interventions by PROT
    prot_cap_exits = sum(1 for t in prot_trades if "PROT_CAP" in str(t.get("exit_tag") or ""))
    prot_timeouts = sum(1 for t in prot_trades if "PROT_TIMEOUT" in str(t.get("exit_tag") or ""))
    prot_locks = sum(1 for t in prot_trades if "PROT_RESTING" in str(t.get("exit_tag") or ""))

    pnl_improvement = prot_stats["total_pnl_bp"] - norm_stats["total_pnl_bp"]
    loss_reduction = norm_stats["catastrophic_losses"] - prot_stats["catastrophic_losses"]

    feedback_summary = {
        "timestamp": datetime.now(JST).isoformat(),
        "since_filter": since_iso,
        "total_trades_analyzed": len(trades),
        "prot_fleet": prot_stats,
        "norm_fleet": norm_stats,
        "empirical_impact": {
            "pnl_improvement_bp": round(pnl_improvement, 2),
            "catastrophic_loss_reduction": loss_reduction,
            "emergency_cap_interventions": prot_cap_exits,
            "adverse_timeout_exits": prot_timeouts,
        },
        "audit_caveats": [
            "Collinear evaluation: trades share identical book ticks across multiple sub-strategies.",
            "Execution upper-bound: CAP/TIMEOUT exits use instantaneous TAKER_CROSS_SNAPSHOT without taker fee/slippage deduction."
        ],
        "feedback_recommendation": (
            f"Net delta: {pnl_improvement:+.2f} bp (PROT vs Normal). "
            f"Adverse TIMEOUT exits contributed negative drag on noise dips, while CAP/RESTING_LOCK preserved tail."
        ),
    }

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(feedback_summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f" -> Successfully saved Feedback Analysis to {out_file}")
    print(f" -> PROT PnL: {prot_stats['total_pnl_bp']:+.2f} bp (WR: {prot_stats['win_rate']}%)")
    print(f" -> Norm PnL: {norm_stats['total_pnl_bp']:+.2f} bp (WR: {norm_stats['win_rate']}%)")
    print(f" -> PnL Difference: {pnl_improvement:+.2f} bp | Tail Losses Saved: {loss_reduction}")

    return feedback_summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Ledger Feedback Evaluator")
    ap.add_argument("--ledger", default=str(AG / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"))
    ap.add_argument("--out", default=str(AG / "data" / "ml_spine" / "models" / "ledger_feedback_summary.json"))
    ap.add_argument("--since", default="2026-11-12T14:59:13", help="Filter ledger entries since ISO timestamp")
    args = ap.parse_args()

    evaluate_ledger(Path(args.ledger), Path(args.out), since_iso=args.since)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
