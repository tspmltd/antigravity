# -*- coding: utf-8 -*-
"""
CSR-595 / CSR-595b: DEV Agent Ground Truth Dataset Builder
=========================================================
Rule:
    - 4Agent出力 (trend_strength, fake_breakout, veto, micro_dev等) は全て「入力特徴量 X」
    - 教師ラベル Y は「未来の客観的市場結果 (future_return_bp / target_direction)」
    - 4Agentの判断 (BUY/SELL) を模倣（Distillation）することを厳禁とする。
    - PyArrow による厳格な事前整合性チェックで書き込み中/破損ファイルを自動除外。
"""

import os
import sys
import glob
import json
import time
from pathlib import Path
import duckdb
import pandas as pd
import numpy as np
import pyarrow.parquet as pq

AG = Path("/home/azureuser/antigravity")
OUT_DIR = AG / "data" / "mm_research" / "dev_agent"
OUT_DIR.mkdir(parents=True, exist_ok=True)
OUT_PARQUET = OUT_DIR / "dev_agent_dataset.parquet"
OUT_SUMMARY = OUT_DIR / "dataset_summary.json"


def get_safe_parquet_files(dir_path: Path, max_files: int = 5000) -> list:
    """pyarrow でメタデータが正常に読める健全な parquet ファイルのみを抽出"""
    safe_files = []
    # 直近の書き込み中ファイルを除外するため更新日時順ソート
    files = sorted(dir_path.glob("*.parquet"))
    # 末尾の最新2ファイルは書き込み中の可能性があるためスキップ
    target_files = files[:-2] if len(files) > 2 else files

    for f in target_files:
        try:
            if f.stat().st_size > 500:
                _ = pq.ParquetFile(f)
                safe_files.append(str(f))
                if len(safe_files) >= max_files:
                    break
        except Exception:
            pass
    return safe_files


def process_single_date(con: duckdb.DuckDBPyConnection, date_str: str) -> pd.DataFrame:
    """1日分のデータに対して ASOF JOIN を実行し、特徴量と未来の市場結果を結合"""
    ob_dir = AG / "data" / "parquet" / "orderbook_micro" / f"date={date_str}"
    fusion_dir = AG / "data" / "parquet" / "fusion_log" / f"date={date_str}"

    if not ob_dir.exists() or not fusion_dir.exists():
        return pd.DataFrame()

    ob_files = get_safe_parquet_files(ob_dir)
    fusion_files = get_safe_parquet_files(fusion_dir)

    if not ob_files or not fusion_files:
        return pd.DataFrame()

    try:
        # 一時ビューを作成
        con.execute(f"CREATE OR REPLACE VIEW ob_raw AS SELECT * FROM read_parquet({ob_files}, union_by_name=true);")
        con.execute(f"CREATE OR REPLACE VIEW fusion_raw AS SELECT * FROM read_parquet({fusion_files}, union_by_name=true);")

        query = """
        WITH 
        -- 1. クリーンな Orderbook タイムライン
        ob_clean AS (
            SELECT 
                timestamp AS ob_ts,
                mid_price,
                CASE WHEN best_bid > 0 THEN ((best_ask - best_bid) / best_bid) * 10000.0 ELSE 2.0 END AS spread_bp,
                imbalance,
                micro_dev,
                CASE WHEN total_ask_depth > 0 THEN total_bid_depth / total_ask_depth ELSE 1.0 END AS depth_ratio,
                bid_depth_1,
                ask_depth_1,
                taker_volume_bid,
                taker_volume_ask,
                taker_aggressiveness,
                cancel_rate,
                refill_rate,
                latency_ms
            FROM ob_raw
            WHERE mid_price > 0 AND best_bid > 0 AND best_ask > best_bid
        ),

        -- 2. Fusion ログ
        fusion_clean AS (
            SELECT 
                timestamp AS fusion_ts,
                trend_direction,
                trend_strength,
                regime_tag,
                pressure_side,
                pressure_score,
                fake_breakout_flag,
                latency_risk_flag,
                final_confidence,
                action AS council_action,
                adverse_warning_flag,
                adverse_risk_score
            FROM fusion_raw
            WHERE timestamp IS NOT NULL
        ),

        -- 3. Fusion 時点 T0 における直前の板情報結合 (ASOF: ob_ts <= fusion_ts)
        current_state AS (
            SELECT 
                f.fusion_ts,
                f.trend_direction,
                f.trend_strength,
                f.regime_tag,
                f.pressure_side,
                f.pressure_score,
                f.fake_breakout_flag,
                f.latency_risk_flag,
                f.final_confidence,
                f.council_action,
                f.adverse_warning_flag,
                f.adverse_risk_score,
                ob.mid_price AS mid_p0,
                ob.spread_bp,
                ob.imbalance,
                ob.micro_dev,
                ob.depth_ratio,
                ob.bid_depth_1,
                ob.ask_depth_1,
                ob.taker_volume_bid,
                ob.taker_volume_ask,
                ob.taker_aggressiveness,
                ob.cancel_rate,
                ob.refill_rate,
                ob.latency_ms
            FROM fusion_clean f
            ASOF JOIN ob_clean ob
              ON f.fusion_ts >= ob.ob_ts
            WHERE ob.mid_price IS NOT NULL
        ),

        -- 4. 未来価格 (T0 + 30s, T0 + 60s, T0 + 120s) の引き当て
        future_30s AS (
            SELECT 
                c.fusion_ts,
                ob.mid_price AS mid_p30
            FROM current_state c
            ASOF JOIN ob_clean ob
              ON (c.fusion_ts + 30000) >= ob.ob_ts
        ),
        future_60s AS (
            SELECT 
                c.fusion_ts,
                ob.mid_price AS mid_p60
            FROM current_state c
            ASOF JOIN ob_clean ob
              ON (c.fusion_ts + 60000) >= ob.ob_ts
        ),
        future_120s AS (
            SELECT 
                c.fusion_ts,
                ob.mid_price AS mid_p120
            FROM current_state c
            ASOF JOIN ob_clean ob
              ON (c.fusion_ts + 120000) >= ob.ob_ts
        )

        -- 5. 結合と客観的リターン Ground Truth 算出
        SELECT 
            c.fusion_ts AS timestamp,
            c.trend_direction,
            c.trend_strength,
            c.regime_tag,
            c.pressure_side,
            c.pressure_score,
            c.fake_breakout_flag,
            c.latency_risk_flag,
            c.final_confidence,
            c.council_action,
            c.adverse_warning_flag,
            c.adverse_risk_score,
            c.mid_p0,
            c.spread_bp,
            c.imbalance,
            c.micro_dev,
            c.depth_ratio,
            c.bid_depth_1,
            c.ask_depth_1,
            c.taker_volume_bid,
            c.taker_volume_ask,
            c.taker_aggressiveness,
            c.cancel_rate,
            c.refill_rate,
            c.latency_ms,
            -- 未来価格 & 客観的市場リターン (bp)
            f30.mid_p30,
            ROUND(((f30.mid_p30 - c.mid_p0) / c.mid_p0) * 10000.0, 3) AS future_return_30s_bp,
            f60.mid_p60,
            ROUND(((f60.mid_p60 - c.mid_p0) / c.mid_p0) * 10000.0, 3) AS future_return_60s_bp,
            f120.mid_p120,
            ROUND(((f120.mid_p120 - c.mid_p0) / c.mid_p0) * 10000.0, 3) AS future_return_120s_bp
        FROM current_state c
        LEFT JOIN future_30s f30 ON c.fusion_ts = f30.fusion_ts
        LEFT JOIN future_60s f60 ON c.fusion_ts = f60.fusion_ts
        LEFT JOIN future_120s f120 ON c.fusion_ts = f120.fusion_ts
        WHERE f60.mid_p60 IS NOT NULL
        """
        df = con.execute(query).df()
        return df
    except Exception as e:
        print(f"[{date_str}] Error during processing: {e}")
        return pd.DataFrame()


def main():
    print("=" * 70)
    print("CSR-595 / CSR-595b: DEV Agent Ground Truth Dataset Builder Starting...")
    print("=" * 70)

    con = duckdb.connect()
    con.execute("SET preserve_insertion_order = false;")

    # 直近の日付（2026-10-18, 2026-10-19）
    target_dates = ["2026-10-18", "2026-10-19"]
    print(f"Targeting dates: {target_dates}")

    all_frames = []
    for d in target_dates:
        t0 = time.time()
        print(f"Processing date={d}...", end=" ", flush=True)
        df_d = process_single_date(con, d)
        elapsed = time.time() - t0
        if not df_d.empty:
            print(f"DONE ({len(df_d):,} rows, {elapsed:.2f}s)")
            all_frames.append(df_d)
        else:
            print(f"SKIPPED/EMPTY ({elapsed:.2f}s)")

    if not all_frames:
        print("Error: No data processed. Exiting.")
        sys.exit(1)

    print("Concatenating all partitions...")
    full_df = pd.concat(all_frames, ignore_index=True)

    # 重複除去（ミリ秒タイムスタンプ）
    full_df = full_df.drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)

    # ターゲットラベル（客観的市場結果 Ground Truth）の作成
    # 閾値: ±5.0 bp (Head of Agent 指示)
    UP_THRESH = 5.0
    DOWN_THRESH = -5.0

    conditions = [
        full_df["future_return_60s_bp"] >= UP_THRESH,
        full_df["future_return_60s_bp"] <= DOWN_THRESH,
    ]
    choices = [1, -1]  # 1: UP, -1: DOWN
    full_df["target_direction_60s"] = np.select(conditions, choices, default=0)  # 0: NEUTRAL

    # 30s, 120s も同様に付与
    full_df["target_direction_30s"] = np.select(
        [full_df["future_return_30s_bp"] >= UP_THRESH, full_df["future_return_30s_bp"] <= DOWN_THRESH],
        [1, -1], default=0
    )
    full_df["target_direction_120s"] = np.select(
        [full_df["future_return_120s_bp"] >= UP_THRESH, full_df["future_return_120s_bp"] <= DOWN_THRESH],
        [1, -1], default=0
    )

    # 特徴量のエンコーディング (全て説明変数 X)
    direction_map = {"up": 1.0, "down": -1.0, "neutral": 0.0}
    full_df["feat_trend_dir"] = full_df["trend_direction"].astype(str).str.lower().map(direction_map).fillna(0.0)
    full_df["feat_trend_strength"] = full_df["trend_strength"].fillna(0.0)
    full_df["feat_regime_trend"] = (full_df["regime_tag"] == "trend").astype(float)
    full_df["feat_fake_breakout"] = full_df["fake_breakout_flag"].astype(float).fillna(0.0)
    full_df["feat_latency_risk"] = full_df["latency_risk_flag"].astype(float).fillna(0.0)
    full_df["feat_adverse_warning"] = full_df["adverse_warning_flag"].astype(float).fillna(0.0)
    full_df["feat_adverse_score"] = full_df["adverse_risk_score"].fillna(0.0)

    # Microstructure
    full_df["feat_spread_bp"] = full_df["spread_bp"].clip(0.1, 50.0).fillna(2.0)
    full_df["feat_imbalance"] = full_df["imbalance"].clip(-1.0, 1.0).fillna(0.0)
    full_df["feat_micro_dev"] = full_df["micro_dev"].fillna(0.0)
    full_df["feat_depth_ratio"] = full_df["depth_ratio"].clip(0.01, 100.0).fillna(1.0)
    full_df["feat_cancel_rate"] = full_df["cancel_rate"].clip(0.0, 1.0).fillna(0.0)
    full_df["feat_refill_rate"] = full_df["refill_rate"].clip(0.0, 1.0).fillna(0.0)
    full_df["feat_taker_aggressiveness"] = full_df["taker_aggressiveness"].clip(0.0, 1.0).fillna(0.0)

    # tip_thin 特徴量 (最良気配の深度)
    full_df["feat_tip_thin_bid"] = (full_df["bid_depth_1"] < 0.05).astype(float)
    full_df["feat_tip_thin_ask"] = (full_df["ask_depth_1"] < 0.05).astype(float)

    # 圧力スコア
    pressure_map = {"buy": 1.0, "sell": -1.0, "none": 0.0}
    p_dir = full_df["pressure_side"].astype(str).str.lower().map(pressure_map).fillna(0.0)
    full_df["feat_pressure"] = p_dir * full_df["pressure_score"].fillna(0.0)

    # Parquet へ保存
    full_df.to_parquet(OUT_PARQUET, index=False)
    print(f"\n[SUCCESS] Dataset successfully saved to: {OUT_PARQUET}")

    # 集計サマリー
    direction_counts = full_df["target_direction_60s"].value_counts().to_dict()
    summary = {
        "dataset_name": "DEV_AGENT_GROUND_TRUTH_DATASET",
        "directive": "CSR-595 / CSR-595b",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S JST", time.localtime()),
        "total_rows": len(full_df),
        "target_distribution_60s": {
            "UP (+1)": int(direction_counts.get(1, 0)),
            "DOWN (-1)": int(direction_counts.get(-1, 0)),
            "NEUTRAL (0)": int(direction_counts.get(0, 0)),
        },
        "target_distribution_pct": {
            "UP_pct": round(float(direction_counts.get(1, 0)) / len(full_df) * 100, 2),
            "DOWN_pct": round(float(direction_counts.get(-1, 0)) / len(full_df) * 100, 2),
            "NEUTRAL_pct": round(float(direction_counts.get(0, 0)) / len(full_df) * 100, 2),
        },
        "feature_columns": [
            "feat_trend_dir", "feat_trend_strength", "feat_regime_trend",
            "feat_fake_breakout", "feat_latency_risk", "feat_adverse_warning", "feat_adverse_score",
            "feat_spread_bp", "feat_imbalance", "feat_micro_dev", "feat_depth_ratio",
            "feat_cancel_rate", "feat_refill_rate", "feat_taker_aggressiveness",
            "feat_tip_thin_bid", "feat_tip_thin_ask", "feat_pressure"
        ],
        "date_range": {
            "min_ts": int(full_df["timestamp"].min()),
            "max_ts": int(full_df["timestamp"].max()),
        }
    }

    with open(OUT_SUMMARY, "w") as f:
        json.dump(summary, f, indent=2)

    print("\nDataset Summary:")
    print(json.dumps(summary, indent=2))
    print("=" * 70)


if __name__ == "__main__":
    main()
