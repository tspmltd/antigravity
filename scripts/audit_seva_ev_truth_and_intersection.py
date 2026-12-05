# -*- coding: utf-8 -*-
"""
CSR-598b: SEVA EV Truth & DEV x SEVA Intersection Auditor
=========================================================
Role:
    「EVが高いと言った局面は本当に儲かるのか？」の客観的証明。
    SEVAの False Pass 率 / False Reject 率の定量監査と、
    DEV x SEVA の「本当にPnLが改善する交差点」の発見。

Core Analyses:
    1. EV Decile vs Realized PnL Ladder (Monotonic Payoff Test)
    2. False Pass & False Reject Trade-off Matrix (by EV Threshold)
    3. DEV x SEVA 2D Intersection Grid (PnL & Sharpe Heatmap)
"""

import os
import sys
import json
import time
from pathlib import Path
import numpy as np
import pandas as pd
from scipy.stats import spearmanr, pearsonr

from antigravity.quant_pipeline.dev_agent import DevAgent
from antigravity.quant_pipeline.strategy_expected_value_agent import StrategyExpectedValueAgent

AG = Path("/home/azureuser/antigravity")
DATA_PATH = AG / "data" / "mm_research" / "dev_agent" / "dev_agent_dataset.parquet"
OUT_REPORT = AG / "data" / "mm_research" / "dev_agent" / "seva_ev_truth_report.json"


def calc_metrics(returns: np.ndarray) -> dict:
    if len(returns) == 0:
        return {"trades": 0, "total_pnl": 0.0, "mean_pnl": 0.0, "win_rate": 0.0, "sharpe": 0.0}
    mean_ret = float(np.mean(returns))
    std_ret = float(np.std(returns)) if len(returns) > 1 else 1.0
    sharpe = float(mean_ret / std_ret * np.sqrt(len(returns))) if std_ret > 1e-6 else 0.0
    win_rate = float(np.mean(returns > 0) * 100.0)
    return {
        "trades": int(len(returns)),
        "total_pnl_bp": round(float(np.sum(returns)), 2),
        "mean_pnl_bp": round(mean_ret, 3),
        "win_rate_pct": round(win_rate, 2),
        "sharpe": round(sharpe, 3),
    }


def main():
    print("=" * 80)
    print("CSR-598b: SEVA EV Truth & DEV x SEVA Intersection Quantitative Audit Starting...")
    print("=" * 80)

    if not DATA_PATH.exists():
        print(f"Error: dataset not found at {DATA_PATH}")
        sys.exit(1)

    df = pd.read_parquet(DATA_PATH)
    df = df.sort_values("timestamp").reset_index(drop=True)

    # Out-of-Sample Validation set (後方 20% = 151,444サンプル)
    split_idx = int(len(df) * 0.8)
    val_df = df.iloc[split_idx:].copy().reset_index(drop=True)
    print(f"Out-of-Sample Validation Rows: {len(val_df):,}")

    dev = DevAgent()
    seva = StrategyExpectedValueAgent()

    # サンプリング (4行おき、約38,000局面)
    sample_df = val_df.iloc[::4].copy().reset_index(drop=True)
    n_samples = len(sample_df)
    print(f"Auditing across {n_samples:,} real market states...")

    records = []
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
        spread_cost = float(row["spread_bp"]) / 2.0  # 片道スプレッドコスト

        # 推論
        dev_verdict = dev.predict(f)
        seva_ranking = seva.evaluate_and_rank(f)

        # TF2BP の EV
        tf2bp_est = next((s for s in seva_ranking.ranked_strategies if s.strategy_name == "TF2BP"), None)
        tf2bp_ev = tf2bp_est.ev_bp if tf2bp_est else -999.0
        tf2bp_allowed = tf2bp_est.entry_allowed if tf2bp_est else False

        # TF2BP の方向性執行時実現リターン (DEVの方向に従って執行)
        if dev_verdict.direction == "UP":
            realized_pnl = future_ret - spread_cost
        elif dev_verdict.direction == "DOWN":
            realized_pnl = -future_ret - spread_cost
        else:
            # DEVがNEUTRALの場合はモメンタムの大きい方
            realized_pnl = abs(future_ret) - spread_cost

        records.append({
            "timestamp": row["timestamp"],
            "future_ret_bp": future_ret,
            "spread_bp": row["spread_bp"],
            "spread_cost_bp": spread_cost,
            "realized_pnl_bp": realized_pnl,
            "dev_direction": dev_verdict.direction,
            "dev_pred_return_bp": dev_verdict.predicted_return_bp,
            "dev_confidence": dev_verdict.confidence,
            "tf2bp_ev": tf2bp_ev,
            "tf2bp_allowed": tf2bp_allowed,
        })

    audit_sec = time.time() - t0
    print(f"Data evaluation completed in {audit_sec:.2f}s")
    res_df = pd.DataFrame(records)

    # =========================================================================
    # 1. EV Decile vs Realized PnL Ladder (「EVが高い局面は本当に儲かるのか？」)
    # =========================================================================
    print("\n" + "=" * 80)
    print("📊 1. EV Decile Ladder: 「EVが高い局面は本当に儲かるのか？」の証明")
    print("=" * 80)

    # 有効EV値で10分位
    res_df["ev_decile"] = pd.qcut(res_df["tf2bp_ev"], q=10, labels=False, duplicates="drop")
    decile_ladder = []
    for d, group in res_df.groupby("ev_decile"):
        m = calc_metrics(group["realized_pnl_bp"].values)
        ev_min = group["tf2bp_ev"].min()
        ev_max = group["tf2bp_ev"].max()
        decile_ladder.append({
            "decile": int(d) + 1,
            "ev_range": f"{ev_min:+.2f} ~ {ev_max:+.2f} bp",
            "samples": len(group),
            "mean_ev_bp": round(float(group["tf2bp_ev"].mean()), 3),
            "mean_pnl_bp": m["mean_pnl_bp"],
            "win_rate_pct": m["win_rate_pct"],
            "sharpe": m["sharpe"],
        })

    print(f"{'Decile':<8} | {'EV Range':<20} | {'Mean EV':<12} | {'Mean Realized PnL':<18} | {'Win Rate':<10} | {'Sharpe':<10}")
    print("-" * 88)
    for r in decile_ladder:
        print(f"D{r['decile']:<7} | {r['ev_range']:<20} | {r['mean_ev_bp']:>+8.2f} bp  | {r['mean_pnl_bp']:>+12.3f} bp      | {r['win_rate_pct']:>7.2f}% | {r['sharpe']:>+7.3f}")

    # Monotonicity 相関
    ic_ev_pnl, p_ev = spearmanr(res_df["tf2bp_ev"], res_df["realized_pnl_bp"])
    print(f"\n🎯 EV vs Realized PnL Monotonicity (Spearman Rank Corr): {ic_ev_pnl:+.4f} (p-value: {p_ev:.2e})")

    # =========================================================================
    # 2. False Pass & False Reject 定量監査 (閾値別トレードオフ分析)
    # =========================================================================
    print("\n" + "=" * 80)
    print("🎯 2. SEVA False Pass 率 vs False Reject 率 精密マトリクス")
    print("=" * 80)

    thresholds = [-0.20, -0.10, 0.00, 0.10, 0.15, 0.20, 0.30]
    fp_fr_ladder = []

    total_profitable = (res_df["realized_pnl_bp"] > 0).sum()
    total_losing = (res_df["realized_pnl_bp"] <= 0).sum()

    for th in thresholds:
        allowed_mask = res_df["tf2bp_ev"] >= th
        n_allowed = allowed_mask.sum()

        if n_allowed > 0:
            # False Pass: EV >= th だが 実際は負け (PnL <= 0)
            false_pass_count = (allowed_mask & (res_df["realized_pnl_bp"] <= 0)).sum()
            false_pass_rate = false_pass_count / n_allowed * 100.0
            # True Pass: EV >= th で 実際に勝ち (PnL > 0)
            true_pass_count = (allowed_mask & (res_df["realized_pnl_bp"] > 0)).sum()
        else:
            false_pass_count = 0
            false_pass_rate = 0.0
            true_pass_count = 0

        # False Reject: EV < th で遮断されたが、実は勝てていた (PnL > 0)
        rejected_mask = ~allowed_mask
        n_rejected = rejected_mask.sum()
        false_reject_count = (rejected_mask & (res_df["realized_pnl_bp"] > 0)).sum()
        false_reject_rate = (false_reject_count / total_profitable * 100.0) if total_profitable > 0 else 0.0

        pnl_allowed = res_df.loc[allowed_mask, "realized_pnl_bp"].values
        m_th = calc_metrics(pnl_allowed)

        fp_fr_ladder.append({
            "threshold_ev_bp": th,
            "allowed_count": int(n_allowed),
            "allowed_rate_pct": round(float(n_allowed / len(res_df) * 100.0), 2),
            "false_pass_rate_pct": round(float(false_pass_rate), 2),
            "false_reject_rate_pct": round(float(false_reject_rate), 2),
            "mean_pnl_bp": m_th["mean_pnl_bp"],
            "win_rate_pct": m_th["win_rate_pct"],
            "sharpe": m_th["sharpe"],
        })

    print(f"{'EV Threshold':<14} | {'Allowed Rate':<14} | {'False Pass (%)':<16} | {'False Reject (%)':<18} | {'Win Rate':<10} | {'Sharpe':<10}")
    print("-" * 92)
    for r in fp_fr_ladder:
        print(f"EV >= {r['threshold_ev_bp']:+5.2f} bp  | {r['allowed_rate_pct']:>9.2f}%    | {r['false_pass_rate_pct']:>11.2f}%    | {r['false_reject_rate_pct']:>13.2f}%     | {r['win_rate_pct']:>7.2f}% | {r['sharpe']:>+7.3f}")

    # =========================================================================
    # 3. DEV x SEVA 2D 交差点分析 (「本当にPnLが改善する交差点」の発見)
    # =========================================================================
    print("\n" + "=" * 80)
    print("🏆 3. DEV x SEVA 2D Intersection Grid: 「本当にPnLが改善する交差点」")
    print("=" * 80)

    # DEV確信度を3段階 (Low, Mid, High)
    dev_q33 = res_df["dev_confidence"].quantile(0.33)
    dev_q66 = res_df["dev_confidence"].quantile(0.66)

    def get_dev_level(c):
        if c >= dev_q66: return "High-Conf"
        if c >= dev_q33: return "Mid-Conf"
        return "Low-Conf"

    # SEVA EVを3段階 (Negative, Low-EV, High-EV)
    def get_seva_level(ev):
        if ev >= 0.10: return "High-EV (>=+0.10)"
        if ev >= 0.00: return "Marginal-EV (0~0.10)"
        return "Negative-EV (<0)"

    res_df["dev_tier"] = res_df["dev_confidence"].apply(get_dev_level)
    res_df["seva_tier"] = res_df["tf2bp_ev"].apply(get_seva_level)

    grid_results = []
    dev_tiers = ["High-Conf", "Mid-Conf", "Low-Conf"]
    seva_tiers = ["High-EV (>=+0.10)", "Marginal-EV (0~0.10)", "Negative-EV (<0)"]

    print(f"{'DEV Tier':<12} | {'SEVA Tier':<22} | {'Trades':<8} | {'Mean PnL':<15} | {'Win Rate':<10} | {'Sharpe':<10}")
    print("-" * 88)
    for d_tier in dev_tiers:
        for s_tier in seva_tiers:
            subset = res_df[(res_df["dev_tier"] == d_tier) & (res_df["seva_tier"] == s_tier)]
            m_sub = calc_metrics(subset["realized_pnl_bp"].values)
            grid_results.append({
                "dev_tier": d_tier,
                "seva_tier": s_tier,
                "trades": m_sub["trades"],
                "mean_pnl_bp": m_sub["mean_pnl_bp"],
                "win_rate_pct": m_sub["win_rate_pct"],
                "sharpe": m_sub["sharpe"],
            })
            print(f"{d_tier:<12} | {s_tier:<22} | {m_sub['trades']:>6d} | {m_sub['mean_pnl_bp']:>+9.3f} bp   | {m_sub['win_rate_pct']:>7.2f}% | {m_sub['sharpe']:>+7.3f}")

    # 最良交差点 (Sweet Spot) の特定
    best_cell = max(grid_results, key=lambda x: x["mean_pnl_bp"] if x["trades"] >= 50 else -999)

    print("\n" + "=" * 80)
    print(f"🌟 最良交差点 (Optimal Sweet Spot):")
    print(f"   • DEV: **{best_cell['dev_tier']}** ∧ SEVA: **{best_cell['seva_tier']}**")
    print(f"   • 実現 Mean PnL : {best_cell['mean_pnl_bp']:+.3f} bp/trade")
    print(f"   • 勝率 (Win Rate): {best_cell['win_rate_pct']:.2f}%")
    print(f"   • Sharpe        : {best_cell['sharpe']:+.3f} (N={best_cell['trades']} trades)")
    print("=" * 80)

    report = {
        "directive": "CSR-598b (SEVA EV Truth & Intersection Proof)",
        "audited_at": time.strftime("%Y-%m-%d %H:%M:%S JST", time.localtime()),
        "validation_samples": n_samples,
        "ev_monotonicity_rank_corr": round(float(ic_ev_pnl), 4),
        "decile_ladder": decile_ladder,
        "false_pass_false_reject_ladder": fp_fr_ladder,
        "grid_2d_intersection": grid_results,
        "optimal_sweet_spot": best_cell,
    }

    with open(OUT_REPORT, "w") as f:
        json.dump(report, f, indent=2)

    print(f"\nFull audit report saved to: {OUT_REPORT}")


if __name__ == "__main__":
    main()
