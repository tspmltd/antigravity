#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Notify Self-Improving MLOps & Feature Discovery Report to Discord."""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

DEFAULT_WEBHOOK = "https://discord.com/api/webhooks/1486980493063749722/e4REYO2Fvy8PoVXvcBRrZEc7lTWDzCLwJovisjk5GJIvXUjUsGlvsrDjwMygwBYMFtI9"
METRICS_FILE = AG / "data" / "ml_spine" / "models" / "latest_model_metrics.json"
FEEDBACK_FILE = AG / "data" / "ml_spine" / "models" / "ledger_feedback_summary.json"

JST = timezone(timedelta(hours=9))


def send_mlops_report(webhook_url: str = DEFAULT_WEBHOOK) -> bool:
    if not METRICS_FILE.exists():
        print(f"WARN: Metrics file not found: {METRICS_FILE}")
        return False

    with METRICS_FILE.open("r", encoding="utf-8") as f:
        metrics = json.load(f)

    feedback = {}
    if FEEDBACK_FILE.exists():
        with FEEDBACK_FILE.open("r", encoding="utf-8") as f:
            feedback = json.load(f)

    now_jst = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")

    m = metrics.get("metrics", {})
    roc_auc = m.get("roc_auc", 0.0)
    pr_auc = m.get("pr_auc", 0.0)
    test_prec = m.get("test_precision_pct", 0.0)
    test_rec = m.get("test_recall_pct", 0.0)
    eval_th = m.get("eval_threshold", 0.0)

    # Build Top 8 Feature Importance Ranking
    rankings = metrics.get("feature_rankings", [])
    rank_lines = ["Rank Feature          Gain%   Splits"]
    rank_lines.append("-" * 38)
    for i, r in enumerate(rankings[:8], 1):
        f_name = (r["feature"][:16]).ljust(16)
        gain_str = f"{r['gain_pct']:.1f}%".rjust(6)
        splits_str = str(r["split_count"]).rjust(5)
        rank_lines.append(f"#{i:02d}  {f_name} {gain_str} {splits_str}")
    rank_code = "```\n" + "\n".join(rank_lines) + "\n```"

    # Feedback summary from ledger
    fb_lines = []
    if feedback:
        emp = feedback.get("empirical_impact", {})
        pnl_diff = emp.get("pnl_improvement_bp", 0.0)
        cap_hits = emp.get("emergency_cap_interventions", 0)
        timeout_hits = emp.get("adverse_timeout_exits", 0)
        p_stat = feedback.get("prot_fleet", {})
        n_stat = feedback.get("norm_fleet", {})
        n_trades = feedback.get("total_trades_analyzed", 0)
        diff_status = "PROT優勢 (+)" if pnl_diff > 0 else "Normal優勢 (-)"

        fb_lines.append(f"• 🛡️ **PROT vs Normal 差分:** **{pnl_diff:+.2f} bp** [{diff_status}] (計{n_trades}戦)")
        fb_lines.append(f"  • PROT: `{p_stat.get('total_pnl_bp', 0):+.2f}bp` (WR {p_stat.get('win_rate', 0)}%)")
        fb_lines.append(f"  • Normal: `{n_stat.get('total_pnl_bp', 0):+.2f}bp` (WR {n_stat.get('win_rate', 0)}%)")
        fb_lines.append(f"• 🚨 **介入内訳:** CAP即時成行={cap_hits}回, TIMEOUT成行={timeout_hits}回")
        fb_lines.append(f"• ⚠️ **監査制約:** 同一板多重計上クラスタあり / TAKER_CROSS_SNAPSHOT(slip=0)の理論上限")
    fb_text = "\n".join(fb_lines) if fb_lines else "※実運用フィードバック集計待機中"

    prec_status = "⚠️ 目標75%未達 (実用不可水準)" if test_prec < 75.0 else "✅ 目標達成"

    embed = {
        "title": "🧠 【MLOps日次監査】急落予測モデル学習＆実運用フィードバック",
        "description": "データレイク ➔ LightGBM学習 ➔ 蒸留 ➔ 厳格キュー実運用フィードバック検証",
        "color": 0x9b59b6,  # Purple (AI/ML theme)
        "fields": [
            {
                "name": "📊 モデル予測性能 (Out-of-Sample Test)",
                "value": (
                    f"• **学習サンプル数:** {metrics.get('train_samples', 0):,} 件 (評価: {metrics.get('test_samples', 0):,} 件)\n"
                    f"• **ROC-AUC:** **{roc_auc:.4f}** | **PR-AUC:** **{pr_auc:.4f}**\n"
                    f"• **評価適合率 (Precision):** **{test_prec:.1f}%** ({prec_status})\n"
                    f"• **急落検知率 (Recall):** **{test_rec:.1f}%** (閾値: `{eval_th:.4f}`)"
                ),
                "inline": False,
            },
            {
                "name": "🔬 発掘された最強特徴量 TOP 8 (Information Gain %)",
                "value": rank_code,
                "inline": False,
            },
            {
                "name": "🔄 実運用 (厳格DRYRUN) フィードバック検証",
                "value": fb_text,
                "inline": False,
            },
        ],
        "footer": {
            "text": f"Antigravity MLOps Audit • {now_jst}",
        },
    }

    payload = {
        "username": "Antigravity Quant ML Engine",
        "avatar_url": "https://cdn-icons-png.flaticon.com/512/8618/8618881.png",
        "embeds": [embed],
    }

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "AntigravityMLOps/1.0"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status in (200, 204):
                print(f"SUCCESS: Sent MLOps report to Discord ({datetime.now(JST).isoformat()})")
                return True
            else:
                print(f"ERROR: Discord webhook returned status {resp.status}")
                return False
    except Exception as exc:
        print(f"ERROR: Failed to send MLOps report: {exc}")
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--webhook", default=DEFAULT_WEBHOOK)
    args = ap.parse_args()

    ok = send_mlops_report(args.webhook)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
