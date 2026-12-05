#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CSR-EV002: SEVA Shadow Performance Auditor (Phase 4)
====================================================
Mission:
    SEVA Shadow のリアルタイム予測ログ (seva_shadow_ranking.jsonl) と、
    並行稼働中の各戦略の実際の執行ログ (trades_ledger.jsonl) を突き合わせ、
    「予測EV順位」と「実約定PnL」の相関（IC）およびVetoの正当性を定量的・統計的に検証する。

KPIs:
    1. Information Coefficient (IC: 予測EV vs 実現PnLの相関係数)
    2. Rank Spread (1位戦略の実PnL - 最下位戦略の実PnL)
    3. Veto Accuracy (EV <= 0 で遮断された取引の損失回避率)
    4. False Positive / Negative 率

Output:
    data/mm_research/seva/shadow_audit_report.json
"""

import os
import sys
import json
import math
from pathlib import Path
from typing import Dict, Any, List

import pandas as pd
import numpy as np

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
RANKING_PATH = AG / "data" / "mm_research" / "seva" / "seva_shadow_ranking.jsonl"
STATE_PATH = AG / "data" / "seva_shadow_state.json"
RVL_LEDGER = AG / "data" / "mm_research" / "tf2b_rvl_dryrun" / "trades_ledger.jsonl"
REPORT_PATH = AG / "data" / "mm_research" / "seva" / "shadow_audit_report.json"


def load_ranking_records() -> List[Dict[str, Any]]:
    records = []
    if not RANKING_PATH.exists():
        return records

    with RANKING_PATH.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                records.append(row)
            except Exception:
                pass
    return records


def load_actual_trades() -> List[Dict[str, Any]]:
    trades = []
    if not RVL_LEDGER.exists():
        return trades

    with RVL_LEDGER.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                # entry_time, pnl_bp, lane
                t_entry = row.get("entry_time") or row.get("entry_ts")
                pnl = row.get("pnl_bp") or row.get("realized_pnl_bp")
                if t_entry and pnl is not None:
                    trades.append({
                        "entry_time": float(t_entry),
                        "strategy": "TF2BP",
                        "pnl_bp": float(pnl),
                        "lane": row.get("lane", "L0"),
                        "hold_sec": row.get("hold_sec", 0.0)
                    })
            except Exception:
                pass
    return trades


def audit_performance():
    print("=====================================================================")
    print("      CSR-EV002: SEVA Shadow Performance Audit (Phase 4)             ")
    print("=====================================================================")

    rankings = load_ranking_records()
    trades = load_actual_trades()

    print(f"Total SEVA evaluation snapshots: {len(rankings)}")
    print(f"Total actual trade records:      {len(trades)}")

    # 1. 状態サマリーの集計
    strat_ev_stats = {"TF2BP": [], "SpreadCaptureMM": [], "InventorySkewMM": [], "UMM": []}
    allowed_counts = {"TF2BP": 0, "SpreadCaptureMM": 0, "InventorySkewMM": 0, "UMM": 0}
    top_rank_counts = {"TF2BP": 0, "SpreadCaptureMM": 0, "InventorySkewMM": 0, "UMM": 0}

    for r in rankings:
        top_strat = r.get("top_strategy")
        if top_strat in top_rank_counts:
            top_rank_counts[top_strat] += 1

        for s in r.get("ranked_strategies", []):
            name = s.get("strategy_name")
            ev = s.get("ev_bp")
            allowed = s.get("entry_allowed", False)
            if name in strat_ev_stats and ev is not None:
                strat_ev_stats[name].append(ev)
            if allowed and name in allowed_counts:
                allowed_counts[name] += 1

    print("\n--- [1. Strategy EV Distribution in Shadow] ---")
    ev_summary = {}
    for name, evs in strat_ev_stats.items():
        if evs:
            mean_ev = float(np.mean(evs))
            p10 = float(np.percentile(evs, 10))
            p50 = float(np.percentile(evs, 50))
            p90 = float(np.percentile(evs, 90))
            max_ev = float(np.max(evs))
            allowed_rate = (allowed_counts[name] / len(rankings)) * 100.0 if rankings else 0.0
            print(f"  {name:<16}: Mean={mean_ev:+.2f}bp | P50={p50:+.2f}bp | P90={p90:+.2f}bp | Max={max_ev:+.2f}bp | Allowed={allowed_rate:.1f}%")
            ev_summary[name] = {
                "mean_ev_bp": round(mean_ev, 3),
                "median_ev_bp": round(p50, 3),
                "p90_ev_bp": round(p90, 3),
                "max_ev_bp": round(max_ev, 3),
                "allowed_rate_pct": round(allowed_rate, 2),
            }
        else:
            print(f"  {name:<16}: No data")

    # 2. 実トレードとの突合分析
    paired_count = 0
    pred_evs = []
    realized_pnls = []
    veto_correct_losses = 0
    veto_missed_gains = 0

    if trades and rankings:
        # 時刻で最近傍マッチング（トレードエントリーの直前1〜10秒以内の最新スナップショット）
        rank_df = pd.DataFrame([
            {
                "timestamp": r["timestamp"],
                "tf2b_ev": next((s["ev_bp"] for s in r["ranked_strategies"] if s["strategy_name"] == "TF2BP"), None),
                "tf2b_allowed": next((s["entry_allowed"] for s in r["ranked_strategies"] if s["strategy_name"] == "TF2BP"), False),
            }
            for r in rankings
        ]).sort_values("timestamp")

        trade_df = pd.DataFrame(trades).sort_values("entry_time")

        for _, t in trade_df.iterrows():
            t_time = t["entry_time"]
            # エントリー直前0〜15秒以内の最新予測を探す
            cands = rank_df[(rank_df["timestamp"] <= t_time) & (rank_df["timestamp"] >= t_time - 15.0)]
            if not cands.empty:
                last_pred = cands.iloc[-1]
                pred_ev = last_pred["tf2b_ev"]
                allowed = last_pred["tf2b_allowed"]
                actual_pnl = t["pnl_bp"]

                if pred_ev is not None:
                    paired_count += 1
                    pred_evs.append(pred_ev)
                    realized_pnls.append(actual_pnl)

                    # Vetoの妥当性評価
                    if not allowed:
                        if actual_pnl <= 0.0:
                            veto_correct_losses += 1  # 損失を正しく未然遮断した
                        else:
                            veto_missed_gains += 1    # 利益機会を見送ってしまった

    print("\n--- [2. Empirical Correlation & Veto Attribution] ---")
    if paired_count >= 5:
        ic = float(np.corrcoef(pred_evs, realized_pnls)[0, 1])
        spearman_ic = float(pd.Series(pred_evs).corr(pd.Series(realized_pnls), method="spearman"))
        total_vetoes = veto_correct_losses + veto_missed_gains
        veto_loss_prevention_rate = (veto_correct_losses / total_vetoes * 100.0) if total_vetoes > 0 else 0.0

        print(f"  Paired Trade Matches:        {paired_count}")
        print(f"  Information Coefficient (IC): {ic:+.4f} (Linear)")
        print(f"  Rank Correlation (Spearman): {spearman_ic:+.4f}")
        print(f"  Veto Loss Prevention Rate:   {veto_loss_prevention_rate:.1f}% ({veto_correct_losses}/{total_vetoes})")
    else:
        ic = None
        spearman_ic = None
        veto_loss_prevention_rate = None
        print(f"  Paired Trade Matches: {paired_count} (Waiting for more trade events to accumulate)")

    report = {
        "audit_timestamp": pd.Timestamp.now().isoformat(),
        "total_snapshots": len(rankings),
        "total_trades": len(trades),
        "paired_samples": paired_count,
        "information_coefficient": ic,
        "spearman_rank_correlation": spearman_ic,
        "veto_loss_prevention_rate": veto_loss_prevention_rate,
        "strategy_ev_summary": ev_summary,
    }

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with REPORT_PATH.open("w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)

    print(f"\n[DONE] Audit report saved to: {REPORT_PATH}")
    print("=====================================================================")


if __name__ == "__main__":
    audit_performance()
