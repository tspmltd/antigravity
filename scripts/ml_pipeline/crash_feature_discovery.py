#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Crash Feature Discovery & Counterfactual Simulator (Cold Path DuckDB/Parquet).

Role:
  Offline Feature Discovery Agent on Agy Cold Path.
  Discovers pre-crash microstructure signals to power Veto/Pull execution gates.

Tasks:
  1. Feature Generation: DuckDB SQL Window Functions across orderbook_micro Parquet.
  2. Target Definition: y_is_crash_3s (MDD <= -2.0bp within 3.0s).
  3. Screening: LightGBM Information Gain, SHAP values, Spearman Rank Correlation -> Top 5 Features.
  4. Counterfactual Test: Evaluates Good Skip vs Bad Skip -> Net Delta bp.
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
from scipy.stats import spearmanr
import shap

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

JST = timezone(timedelta(hours=9))
OUT_PARQUET = AG / "data" / "ml_spine" / "crash_discovery_dataset.parquet"
REPORT_JSON = AG / "data" / "ml_spine" / "models" / "crash_top5_discovery_report.json"


def run_feature_generation(input_glob: str, out_parquet: Path, max_rows: int = 500000) -> Path:
    out_parquet.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    
    print(f"[Step 1] Generating Pre-crash Microstructure Features via DuckDB SQL...", flush=True)
    print(f" -> Input: {input_glob}", flush=True)
    print(f" -> Output: {out_parquet}", flush=True)

    sql = f"""
    COPY (
        WITH base_book AS (
            SELECT
                timestamp,
                mid_price,
                ((best_ask - best_bid) / NULLIF(mid_price, 0)) * 10000.0 AS spread_bp,
                micro_dev,
                imbalance AS wobi_l1,
                bid_depth_1,
                ask_depth_1,
                total_bid_depth,
                total_ask_depth,
                CASE WHEN bid_depth_1 <= 0.015 THEN 1.0 ELSE 0.0 END AS tip_thin_bid,
                CASE WHEN ask_depth_1 <= 0.015 THEN 1.0 ELSE 0.0 END AS tip_thin_ask,
                cancel_rate,
                refill_rate,
                (cancel_rate - refill_rate) AS cancel_minus_refill,
                taker_aggressiveness,
                (taker_volume_bid - taker_volume_ask) AS taker_delta,
                taker_volume_ask,
                taker_volume_bid,
                -- Window functions for past 1.0s (~10 ticks at 100ms)
                LAG(mid_price, 10)       OVER (ORDER BY timestamp) AS prev_mid_1s,
                LAG(total_bid_depth, 10) OVER (ORDER BY timestamp) AS prev_bid_depth_1s,
                LAG(total_ask_depth, 10) OVER (ORDER BY timestamp) AS prev_ask_depth_1s,
                LAG(bid_depth_1, 10)     OVER (ORDER BY timestamp) AS prev_bid_depth_1_1s,
                LAG(((best_ask - best_bid) / NULLIF(mid_price, 0)) * 10000.0, 10) OVER (ORDER BY timestamp) AS prev_spread_1s,
                LAG(imbalance, 10)       OVER (ORDER BY timestamp) AS prev_wobi_1s,
                -- Future price windows for Crash Labeling
                LEAD(mid_price, 2)  OVER (ORDER BY timestamp) AS fwd_mid_200ms,
                LEAD(mid_price, 10) OVER (ORDER BY timestamp) AS fwd_mid_1s,
                LEAD(mid_price, 30) OVER (ORDER BY timestamp) AS fwd_mid_3s,
                -- Minimum mid price within next 3.0 seconds (30 ticks)
                MIN(mid_price) OVER (ORDER BY timestamp ROWS BETWEEN 1 FOLLOWING AND 30 FOLLOWING) AS fwd_min_mid_3s
            FROM read_parquet('{input_glob}', union_by_name = true)
            WHERE mid_price IS NOT NULL AND mid_price > 0
        ),
        features_and_labels AS (
            SELECT
                timestamp,
                mid_price,

                -- 1. Static / Instantaneous Microstructure Features
                spread_bp,
                micro_dev,
                wobi_l1,
                tip_thin_bid,
                tip_thin_ask,
                cancel_rate,
                refill_rate,
                cancel_minus_refill,
                taker_aggressiveness,
                taker_delta,
                LN((total_bid_depth + 1e-6) / (total_ask_depth + 1e-6)) AS log_depth_ratio_l5,
                LN((bid_depth_1 + 1e-6)     / (ask_depth_1 + 1e-6))     AS log_depth_ratio_l1,

                -- 2. Dynamic Pre-Crash Indicators
                -- Queue Decay (買い板蒸発速度)
                (total_bid_depth - prev_bid_depth_1s) / NULLIF(prev_bid_depth_1s, 0) AS bid_depth_decay_1s,
                -- L1 Queue Decay (最良買い板の蒸発速度)
                (bid_depth_1 - prev_bid_depth_1_1s) / NULLIF(prev_bid_depth_1_1s, 0) AS l1_bid_decay_1s,
                -- Ask Stacking (売り板急速蓄積速度)
                (total_ask_depth - prev_ask_depth_1s) / NULLIF(prev_ask_depth_1s, 0) AS ask_depth_growth_1s,
                -- WOBI Velocity (板不均衡の急激な下押し勾配)
                (wobi_l1 - prev_wobi_1s) AS wobi_velocity_1s,
                -- Spread Widening Acceleration (スプレッド拡大速度)
                (spread_bp - prev_spread_1s) AS spread_widening_1s,
                -- Price Momentum (直近1秒の下落モメンタム)
                ((mid_price - prev_mid_1s) / prev_mid_1s) * 10000.0 AS ret_past_1s_bp,
                -- Composite Toxicity (板枯渇 x キャンセル急増)
                CASE WHEN tip_thin_bid = 1.0 THEN cancel_rate ELSE 0.0 END AS thin_bid_x_cancel,
                -- Taker Sell Penetration (成行売り連続性)
                CASE WHEN taker_volume_ask > 0.01 THEN 1.0 ELSE 0.0 END AS taker_sell_burst,

                -- 3. Target Variables
                ((fwd_mid_200ms - mid_price) / mid_price) * 10000.0 AS y_ret_200ms_bp,
                ((fwd_mid_1s    - mid_price) / mid_price) * 10000.0 AS y_ret_1s_bp,
                ((fwd_mid_3s    - mid_price) / mid_price) * 10000.0 AS y_ret_3s_bp,
                ((fwd_min_mid_3s - mid_price) / mid_price) * 10000.0 AS y_mdd_3s_bp,
                -- Crash Label: 3秒以内に -2.0bp 以上の急落が発生したか
                CASE WHEN ((fwd_min_mid_3s - mid_price) / mid_price) * 10000.0 <= -2.0 THEN 1 ELSE 0 END AS y_is_crash_3s

            FROM base_book
            WHERE prev_mid_1s IS NOT NULL AND fwd_mid_3s IS NOT NULL
        )
        SELECT * FROM features_and_labels
        LIMIT {max_rows}
    ) TO '{out_parquet}' (FORMAT PARQUET);
    """
    con.execute(sql)
    print(f" -> Successfully compiled feature dataset to {out_parquet}", flush=True)
    return out_parquet


def run_screening_and_counterfactual(dataset_parquet: Path) -> Dict[str, Any]:
    print(f"[Step 2 & 3] Screening Top 5 Features via LightGBM, SHAP, and Spearman Rank Correlation...", flush=True)
    df = pd.read_parquet(dataset_parquet)
    print(f" -> Loaded {len(df):,} samples. Total crashes (y_is_crash_3s=1): {df['y_is_crash_3s'].sum():,} ({df['y_is_crash_3s'].mean()*100:.2f}%)", flush=True)

    feature_cols = [
        "spread_bp",
        "micro_dev",
        "wobi_l1",
        "tip_thin_bid",
        "cancel_rate",
        "refill_rate",
        "cancel_minus_refill",
        "taker_aggressiveness",
        "taker_delta",
        "log_depth_ratio_l5",
        "log_depth_ratio_l1",
        "bid_depth_decay_1s",
        "l1_bid_decay_1s",
        "ask_depth_growth_1s",
        "wobi_velocity_1s",
        "spread_widening_1s",
        "ret_past_1s_bp",
        "thin_bid_x_cancel",
        "taker_sell_burst",
    ]

    # Clean NaNs and Infs and enforce float dtype
    df_clean = df[feature_cols + ["y_is_crash_3s", "y_mdd_3s_bp", "y_ret_3s_bp"]].copy()
    for col in feature_cols:
        df_clean[col] = pd.to_numeric(df_clean[col], errors="coerce").fillna(0.0).astype(float)
    df_clean["y_is_crash_3s"] = df_clean["y_is_crash_3s"].astype(int)
    df_clean["y_mdd_3s_bp"] = df_clean["y_mdd_3s_bp"].astype(float)
    df_clean["y_ret_3s_bp"] = df_clean["y_ret_3s_bp"].astype(float)

    # 1. Spearman Rank Correlation with MDD (more negative MDD = worse crash)
    spearman_scores = {}
    for col in feature_cols:
        r = df_clean[col].corr(df_clean["y_mdd_3s_bp"], method="spearman")
        spearman_scores[col] = float(r) if not np.isnan(r) else 0.0

    # 2. Time-series Split (80% Train, 20% Test)
    split_idx = int(len(df_clean) * 0.8)
    train_df = df_clean.iloc[:split_idx]
    test_df = df_clean.iloc[split_idx:].copy()

    X_train = train_df[feature_cols]
    y_train = train_df["y_is_crash_3s"]
    X_test = test_df[feature_cols]
    y_test = test_df["y_is_crash_3s"]

    # 3. LightGBM Training
    pos_weight = (len(y_train) - y_train.sum()) / max(1, y_train.sum())
    params = {
        "objective": "binary",
        "metric": ["auc", "average_precision"],
        "boosting_type": "gbdt",
        "learning_rate": 0.05,
        "num_leaves": 31,
        "scale_pos_weight": min(pos_weight, 25.0), # balanced weight
        "verbose": -1,
        "random_state": 42,
    }
    trn_data = lgb.Dataset(X_train, label=y_train)
    val_data = lgb.Dataset(X_test, label=y_test, reference=trn_data)

    bst = lgb.train(
        params,
        trn_data,
        num_boost_round=150,
        valid_sets=[val_data],
    )

    # 4. Feature Importance (Gain & Split)
    gain_imp = bst.feature_importance(importance_type="gain")
    split_imp = bst.feature_importance(importance_type="split")
    total_gain = sum(gain_imp) + 1e-9

    feature_ranking = []
    for col, g, s in zip(feature_cols, gain_imp, split_imp):
        feature_ranking.append({
            "feature": col,
            "gain_pct": round(float(g / total_gain * 100.0), 2),
            "split_count": int(s),
            "spearman_corr_mdd": round(spearman_scores[col], 4),
        })
    feature_ranking.sort(key=lambda x: x["gain_pct"], reverse=True)

    # 5. SHAP values on Test Sample (TreeExplainer)
    print(" -> Computing SHAP values for Non-linear Feature Interactions...", flush=True)
    sample_shap = X_test.iloc[:2000]
    explainer = shap.TreeExplainer(bst)
    shap_vals = explainer.shap_values(sample_shap)
    # Binary LightGBM in shap: shap_vals is either list of [neg, pos] or just array
    if isinstance(shap_vals, list):
        mean_abs_shap = np.abs(shap_vals[1]).mean(axis=0)
    else:
        mean_abs_shap = np.abs(shap_vals).mean(axis=0)

    for i, col in enumerate(feature_cols):
        for r in feature_ranking:
            if r["feature"] == col:
                r["mean_shap"] = round(float(mean_abs_shap[i]), 5)

    top5 = feature_ranking[:5]
    print("\n=== TOP 5 PRE-CRASH FEATURES EXTRACTED ===")
    for rank, item in enumerate(top5, 1):
        print(f"#{rank} {item['feature']:20s} Gain: {item['gain_pct']:5.2f}% | Spearman: {item['spearman_corr_mdd']:+.4f} | SHAP: {item['mean_shap']:.5f}")

    # =========================================================================
    # [Step 4] Counterfactual Test (反実仮想テスト: Good Skip vs Bad Skip)
    # =========================================================================
    print(f"\n[Step 4] Running Counterfactual Test (Veto / Pull Simulation on Test Set)...", flush=True)
    test_preds = bst.predict(X_test)
    test_df["pred_prob"] = test_preds

    # Sweep threshold to find Optimal Net Delta bp
    # Good Skip: Veto triggered when crash actually occurred (avoided loss = |y_mdd_3s_bp|)
    # Bad Skip: Veto triggered when NO crash occurred and market rallied (missed upside = y_ret_3s_bp if > 0)
    cf_results = []
    best_net_delta = -999999.0
    best_th = 0.5

    for th in np.linspace(0.1, 0.9, 17):
        veto_mask = test_df["pred_prob"] >= th
        n_vetos = int(veto_mask.sum())
        if n_vetos == 0:
            continue

        good_skips = (veto_mask & (test_df["y_is_crash_3s"] == 1))
        bad_skips = (veto_mask & (test_df["y_is_crash_3s"] == 0))

        # Avoided loss (positive contribution)
        loss_saved_bp = float(np.abs(test_df.loc[good_skips, "y_mdd_3s_bp"]).sum())
        # Missed opportunity cost (negative drag: only count if market actually moved favorably)
        favorable_missed_bp = float(np.maximum(0.0, test_df.loc[bad_skips, "y_ret_3s_bp"]).sum())

        net_delta_bp = loss_saved_bp - favorable_missed_bp
        precision = float(good_skips.sum() / n_vetos * 100.0) if n_vetos > 0 else 0.0
        recall = float(good_skips.sum() / max(1, test_df["y_is_crash_3s"].sum()) * 100.0)

        cf_results.append({
            "threshold": round(float(th), 3),
            "veto_count": n_vetos,
            "precision_pct": round(precision, 2),
            "recall_pct": round(recall, 2),
            "good_skips": int(good_skips.sum()),
            "bad_skips": int(bad_skips.sum()),
            "loss_saved_bp": round(loss_saved_bp, 2),
            "missed_upside_bp": round(favorable_missed_bp, 2),
            "net_delta_bp": round(net_delta_bp, 2),
        })

        if net_delta_bp > best_net_delta:
            best_net_delta = net_delta_bp
            best_th = float(th)

    # Individual Top Feature Single-Trigger Counterfactuals
    print("\nEvaluating Individual Top 5 Feature Single-Trigger Counterfactuals...")
    single_feature_cf = {}
    for item in top5:
        feat = item["feature"]
        # Determine whether high or low values trigger adverse move based on spearman corr
        vals = test_df[feat]
        if item["spearman_corr_mdd"] < 0:
            # Positive value correlates with negative MDD (higher = crash)
            q_thresh = float(vals.quantile(0.95))
            trigger_mask = (vals >= q_thresh)
            rule_str = f"{feat} >= {q_thresh:.3f}"
        else:
            # Negative value correlates with negative MDD (lower = crash)
            q_thresh = float(vals.quantile(0.05))
            trigger_mask = (vals <= q_thresh)
            rule_str = f"{feat} <= {q_thresh:.3f}"

        n_trig = int(trigger_mask.sum())
        if n_trig > 0:
            g_skip = (trigger_mask & (test_df["y_is_crash_3s"] == 1))
            b_skip = (trigger_mask & (test_df["y_is_crash_3s"] == 0))
            saved = float(np.abs(test_df.loc[g_skip, "y_mdd_3s_bp"]).sum())
            missed = float(np.maximum(0.0, test_df.loc[b_skip, "y_ret_3s_bp"]).sum())
            net_d = saved - missed
            prec = float(g_skip.sum() / n_trig * 100.0)
            rec = float(g_skip.sum() / max(1, test_df["y_is_crash_3s"].sum()) * 100.0)
            single_feature_cf[feat] = {
                "rule": rule_str,
                "triggers": n_trig,
                "precision_pct": round(prec, 2),
                "recall_pct": round(rec, 2),
                "saved_bp": round(saved, 2),
                "missed_bp": round(missed, 2),
                "net_delta_bp": round(net_d, 2),
            }

    summary_report = {
        "timestamp": datetime.now(JST).isoformat(),
        "dataset": str(dataset_parquet),
        "total_samples": len(df_clean),
        "test_samples": len(test_df),
        "total_crashes_test": int(test_df["y_is_crash_3s"].sum()),
        "top5_features": top5,
        "single_feature_counterfactual": single_feature_cf,
        "ensemble_counterfactual_sweep": cf_results,
        "optimal_operating_point": next((x for x in cf_results if x["threshold"] == round(best_th, 3)), None),
    }

    REPORT_JSON.parent.mkdir(parents=True, exist_ok=True)
    REPORT_JSON.write_text(json.dumps(summary_report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n -> Full Discovery & Counterfactual Report written to {REPORT_JSON}", flush=True)

    return summary_report


def main() -> int:
    ap = argparse.ArgumentParser()
    # Use recent days of high-quality partition data
    ap.add_argument("--input-glob", default=str(AG / "data/parquet/orderbook_micro/date=2026-11-12/*.parquet"))
    ap.add_argument("--out-parquet", default=str(OUT_PARQUET))
    ap.add_argument("--max-rows", type=int, default=300000)
    args = ap.parse_args()

    parquet_path = run_feature_generation(args.input_glob, Path(args.out_parquet), max_rows=args.max_rows)
    run_screening_and_counterfactual(parquet_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
