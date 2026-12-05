#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-Improving ML Model Trainer & Feature Importance Explorer.

Trains LightGBM classifier for Adverse Drop & Breakout detection,
extracts Feature Importance (Gain & Split), and evaluates optimal decision thresholds.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import duckdb
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.metrics import (
    average_precision_score,
    confusion_matrix,
    f1_score,
    precision_recall_curve,
    roc_auc_score,
)

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

JST = timezone(timedelta(hours=9))


def train_model(
    parquet_path: Path,
    out_dir: Path,
    target_col: str = "target_adverse_drop_3bp",
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    model_file = out_dir / "lgb_adverse_detector.txt"
    metrics_file = out_dir / "latest_model_metrics.json"

    print(f"[1/5] Loading feature dataset from {parquet_path} via DuckDB...", flush=True)
    con = duckdb.connect()
    df = con.execute(f"SELECT * FROM read_parquet('{parquet_path}') ORDER BY wall_ms ASC").df()
    print(f" -> Loaded {len(df):,} samples with {len(df.columns)} columns.", flush=True)

    # Define Feature Columns
    feature_cols = [
        "spread_bp",
        "bb_sz",
        "ba_sz",
        "micro_skew_bp",
        "l1_ratio",
        "tick_ofi",
        "freeze_ms",
        "ta_200ms",
        "tb_200ms",
        "td_200ms",
        "ta_1s",
        "tb_1s",
        "td_1s",
        "sell_streak",
        "buy_streak",
        "skew_x_l1",
        "flow_pressure",
        "thin_spread",
    ]

    # Validate columns
    available_cols = [c for c in feature_cols if c in df.columns]
    X = df[available_cols].fillna(0.0)
    y = df[target_col].astype(int)

    pos_count = int(y.sum())
    total_count = len(y)
    pos_rate = pos_count / total_count if total_count > 0 else 0.0
    print(f" -> Target '{target_col}': {pos_count:,} positive events ({pos_rate*100:.2f}%)", flush=True)

    # 2. Strict Time-series Split (80% Train, 20% Out-of-Sample Test)
    print(f"[2/5] Splitting time series (80% Train, 20% Test, No Future Leakage)...", flush=True)
    split_idx = int(total_count * 0.8)
    X_train, X_test = X.iloc[:split_idx], X.iloc[split_idx:]
    y_train, y_test = y.iloc[:split_idx], y.iloc[split_idx:]

    print(f" -> Train set: {len(X_train):,} rows (Pos: {int(y_train.sum())})", flush=True)
    print(f" -> Test set:  {len(X_test):,} rows (Pos: {int(y_test.sum())})", flush=True)

    # 3. Train LightGBM Classifier
    print(f"[3/5] Training LightGBM Classifier with Non-linear Feature Interactions...", flush=True)
    dtrain = lgb.Dataset(X_train, label=y_train)
    dtest = lgb.Dataset(X_test, label=y_test, reference=dtrain)

    # Balance positive weight
    scale_pos = (len(y_train) - y_train.sum()) / (y_train.sum() + 1e-6)

    params = {
        "objective": "binary",
        "metric": ["auc", "binary_logloss"],
        "boosting_type": "gbdt",
        "learning_rate": 0.05,
        "num_leaves": 31,
        "max_depth": 6,
        "min_child_samples": 50,
        "feature_fraction": 0.85,
        "scale_pos_weight": min(scale_pos, 10.0),  # soft-cap scaling to prevent hyper-false-alarms
        "verbosity": -1,
        "random_state": 42,
    }

    evals_result: Dict[str, Any] = {}
    model = lgb.train(
        params,
        dtrain,
        num_boost_round=150,
        valid_sets=[dtrain, dtest],
        valid_names=["train", "test"],
        callbacks=[
            lgb.early_stopping(stopping_rounds=20, verbose=False),
            lgb.record_evaluation(evals_result),
        ],
    )

    # Save model text file for C++ / ultra-fast inference
    model.save_model(str(model_file))
    print(f" -> Model saved to {model_file} (Best iteration: {model.best_iteration})", flush=True)

    # 4. Out-of-Sample Evaluation & Threshold Search
    print(f"[4/5] Evaluating Out-of-Sample Test Set & Optimal Precision Thresholds...", flush=True)
    y_pred_proba = model.predict(X_test, num_iteration=model.best_iteration)

    roc_auc = float(roc_auc_score(y_test, y_pred_proba))
    pr_auc = float(average_precision_score(y_test, y_pred_proba))

    # Grid search for threshold achieving Precision >= 75%
    precisions, recalls, thresholds = precision_recall_curve(y_test, y_pred_proba)

    best_f1_th = 0.5
    best_f1 = 0.0
    th_75pct = 0.8  # fallback
    achieved_75pct = False

    for p, r, th in zip(precisions[:-1], recalls[:-1], thresholds):
        f1 = (2 * p * r) / (p + r + 1e-12)
        if f1 > best_f1:
            best_f1 = f1
            best_f1_th = float(th)
        if p >= 0.75 and not achieved_75pct:
            th_75pct = float(th)
            achieved_75pct = True

    # Confusion matrix at 75% target threshold
    eval_th = th_75pct if achieved_75pct else best_f1_th
    y_pred_bin = (y_pred_proba >= eval_th).astype(int)
    tn, fp, fn, tp = confusion_matrix(y_test, y_pred_bin).ravel()

    test_precision = (tp / (tp + fp)) * 100.0 if (tp + fp) > 0 else 0.0
    test_recall = (tp / (tp + fn)) * 100.0 if (tp + fn) > 0 else 0.0

    print(f" -> Test ROC-AUC:  {roc_auc:.4f}")
    print(f" -> Test PR-AUC:   {pr_auc:.4f}")
    print(f" -> Optimal Threshold for Precision >= 75%: {eval_th:.4f}")
    print(f" -> At Threshold {eval_th:.4f}:")
    print(f"    Precision: {test_precision:.1f}% {'[PASS >= 75%]' if test_precision >= 75.0 else '[BELOW]'}")
    print(f"    Recall:    {test_recall:.1f}% | TP: {tp} | FP: {fp} | FN: {fn} | TN: {tn}")

    # 5. Feature Importance Analysis (Gain & Split)
    print(f"[5/5] Extracting Feature Importance (Gain & Split)...", flush=True)
    gain_importances = model.feature_importance(importance_type="gain")
    split_importances = model.feature_importance(importance_type="split")

    total_gain = sum(gain_importances) + 1e-12
    feat_rankings = []

    for name, g, s in zip(available_cols, gain_importances, split_importances):
        gain_pct = (g / total_gain) * 100.0
        feat_rankings.append({
            "feature": name,
            "gain_pct": round(gain_pct, 2),
            "split_count": int(s),
            "gain_raw": round(float(g), 2),
        })

    feat_rankings.sort(key=lambda x: x["gain_pct"], reverse=True)

    print("\n=== TOP 10 MOST POWERFUL FEATURES (by Information Gain %) ===")
    for i, fr in enumerate(feat_rankings[:10], 1):
        bar = "█" * int(fr["gain_pct"] / 2)
        print(f"  #{i:02d} {fr['feature']:<16} {fr['gain_pct']:>5.1f}% | Splits: {fr['split_count']:>3d} | {bar}")

    summary = {
        "timestamp": datetime.now(JST).isoformat(),
        "dataset": str(parquet_path),
        "total_samples": total_count,
        "train_samples": len(X_train),
        "test_samples": len(X_test),
        "target_col": target_col,
        "positive_rate_pct": round(pos_rate * 100.0, 2),
        "best_iteration": model.best_iteration,
        "metrics": {
            "roc_auc": round(roc_auc, 4),
            "pr_auc": round(pr_auc, 4),
            "eval_threshold": round(eval_th, 4),
            "test_precision_pct": round(test_precision, 1),
            "test_recall_pct": round(test_recall, 1),
            "tp": int(tp),
            "fp": int(fp),
            "fn": int(fn),
            "tn": int(tn),
        },
        "feature_rankings": feat_rankings,
    }

    metrics_file.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nWROTE model metrics to {metrics_file}", flush=True)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Self-Improving ML Model Trainer")
    ap.add_argument("--parquet", default=str(AG / "data" / "ml_spine" / "feature_lake" / "features_date=2026-11-11.parquet"))
    ap.add_argument("--out-dir", default=str(AG / "data" / "ml_spine" / "models"))
    args = ap.parse_args()

    p_path = Path(args.parquet)
    if not p_path.exists():
        print(f"ERROR: Parquet file not found: {p_path}")
        return 1

    train_model(p_path, Path(args.out_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
