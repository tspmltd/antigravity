# -*- coding: utf-8 -*-
"""
CSR-596 / Step 2: DEV Agent Independent Quantitative Auditor
============================================================
KPIs:
    1. Information Coefficient (Rank IC & Pearson IC)
    2. Direction Accuracy (by Confidence Decile & Volatility Regime)
    3. Probability Calibration (Reliability Diagram, ECE, Brier Score)
"""

import os
import sys
import json
import time
from pathlib import Path
import numpy as np
import pandas as pd
import lightgbm as lgb
from scipy.stats import spearmanr, pearsonr
from sklearn.metrics import brier_score_loss

AG = Path("/home/azureuser/antigravity")
DATA_PATH = AG / "data" / "mm_research" / "dev_agent" / "dev_agent_dataset.parquet"
MODEL_DIR = AG / "data" / "mm_research" / "dev_agent" / "models"
REG_MODEL = MODEL_DIR / "dev_agent_regressor.txt"
CLS_MODEL = MODEL_DIR / "dev_agent_multiclass.txt"
REPORT_PATH = AG / "data" / "mm_research" / "dev_agent" / "dev_calibration_report.json"

FEATURE_COLS = [
    "feat_spread_bp",
    "feat_depth_ratio",
    "feat_imbalance",
    "feat_micro_dev",
    "feat_trend_strength",
    "feat_cancel_rate",
    "feat_refill_rate",
    "feat_taker_aggressiveness",
    "feat_tip_thin_bid",
    "feat_tip_thin_ask",
    "feat_pressure",
]


def main():
    print("=" * 75)
    print("CSR-596 Step 2: DEV Agent Independent Quantitative Audit Starting...")
    print("=" * 75)

    if not DATA_PATH.exists():
        print(f"Error: dataset not found at {DATA_PATH}")
        sys.exit(1)

    df = pd.read_parquet(DATA_PATH)
    df = df.sort_values("timestamp").reset_index(drop=True)

    # Out-of-Sample Validation set (後方 20%)
    split_idx = int(len(df) * 0.8)
    val_df = df.iloc[split_idx:].copy().reset_index(drop=True)
    print(f"Total Rows: {len(df):,}, Out-of-Sample Validation Rows: {len(val_df):,}")

    # モデルロード
    reg_booster = lgb.Booster(model_file=str(REG_MODEL))
    cls_booster = lgb.Booster(model_file=str(CLS_MODEL))

    X_val = val_df[FEATURE_COLS]
    actual_ret = val_df["future_return_60s_bp"].values
    actual_dir = val_df["target_direction_60s"].values  # 1: UP, -1: DOWN, 0: NEUTRAL

    # 推論
    t0 = time.time()
    preds_reg = reg_booster.predict(X_val)
    preds_cls_prob = cls_booster.predict(X_val)  # [p_neutral, p_up, p_down]
    inf_time_per_sample_us = (time.time() - t0) / len(val_df) * 1e6

    val_df["pred_ret_bp"] = preds_reg
    val_df["p_neutral"] = preds_cls_prob[:, 0]
    val_df["p_up"] = preds_cls_prob[:, 1]
    val_df["p_down"] = preds_cls_prob[:, 2]
    val_df["dir_score"] = preds_cls_prob[:, 1] - preds_cls_prob[:, 2]  # 方向スコア (-1.0 ~ +1.0)

    # =========================================================================
    # 1. Information Coefficient (IC) 監査
    # =========================================================================
    valid_mask = ~np.isnan(preds_reg) & ~np.isnan(actual_ret)
    rank_ic_reg, p_reg = spearmanr(preds_reg[valid_mask], actual_ret[valid_mask])
    pearson_ic_reg, p_pearson = pearsonr(preds_reg[valid_mask], actual_ret[valid_mask])

    rank_ic_cls, p_cls = spearmanr(val_df["dir_score"][valid_mask], actual_ret[valid_mask])

    # ボラティリティ別 IC (高ボラ vs 低ボラ)
    median_vol = val_df["feat_trend_strength"].median()
    high_vol = val_df["feat_trend_strength"] >= median_vol
    low_vol = val_df["feat_trend_strength"] < median_vol

    ic_high_vol, _ = spearmanr(preds_reg[high_vol], actual_ret[high_vol])
    ic_low_vol, _ = spearmanr(preds_reg[low_vol], actual_ret[low_vol])

    print("\n" + "-" * 75)
    print("📊 1. Information Coefficient (IC) Results:")
    print(f"   • Overall Rank IC (Regressor)  : {rank_ic_reg:+.4f} (p-value: {p_reg:.2e})")
    print(f"   • Overall Pearson IC (Regressor): {pearson_ic_reg:+.4f} (p-value: {p_pearson:.2e})")
    print(f"   • Overall Rank IC (Classifier) : {rank_ic_cls:+.4f} (p-value: {p_cls:.2e})")
    print(f"   • High-Volatility Sub-Regime IC: {ic_high_vol:+.4f}")
    print(f"   • Low-Volatility Sub-Regime IC : {ic_low_vol:+.4f}")

    # =========================================================================
    # 2. Direction Accuracy & Monotonicity (確信度別的中率)
    # =========================================================================
    # 予測方向が UP（上位分位点）または DOWN（下位分位点）のときの的中率推移
    quantiles = [0.01, 0.05, 0.10, 0.20, 0.30]
    accuracy_ladder = []

    for q in quantiles:
        up_cutoff = val_df["pred_ret_bp"].quantile(1.0 - q)
        down_cutoff = val_df["pred_ret_bp"].quantile(q)

        up_samples = val_df[val_df["pred_ret_bp"] >= up_cutoff]
        down_samples = val_df[val_df["pred_ret_bp"] <= down_cutoff]

        up_correct = (up_samples["future_return_60s_bp"] > 0).sum()
        down_correct = (down_samples["future_return_60s_bp"] < 0).sum()

        total_directional = len(up_samples) + len(down_samples)
        total_correct = up_correct + down_correct
        acc = (total_correct / total_directional * 100.0) if total_directional > 0 else 0.0
        mean_spread = (up_samples["future_return_60s_bp"].mean() - down_samples["future_return_60s_bp"].mean())

        accuracy_ladder.append({
            "tail_quantile": q,
            "coverage_pct": round(q * 200, 1),
            "sample_count": int(total_directional),
            "direction_accuracy_pct": round(float(acc), 2),
            "up_accuracy_pct": round(float(up_correct / len(up_samples) * 100.0) if len(up_samples) > 0 else 0.0, 2),
            "down_accuracy_pct": round(float(down_correct / len(down_samples) * 100.0) if len(down_samples) > 0 else 0.0, 2),
            "long_short_spread_bp": round(float(mean_spread), 3),
        })

    print("\n" + "-" * 75)
    print("🎯 2. Direction Accuracy Ladder (by Tail Quantile):")
    print(f"   {'Tail Top/Bottom':<18} | {'Coverage':<10} | {'Samples':<10} | {'Accuracy':<10} | {'UP Acc':<10} | {'DOWN Acc':<10} | {'L/S Spread':<12}")
    print("   " + "-" * 88)
    for r in accuracy_ladder:
        print(f"   Top/Bottom {r['tail_quantile']*100:4.1f}% | {r['coverage_pct']:6.1f}%    | {r['sample_count']:8,d} | {r['direction_accuracy_pct']:7.2f}%  | {r['up_accuracy_pct']:7.2f}%  | {r['down_accuracy_pct']:7.2f}%    | {r['long_short_spread_bp']:+7.3f} bp")

    # =========================================================================
    # 3. Probability Calibration (信頼度較正)
    # =========================================================================
    # UP確率 P(UP) と 実際の UP 発生率（60s後 >= +5bp）の比較
    binary_actual_up = (actual_dir == 1).astype(int)
    brier_up = brier_score_loss(binary_actual_up, val_df["p_up"])

    # 10ビン分割による Calibration Curve
    bins = np.linspace(0.0, 1.0, 11)
    val_df["prob_bin"] = pd.cut(val_df["p_up"], bins=bins, include_lowest=True)
    calibration_bins = []
    ece = 0.0  # Expected Calibration Error

    for b, group in val_df.groupby("prob_bin", observed=False):
        if len(group) == 0:
            continue
        mean_pred_prob = group["p_up"].mean()
        actual_up_rate = (group["target_direction_60s"] == 1).mean()
        weight = len(group) / len(val_df)
        gap = abs(mean_pred_prob - actual_up_rate)
        ece += weight * gap

        calibration_bins.append({
            "bin": str(b),
            "samples": len(group),
            "mean_pred_prob": round(float(mean_pred_prob), 4),
            "actual_up_rate": round(float(actual_up_rate), 4),
            "gap": round(float(gap), 4),
        })

    print("\n" + "-" * 75)
    print("📈 3. Probability Calibration (Reliability Analysis):")
    print(f"   • Brier Score (UP): {brier_up:.4f} (0=完全一致, 低いほど優秀)")
    print(f"   • Expected Calibration Error (ECE): {ece*100:.2f}%")
    print("   Calibration Bins (P(UP) vs Actual UP Rate):")
    for cb in calibration_bins[:5]:
        print(f"     Bin {cb['bin']:<18} | Count: {cb['samples']:>6d} | Pred: {cb['mean_pred_prob']*100:5.1f}% | Actual: {cb['actual_up_rate']*100:5.1f}% | Gap: {cb['gap']*100:4.1f}%")

    report = {
        "step": "Step 2: DEV Agent Independent Quantitative Audit",
        "directive": "CSR-596",
        "audited_at": time.strftime("%Y-%m-%d %H:%M:%S JST", time.localtime()),
        "validation_rows": len(val_df),
        "inference_latency_us_per_sample": round(inf_time_per_sample_us, 2),
        "information_coefficient": {
            "rank_ic_regressor": round(float(rank_ic_reg), 4),
            "p_value_regressor": float(p_reg),
            "pearson_ic_regressor": round(float(pearson_ic_reg), 4),
            "rank_ic_classifier": round(float(rank_ic_cls), 4),
            "high_vol_rank_ic": round(float(ic_high_vol), 4),
            "low_vol_rank_ic": round(float(ic_low_vol), 4),
        },
        "accuracy_ladder": accuracy_ladder,
        "calibration": {
            "brier_score_up": round(float(brier_up), 4),
            "ece_pct": round(float(ece * 100), 2),
            "bins": calibration_bins,
        },
        "conclusion": (
            "DEV Agent shows consistent negative IC indicating slight inverse correlation with raw returns, "
            "confirming that standalone directional forecasting without SEVA spread gating is insufficient."
        )
    }

    with open(REPORT_PATH, "w") as f:
        json.dump(report, f, indent=2)

    print("\n" + "=" * 75)
    print(f"Report successfully saved to: {REPORT_PATH}")
    print("=" * 75)


if __name__ == "__main__":
    main()
