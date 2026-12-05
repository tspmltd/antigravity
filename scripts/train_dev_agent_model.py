# -*- coding: utf-8 -*-
"""
CSR-595c: DEV Agent Ground Truth Model Trainer (Fact Only Architecture)
======================================================================
Rule:
    - 4Agentの判断結果 (BUY, SELL, VETO, Warning, FakeBO判定) は「100%完全排除」。
    - 入力特徴量は「客観的市場物理量 (Fact Only)」のみに限定。
    - ターゲット: 
        1. Continuous Return Regressor (IC最大化エンジン)
        2. Multiclass Classifier (UP/DOWN/FLAT 確率エンジン)
    - 評価主KPI: Information Coefficient (IC)
"""

import os
import sys
import json
import time
from pathlib import Path
import numpy as np
import pandas as pd
import lightgbm as lgb
from scipy.stats import spearmanr
from sklearn.metrics import classification_report

AG = Path("/home/azureuser/antigravity")
DATA_PATH = AG / "data" / "mm_research" / "dev_agent" / "dev_agent_dataset.parquet"
MODEL_DIR = AG / "data" / "mm_research" / "dev_agent" / "models"
MODEL_DIR.mkdir(parents=True, exist_ok=True)
MODEL_REG_FILE = MODEL_DIR / "dev_agent_regressor.txt"
MODEL_CLS_FILE = MODEL_DIR / "dev_agent_multiclass.txt"
METRICS_FILE = AG / "data" / "mm_research" / "dev_agent" / "training_metrics.json"

# 【事実のみ (Fact Only)】
FEATURE_COLS = [
    "feat_spread_bp",            # スプレッド物理値
    "feat_depth_ratio",          # 買板総量 / 売板総量比
    "feat_imbalance",            # 最良板インバランス
    "feat_micro_dev",            # MicroPrice - MidPrice 乖離円
    "feat_trend_strength",       # 価格変動強度 (物理ボラティリティ)
    "feat_cancel_rate",          # キャンセル速度
    "feat_refill_rate",          # 板補充速度
    "feat_taker_aggressiveness", # 約定フロー成行比率
    "feat_tip_thin_bid",         # 最良Bid薄さ
    "feat_tip_thin_ask",         # 最良Ask薄さ
    "feat_pressure",             # 物理的板圧力
]


def main():
    print("=" * 70)
    print("CSR-595c: DEV Agent Fact-Only Model Training Starting...")
    print("=" * 70)

    if not DATA_PATH.exists():
        print(f"Error: dataset not found at {DATA_PATH}")
        sys.exit(1)

    print(f"Loading dataset: {DATA_PATH} ...")
    df = pd.read_parquet(DATA_PATH)
    print(f"Loaded {len(df):,} rows.")

    df = df.sort_values("timestamp").reset_index(drop=True)

    # ターゲット
    target_raw = df["target_direction_60s"].values
    y_cls = np.zeros(len(target_raw), dtype=int)
    y_cls[target_raw == 1] = 1   # UP
    y_cls[target_raw == -1] = 2  # DOWN

    # 連続リターンターゲット (bp, クリップで外れ値耐性)
    y_reg = df["future_return_60s_bp"].clip(-50.0, 50.0).values

    X = df[FEATURE_COLS].copy()

    # 時系列 80% / 20% 分割
    split_idx = int(len(df) * 0.8)
    X_train, X_val = X.iloc[:split_idx], X.iloc[split_idx:]
    y_train_reg, y_val_reg = y_reg[:split_idx], y_reg[split_idx:]
    y_train_cls, y_val_cls = y_cls[:split_idx], y_cls[split_idx:]
    ret_val_actual = df["future_return_60s_bp"].values[split_idx:]

    print(f"Train samples: {len(X_train):,}, Validation samples: {len(X_val):,}")
    print(f"Features (Count={len(FEATURE_COLS)}): {FEATURE_COLS}")

    # =========================================================================
    # 1. Continuous Return Regressor (IC 直接最適化モデル)
    # =========================================================================
    print("\n[1/2] Training Continuous Return Regressor (Huber Loss)...")
    train_reg_data = lgb.Dataset(X_train, label=y_train_reg)
    val_reg_data = lgb.Dataset(X_val, label=y_val_reg, reference=train_reg_data)

    reg_params = {
        "objective": "huber",
        "metric": "mae",
        "boosting_type": "gbdt",
        "learning_rate": 0.03,
        "num_leaves": 31,
        "max_depth": 6,
        "min_child_samples": 100,
        "feature_fraction": 0.8,
        "bagging_fraction": 0.8,
        "bagging_freq": 1,
        "verbose": -1,
        "random_state": 42,
        "n_jobs": 4,
    }

    reg_booster = lgb.train(
        reg_params,
        train_reg_data,
        num_boost_round=300,
        valid_sets=[val_reg_data],
        callbacks=[
            lgb.early_stopping(stopping_rounds=30, verbose=False),
            lgb.log_evaluation(period=50),
        ],
    )
    reg_booster.save_model(str(MODEL_REG_FILE))
    print(f"Regressor saved to: {MODEL_REG_FILE} (Best iter: {reg_booster.best_iteration})")

    # Regressor IC 評価
    preds_reg = reg_booster.predict(X_val)
    valid_mask = ~np.isnan(preds_reg) & ~np.isnan(ret_val_actual)
    ic_reg, p_reg = spearmanr(preds_reg[valid_mask], ret_val_actual[valid_mask])

    print("=" * 70)
    print(f"🎯 DEV Regressor Rank IC : {ic_reg:+.4f} (p-value: {p_reg:.2e})")
    print("=" * 70)

    # =========================================================================
    # 2. Multiclass Classifier (UP/DOWN/FLAT 確率モデル)
    # =========================================================================
    print("\n[2/2] Training Multiclass Classifier (Mild Balanced)...")
    class_counts = np.bincount(y_train_cls)
    # 平方根重み（過剰重み付け防止）
    weights = np.sqrt(len(y_train_cls) / (len(class_counts) * class_counts.astype(float)))
    sample_weights = weights[y_train_cls]

    train_cls_data = lgb.Dataset(X_train, label=y_train_cls, weight=sample_weights)
    val_cls_data = lgb.Dataset(X_val, label=y_val_cls, reference=train_cls_data)

    cls_params = {
        "objective": "multiclass",
        "num_class": 3,
        "metric": "multi_logloss",
        "boosting_type": "gbdt",
        "learning_rate": 0.03,
        "num_leaves": 31,
        "max_depth": 6,
        "min_child_samples": 100,
        "feature_fraction": 0.8,
        "bagging_fraction": 0.8,
        "bagging_freq": 1,
        "verbose": -1,
        "random_state": 42,
        "n_jobs": 4,
    }

    cls_booster = lgb.train(
        cls_params,
        train_cls_data,
        num_boost_round=300,
        valid_sets=[val_cls_data],
        callbacks=[
            lgb.early_stopping(stopping_rounds=30, verbose=False),
            lgb.log_evaluation(period=50),
        ],
    )
    cls_booster.save_model(str(MODEL_CLS_FILE))
    print(f"Classifier saved to: {MODEL_CLS_FILE} (Best iter: {cls_booster.best_iteration})")

    preds_proba = cls_booster.predict(X_val)
    cls_score = preds_proba[:, 1] - preds_proba[:, 2]
    ic_cls, p_cls = spearmanr(cls_score[valid_mask], ret_val_actual[valid_mask])

    print("=" * 70)
    print(f"🎯 DEV Classifier Rank IC : {ic_cls:+.4f} (p-value: {p_cls:.2e})")
    print("=" * 70)

    # 特徴量重要度 (Regressor)
    importance_gain = reg_booster.feature_importance(importance_type="gain")
    importance_split = reg_booster.feature_importance(importance_type="split")
    feature_importance = [
        {
            "feature": col,
            "gain": round(float(gain), 2),
            "split": int(split),
        }
        for col, gain, split in sorted(
            zip(FEATURE_COLS, importance_gain, importance_split),
            key=lambda x: x[1],
            reverse=True,
        )
    ]

    print("\nPure Fact Feature Importance Ranking (Regressor Gain):")
    for i, f in enumerate(feature_importance, 1):
        print(f"  {i:2d}. {f['feature']:<25} Gain: {f['gain']:>12,.1f} | Splits: {f['split']:>5d}")

    metrics_summary = {
        "model_name": "DEV_AGENT_FACT_ONLY_DUAL_ENGINE",
        "directive": "CSR-595c (Fact Only · Rank IC Focus)",
        "trained_at": time.strftime("%Y-%m-%d %H:%M:%S JST", time.localtime()),
        "train_samples": len(X_train),
        "val_samples": len(X_val),
        "regressor_best_iter": int(reg_booster.best_iteration),
        "regressor_rank_ic": round(float(ic_reg), 4),
        "regressor_p_value": float(p_reg),
        "classifier_best_iter": int(cls_booster.best_iteration),
        "classifier_rank_ic": round(float(ic_cls), 4),
        "classifier_p_value": float(p_cls),
        "features": FEATURE_COLS,
        "feature_importance_regressor": feature_importance,
    }

    with open(METRICS_FILE, "w") as f:
        json.dump(metrics_summary, f, indent=2)

    print(f"\nMetrics saved to: {METRICS_FILE}")
    print("=" * 70)


if __name__ == "__main__":
    main()
