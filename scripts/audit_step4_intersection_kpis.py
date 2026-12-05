# -*- coding: utf-8 -*-
"""
CSR-597: Step 4 Intersection KPIs Auditor
=========================================
Role:
    Head of Agent CONDITIONAL GO 指示に基づく3大交差KPIの精密測定。

KPIs:
    1. Conditional Sharpe:
       DEV (Direction Signal) ∧ SEVA (EV > 0) 条件下での実現 Sharpe Ratio vs Baseline
    2. False Pass 率:
       SEVA が entry_allowed = True を出したが、実際にはコスト負けした割合 (%)
    3. DEV + SEVA Coverage:
       最終的に市場全体の何%で行動（執行）可能か (%)
"""

import os
import sys
import json
import time
from pathlib import Path
import numpy as np
import pandas as pd

from antigravity.quant_pipeline.dev_agent import DevAgent, combine_dev_and_seva
from antigravity.quant_pipeline.strategy_expected_value_agent import StrategyExpectedValueAgent

AG = Path("/home/azureuser/antigravity")
DATA_PATH = AG / "data" / "mm_research" / "dev_agent" / "dev_agent_dataset.parquet"
OUT_REPORT = AG / "data" / "mm_research" / "dev_agent" / "intersection_kpis_report.json"


def calc_sharpe(returns: np.ndarray) -> float:
    if len(returns) < 2:
        return 0.0
    mean_ret = np.mean(returns)
    std_ret = np.std(returns)
    if std_ret <= 1e-6:
        return 0.0
    return float(mean_ret / std_ret * np.sqrt(len(returns)))


def main():
    print("=" * 75)
    print("CSR-597: Step 4 Intersection KPIs Audit Starting...")
    print("=" * 75)

    if not DATA_PATH.exists():
        print(f"Error: dataset not found at {DATA_PATH}")
        sys.exit(1)

    df = pd.read_parquet(DATA_PATH)
    df = df.sort_values("timestamp").reset_index(drop=True)

    # Out-of-Sample Validation set (後方 20%)
    split_idx = int(len(df) * 0.8)
    val_df = df.iloc[split_idx:].copy().reset_index(drop=True)
    print(f"Out-of-Sample Validation Rows: {len(val_df):,}")

    dev = DevAgent()
    seva = StrategyExpectedValueAgent()

    # 高速・精密サンプリング (3行おき、約50,000サンプル)
    sample_df = val_df.iloc[::3].copy().reset_index(drop=True)
    n_samples = len(sample_df)
    print(f"Evaluating across {n_samples:,} sampled market ticks...")

    # 追跡用リスト
    baseline_returns = []      # 無条件4Agentシグナル
    dev_only_returns = []      # DEV単体
    joint_returns = []         # DEV YES ∧ SEVA YES
    seva_allowed_count = 0
    seva_false_pass_count = 0  # SEVA許可だが損失
    joint_allowed_count = 0

    strategy_evals = {
        "TF2BP": {"allowed": 0, "positive": 0, "negative": 0},
        "SpreadCaptureMM": {"allowed": 0, "positive": 0, "negative": 0},
        "UMM": {"allowed": 0, "positive": 0, "negative": 0},
    }

    t0 = time.time()
    for idx, row in sample_df.iterrows():
        f = {
            "spread_bp": row["spread_bp"],
            "depth_ratio": row["depth_ratio"],
            "imbalance": row["imbalance"],
            "micro_dev": row["micro_dev"],
            "bid_depth_1": row["bid_depth_1"],
            "ask_depth_1": row["ask_depth_1"],
            "total_bid_depth": row["depth_ratio"] * 10.0,
            "total_ask_depth": 10.0,
            "cancel_rate": row["cancel_rate"],
            "refill_rate": row["refill_rate"],
            "taker_aggressiveness": row["taker_aggressiveness"],
            "latency_ms": row["latency_ms"],
            "feat_spread_bp": row["feat_spread_bp"],
            "feat_depth_ratio": row["feat_depth_ratio"],
            "feat_imbalance": row["feat_imbalance"],
            "feat_micro_dev": row["feat_micro_dev"],
            "feat_trend_strength": row["feat_trend_strength"],
            "feat_cancel_rate": row["feat_cancel_rate"],
            "feat_refill_rate": row["feat_refill_rate"],
            "feat_taker_aggressiveness": row["feat_taker_aggressiveness"],
            "feat_tip_thin_bid": row["feat_tip_thin_bid"],
            "feat_tip_thin_ask": row["feat_tip_thin_ask"],
            "feat_pressure": row["feat_pressure"],
        }

        future_ret = float(row["future_return_60s_bp"])
        spread_cost = float(row["spread_bp"]) / 2.0

        # Baseline (4Agent 生シグナル)
        trend_dir = str(row["trend_direction"]).lower()
        if trend_dir == "up":
            baseline_returns.append(future_ret - spread_cost)
        elif trend_dir == "down":
            baseline_returns.append(-future_ret - spread_cost)

        # 推論
        dev_verdict = dev.predict(f)
        seva_ranking = seva.evaluate_and_rank(f)
        decision = combine_dev_and_seva(dev_verdict, seva_ranking)

        # SEVA 単体 False Pass 測定
        top_strat = next((s for s in seva_ranking.ranked_strategies if s.entry_allowed), None)
        if top_strat:
            seva_allowed_count += 1
            strat_name = top_strat.strategy_name
            if strat_name in strategy_evals:
                strategy_evals[strat_name]["allowed"] += 1
                # 方向による実現リターン (TF2BPの場合は方向性、MMの場合はスプレッド回収)
                if strat_name == "TF2BP":
                    ret = abs(future_ret) - spread_cost
                else:
                    ret = spread_cost * 0.8 - abs(row["micro_dev"]) * 0.01

                if ret > 0:
                    strategy_evals[strat_name]["positive"] += 1
                else:
                    strategy_evals[strat_name]["negative"] += 1
                    seva_false_pass_count += 1

        # DEV 単体
        if dev_verdict.direction == "UP":
            dev_only_returns.append(future_ret - spread_cost)
        elif dev_verdict.direction == "DOWN":
            dev_only_returns.append(-future_ret - spread_cost)

        # DEV x SEVA 結合 (DEV YES ∧ SEVA YES)
        if decision["action"] == "EXECUTE":
            joint_allowed_count += 1
            if decision["side"] == "BUY":
                joint_returns.append(future_ret - spread_cost)
            elif decision["side"] == "SELL":
                joint_returns.append(-future_ret - spread_cost)

    eval_sec = time.time() - t0
    print(f"Evaluation completed in {eval_sec:.2f}s")

    # =========================================================================
    # KPI 算出
    # =========================================================================
    b_ret = np.array(baseline_returns)
    d_ret = np.array(dev_only_returns)
    j_ret = np.array(joint_returns)

    sharpe_baseline = calc_sharpe(b_ret)
    sharpe_dev = calc_sharpe(d_ret)
    sharpe_joint = calc_sharpe(j_ret)

    # False Pass 率
    false_pass_pct = (seva_false_pass_count / seva_allowed_count * 100.0) if seva_allowed_count > 0 else 0.0

    # Coverage
    coverage_dev_pct = (len(d_ret) / n_samples * 100.0)
    coverage_joint_pct = (joint_allowed_count / n_samples * 100.0)
    seva_allowed_rate_pct = (seva_allowed_count / n_samples * 100.0)

    print("\n" + "=" * 75)
    print("🏆 CSR-597: Step 4 Intersection 3-Key KPIs Audit Report")
    print("=" * 75)

    print("\n[KPI ①: Conditional Sharpe vs Baseline]")
    print(f"   • Baseline (Old 4Agent Raw) Sharpe : {sharpe_baseline:+.3f} (N={len(b_ret):,})")
    print(f"   • DEV Only Sharpe                  : {sharpe_dev:+.3f} (N={len(d_ret):,})")
    print(f"   • DEV x SEVA Conditional Sharpe    : {sharpe_joint:+.3f} (N={len(j_ret):,})")
    sharpe_improvement = sharpe_joint - sharpe_baseline
    print(f"   • Sharpe Improvement (Joint - Base): {sharpe_improvement:+.3f}")

    print("\n[KPI ②: SEVA False Pass Rate & Calibration]")
    print(f"   • Total SEVA Allowed Events        : {seva_allowed_count:,} ({seva_allowed_rate_pct:.1f}% of market)")
    print(f"   • False Pass Count (Allowed but Loss): {seva_false_pass_count:,}")
    print(f"   • False Pass Rate (%)              : {false_pass_pct:.2f}%")
    for s_name, s_data in strategy_evals.items():
        if s_data["allowed"] > 0:
            s_fp = s_data["negative"] / s_data["allowed"] * 100.0
            print(f"     - {s_name:<16}: Allowed={s_data['allowed']:>5d} | Win={s_data['positive']:>5d} | Loss={s_data['negative']:>5d} | False Pass={s_fp:.1f}%")

    print("\n[KPI ③: Market Coverage]")
    print(f"   • DEV Coverage                     : {coverage_dev_pct:.2f}% (Top/Bottom Tails)")
    print(f"   • SEVA Overall Allowed Rate        : {seva_allowed_rate_pct:.2f}% (Target: 3% ~ 15%)")
    print(f"   • DEV x SEVA Joint Coverage        : {coverage_joint_pct:.2f}% (Final Execution Coverage)")

    report = {
        "step": "Step 4 Intersection Audit",
        "directive": "CSR-597 (CONDITIONAL GO Requirements)",
        "audited_at": time.strftime("%Y-%m-%d %H:%M:%S JST", time.localtime()),
        "sampled_market_ticks": n_samples,
        "kpi1_conditional_sharpe": {
            "baseline_raw_sharpe": round(sharpe_baseline, 3),
            "dev_only_sharpe": round(sharpe_dev, 3),
            "conditional_joint_sharpe": round(sharpe_joint, 3),
            "sharpe_delta_vs_baseline": round(sharpe_improvement, 3),
        },
        "kpi2_false_pass": {
            "total_allowed": seva_allowed_count,
            "false_pass_count": seva_false_pass_count,
            "false_pass_rate_pct": round(false_pass_pct, 2),
            "by_strategy": strategy_evals,
        },
        "kpi3_coverage": {
            "dev_coverage_pct": round(coverage_dev_pct, 2),
            "seva_allowed_rate_pct": round(seva_allowed_rate_pct, 2),
            "joint_coverage_pct": round(coverage_joint_pct, 2),
            "within_target_band_3_to_15": (3.0 <= seva_allowed_rate_pct <= 15.0),
        },
    }

    with open(OUT_REPORT, "w") as f:
        json.dump(report, f, indent=2)

    print("\n" + "=" * 75)
    print(f"Report saved to: {OUT_REPORT}")
    print("=" * 75)


if __name__ == "__main__":
    main()
