# -*- coding: utf-8 -*-
"""
CSR-EV002: SEVA Model Trainer (Phase 1)
=======================================
seva_train_dataset.parquet から各戦略ごとの LightGBM 期待値（EV）回帰モデルを学習し、
data/mm_research/seva/models/ 配下にシリアライズ保存する。
"""

import os
import sys
import json
from pathlib import Path

import duckdb
import pandas as pd
import numpy as np
import lightgbm as lgb
from sklearn.model_selection import train_test_split
from sklearn.metrics import mean_squared_error, mean_absolute_error

AG = Path("/home/azureuser/antigravity")
DATASET_PATH = AG / "data" / "mm_research" / "seva" / "seva_train_dataset.parquet"
MODEL_DIR = AG / "data" / "mm_research" / "seva" / "models"
METRICS_PATH = AG / "data" / "mm_research" / "seva" / "training_metrics.json"

FEATURE_COLS = [
    "spread_bp",
    "imbalance",
    "micro_dev",
    "depth_ratio",
    "bid_depth_1",
    "ask_depth_1",
    "total_bid_depth",
    "total_ask_depth",
    "taker_volume_bid",
    "taker_volume_ask",
    "taker_aggressiveness",
    "pressure_score",
    "micro_accel",
    "cancel_rate",
    "refill_rate",
    "vacuum_score",
    "latency_ms",
    "toxic_score",
    "adverse_score",
    "news_impact_score",
    "news_risk_level",
    "news_alpha_flag",
]

TARGET_COL = "future_realized_net_pnl_bp"


def train_models():
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    if not DATASET_PATH.exists():
        raise FileNotFoundError(f"Dataset not found at {DATASET_PATH}. Run build_seva_dataset.py first.")

    print(f"Loading dataset from: {DATASET_PATH}")
    df = pd.read_parquet(str(DATASET_PATH))
    print(f"Total dataset size: {len(df)} rows across {df['strategy_name'].nunique()} strategies")

    metrics_report = {}

    for strat in ["TF2BP", "SpreadCaptureMM", "InventorySkewMM", "UMM"]:
        print(f"\n==================== Training SEVA Model: {strat} ====================")
        strat_df = df[df["strategy_name"] == strat].copy()
        if len(strat_df) < 50:
            print(f"  Warning: insufficient samples for {strat} ({len(strat_df)}). Skipping.")
            continue

        X = strat_df[FEATURE_COLS].fillna(0.0).values
        y = strat_df[TARGET_COL].values

        X_train, X_val, y_train, y_val = train_test_split(X, y, test_size=0.2, random_state=42)

        params = {
            "objective": "huber",  # 外れ値ショックに頑健なHuber損失
            "metric": "mae",
            "boosting_type": "gbdt",
            "n_estimators": 150,
            "learning_rate": 0.05,
            "num_leaves": 31,
            "max_depth": 5,
            "subsample": 0.8,
            "colsample_bytree": 0.8,
            "verbose": -1,
            "random_state": 42,
        }

        train_data = lgb.Dataset(X_train, label=y_train, feature_name=FEATURE_COLS)
        val_data = lgb.Dataset(X_val, label=y_val, feature_name=FEATURE_COLS, reference=train_data)

        booster = lgb.train(
            params,
            train_data,
            valid_sets=[val_data],
            callbacks=[lgb.early_stopping(stopping_rounds=15, verbose=False)],
        )

        # 評価
        preds = booster.predict(X_val)
        mae = float(mean_absolute_error(y_val, preds))
        rmse = float(np.sqrt(mean_squared_error(y_val, preds)))

        # Information Coefficient (IC: 予測EVと実PnLの相関係数)
        ic = float(np.corrcoef(preds, y_val)[0, 1]) if len(preds) > 1 else 0.0

        model_file = MODEL_DIR / f"{strat}_ev_regressor.txt"
        booster.save_model(str(model_file))
        print(f"  -> Model saved to: {model_file}")
        print(f"  -> Validation MAE: {mae:.4f} bp | RMSE: {rmse:.4f} bp | IC: {ic:+.4f}")

        # 重要特徴量トップ5
        importance = booster.feature_importance(importance_type="gain")
        top_feats = sorted(zip(FEATURE_COLS, importance), key=lambda x: x[1], reverse=True)[:5]
        print("  -> Top 5 Predictive Features:")
        for feat, imp in top_feats:
            print(f"     • {feat:20s}: {imp:.1f}")

        metrics_report[strat] = {
            "val_mae_bp": mae,
            "val_rmse_bp": rmse,
            "information_coefficient": ic,
            "top_features": [f[0] for f in top_feats],
            "model_path": str(model_file),
        }

    with METRICS_PATH.open("w", encoding="utf-8") as f:
        json.dump(metrics_report, f, indent=2, ensure_ascii=False)
    print(f"\n[DONE] All SEVA models successfully trained. Metrics saved to: {METRICS_PATH}")


if __name__ == "__main__":
    train_models()
