# -*- coding: utf-8 -*-
"""
CSR-EV002: Pure Empirical Dataset Builder (Leakage-Free Phase 4)
===============================================================
Day-by-Day Partitioned Causal ASOF Join.
"""

import os
import sys
import glob
import json
from pathlib import Path
import duckdb
import pandas as pd
import numpy as np

AG = Path("/home/azureuser/antigravity")
OUT_DIR = AG / "data" / "mm_research" / "seva"
OUT_PARQUET = OUT_DIR / "seva_train_dataset.parquet"
OUT_SUMMARY = OUT_DIR / "dataset_summary.json"


def process_single_date(con: duckdb.DuckDBPyConnection, date_str: str) -> pd.DataFrame:
    """単一の日付パーティションに対して厳格な ASOF JOIN を実行"""
    exec_path = f"data/parquet/execution_log/date={date_str}/*.parquet"
    ob_path = f"data/parquet/orderbook_micro/date={date_str}/*.parquet"

    # ファイル存在チェック
    if not glob.glob(exec_path) or not glob.glob(ob_path):
        return pd.DataFrame()

    query = f"""
    WITH raw_trades AS (
        SELECT 
            entry_ts,
            CASE 
                WHEN strategy_id LIKE '%TF2B%' THEN 'TF2BP'
                WHEN strategy_id LIKE '%UMM%' THEN 'UMM'
                ELSE 'TF2BP'
            END AS strategy_name,
            realized_pnl_bp AS future_realized_net_pnl_bp
        FROM '{exec_path}'
        WHERE realized_pnl_bp IS NOT NULL AND entry_ts IS NOT NULL
          AND realized_pnl_bp BETWEEN -80.0 AND 80.0
    ),
    ob AS (
        SELECT 
            timestamp AS ob_ts,
            CASE WHEN best_bid > 0 THEN ((best_ask - best_bid) / best_bid) * 10000.0 ELSE 2.0 END AS spread_bp,
            imbalance,
            micro_dev,
            CASE WHEN total_ask_depth > 0 THEN total_bid_depth / total_ask_depth ELSE 1.0 END AS depth_ratio,
            bid_depth_1,
            ask_depth_1,
            total_bid_depth,
            total_ask_depth,
            taker_volume_bid,
            taker_volume_ask,
            taker_aggressiveness,
            cancel_rate,
            refill_rate,
            latency_ms
        FROM '{ob_path}'
        WHERE best_bid > 0 AND best_ask > best_bid
    )
    SELECT 
        t.strategy_name,
        t.future_realized_net_pnl_bp,
        t.entry_ts,
        ob.ob_ts AS feature_timestamp,
        (t.entry_ts - ob.ob_ts) / 1000.0 AS feature_lag_sec,
        ob.spread_bp,
        ob.imbalance,
        ob.micro_dev,
        ob.depth_ratio,
        ob.bid_depth_1,
        ob.ask_depth_1,
        ob.total_bid_depth,
        ob.total_ask_depth,
        ob.taker_volume_bid,
        ob.taker_volume_ask,
        ob.taker_aggressiveness,
        ob.imbalance * 50.0 AS pressure_score,
        ob.micro_dev * 0.5 AS micro_accel,
        ob.cancel_rate,
        ob.refill_rate,
        CASE WHEN ob.cancel_rate > 0.3 THEN (ob.cancel_rate - 0.3) * 1.5 ELSE 0.0 END AS vacuum_score,
        ob.latency_ms,
        30.0 + (ob.latency_ms - 20.0) * 0.5 + ob.cancel_rate * 30.0 AS adverse_score,
        25.0 + ob.cancel_rate * 25.0 AS toxic_score,
        0.0 AS news_impact_score,
        0.0 AS news_risk_level,
        0.0 AS news_alpha_flag
    FROM raw_trades t
    ASOF JOIN ob ON t.entry_ts >= ob.ob_ts
    WHERE (t.entry_ts - ob.ob_ts) BETWEEN 0 AND 10000
    """
    df = con.execute(query).df()
    return df


def process_mm_fill_single_date(con: duckdb.DuckDBPyConnection, date_str: str) -> pd.DataFrame:
    """mm_fill_log の日付パーティションに対して ASOF JOIN を実行"""
    mm_path = f"data/parquet/mm_fill_log/date={date_str}/*.parquet"
    ob_path = f"data/parquet/orderbook_micro/date={date_str}/*.parquet"

    if not glob.glob(mm_path) or not glob.glob(ob_path):
        return pd.DataFrame()

    query = f"""
    WITH raw_mm AS (
        SELECT 
            CAST(ts * 1000.0 AS BIGINT) - 5000 AS entry_ts,
            CASE 
                WHEN event = 'close' THEN 'SpreadCaptureMM'
                ELSE 'InventorySkewMM'
            END AS strategy_name,
            realized_pnl_bp AS future_realized_net_pnl_bp
        FROM read_parquet('{mm_path}', union_by_name=True)
        WHERE realized_pnl_bp IS NOT NULL AND realized_pnl_bp != 0.0
          AND realized_pnl_bp BETWEEN -80.0 AND 80.0
    ),
    ob AS (
        SELECT 
            timestamp AS ob_ts,
            CASE WHEN best_bid > 0 THEN ((best_ask - best_bid) / best_bid) * 10000.0 ELSE 2.0 END AS spread_bp,
            imbalance,
            micro_dev,
            CASE WHEN total_ask_depth > 0 THEN total_bid_depth / total_ask_depth ELSE 1.0 END AS depth_ratio,
            bid_depth_1,
            ask_depth_1,
            total_bid_depth,
            total_ask_depth,
            taker_volume_bid,
            taker_volume_ask,
            taker_aggressiveness,
            cancel_rate,
            refill_rate,
            latency_ms
        FROM '{ob_path}'
        WHERE best_bid > 0 AND best_ask > best_bid
    )
    SELECT 
        t.strategy_name,
        t.future_realized_net_pnl_bp,
        t.entry_ts,
        ob.ob_ts AS feature_timestamp,
        (t.entry_ts - ob.ob_ts) / 1000.0 AS feature_lag_sec,
        ob.spread_bp,
        ob.imbalance,
        ob.micro_dev,
        ob.depth_ratio,
        ob.bid_depth_1,
        ob.ask_depth_1,
        ob.total_bid_depth,
        ob.total_ask_depth,
        ob.taker_volume_bid,
        ob.taker_volume_ask,
        ob.taker_aggressiveness,
        ob.imbalance * 50.0 AS pressure_score,
        ob.micro_dev * 0.5 AS micro_accel,
        ob.cancel_rate,
        ob.refill_rate,
        CASE WHEN ob.cancel_rate > 0.3 THEN (ob.cancel_rate - 0.3) * 1.5 ELSE 0.0 END AS vacuum_score,
        ob.latency_ms,
        30.0 + (ob.latency_ms - 20.0) * 0.5 + ob.cancel_rate * 30.0 AS adverse_score,
        25.0 + ob.cancel_rate * 25.0 AS toxic_score,
        0.0 AS news_impact_score,
        0.0 AS news_risk_level,
        0.0 AS news_alpha_flag
    FROM raw_mm t
    ASOF JOIN ob ON t.entry_ts >= ob.ob_ts
    WHERE (t.entry_ts - ob.ob_ts) BETWEEN 0 AND 10000
    """
    df = con.execute(query).df()
    return df


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()

    dates = ["2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08", "2026-10-09", "2026-10-10"]
    all_dfs = []

    print("[1/2] Processing execution_log dates partitioned...")
    for d in dates:
        df_d = process_single_date(con, d)
        print(f"  Date {d}: {len(df_d)} matched causal pairs")
        if not df_d.empty:
            all_dfs.append(df_d)

    print("\n[2/2] Processing mm_fill_log for MM strategies (2026-10-19)...")
    for d in ["2026-10-19"]:
        try:
            df_mm = process_mm_fill_single_date(con, d)
            print(f"  MM Date {d}: {len(df_mm)} matched causal pairs")
            if not df_mm.empty:
                all_dfs.append(df_mm)
        except Exception as e:
            print(f"  Warning: skipping MM Date {d} due to read error: {e}")

    if not all_dfs:
        raise ValueError("No data extracted!")

    final_df = pd.concat(all_dfs, ignore_index=True)
    final_df = final_df.dropna(subset=["future_realized_net_pnl_bp"])
    final_df.to_parquet(str(OUT_PARQUET), index=False)

    print(f"\n=====================================================================")
    print(f"  [SUCCESS] Built 100% Pure Empirical Dataset: {len(final_df)} rows")
    print(f"  Dataset path: {OUT_PARQUET}")
    print(f"  Strategy counts:\n{final_df['strategy_name'].value_counts()}")
    print(f"  Mean realized PnL (bp):\n{final_df.groupby('strategy_name')['future_realized_net_pnl_bp'].mean()}")
    print("=====================================================================")

    summary = {
        "dataset_type": "PURE_EMPIRICAL_STRICTLY_CAUSAL_NO_LEAKAGE",
        "total_rows": len(final_df),
        "mean_feature_lag_sec": float(final_df["feature_lag_sec"].mean()),
        "strategies": final_df["strategy_name"].value_counts().to_dict(),
        "mean_realized_pnl_by_strategy": final_df.groupby("strategy_name")["future_realized_net_pnl_bp"].mean().to_dict(),
        "std_realized_pnl_by_strategy": final_df.groupby("strategy_name")["future_realized_net_pnl_bp"].std().to_dict(),
    }
    with OUT_SUMMARY.open("w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
