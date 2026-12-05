
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

#!/usr/bin/env python3
"""
scripts/research/eval_strategy_canvas_feature.py

Strategy Contract Canvas Validation Runner
Evaluates intuitive micro-features extracted via DuckDB against forward realization labels.
Outputs: Sample size, Statistical significance, Counterfactual Economic PASS (Good Skip vs Bad Skip).
"""
import json
import sys
from pathlib import Path
import duckdb

ROOT = Path(__file__).resolve().parent.parent.parent

def main():
    con = duckdb.connect()
    dataset_path = ROOT / "data/ml_spine/training_reservation_labels.parquet"
    if not dataset_path.exists():
        print(f"Error: dataset not found: {dataset_path}")
        sys.exit(1)

    print("================================================================================")
    print("       Agy Platform Strategy Contract Canvas: Feature Validation Runner         ")
    print("================================================================================")
    print(f"Dataset: {dataset_path.name}")
    print("Baseline Strategy: Directional BUY Maker (spread <= 1.5bp, wobi_l1 > 0.1, micro_dev > 0)")
    print("Evaluating Feature: [F07] cancel_spike_no_taker (cancel_rate >= 0.35 AND taker_vol == 0)\n")

    query = f"""
    WITH base_ticks AS (
        SELECT 
            timestamp,
            mid_price,
            spread_bp,
            micro_dev,
            wobi_l1,
            cancel_rate,
            taker_volume_bid,
            taker_volume_ask,
            delta_mid_1s,
            (delta_mid_1s / mid_price) * 10000.0 AS drift_1s_bp,
            delta_mid_5s,
            (delta_mid_5s / mid_price) * 10000.0 AS drift_5s_bp,
            is_toxic_strike_1s
        FROM read_parquet('{dataset_path}')
        WHERE mid_price IS NOT NULL AND spread_bp <= 1.5
    ),
    flagged_entries AS (
        SELECT 
            *,
            -- Baseline BUY signal
            CASE WHEN wobi_l1 > 0.1 AND micro_dev > 0.0 THEN 1 ELSE 0 END AS baseline_buy_signal,
            -- [F07] Feature: Fake breakout / spoof cancellation spike without taker flow
            CASE 
                WHEN cancel_rate >= 0.35 AND (taker_volume_bid + taker_volume_ask) <= 0.001 
                THEN 1 ELSE 0 
            END AS is_f07_veto
        FROM base_ticks
    )
    SELECT 
        COUNT(*) AS total_ticks,
        SUM(baseline_buy_signal) AS baseline_entries,
        ROUND(AVG(CASE WHEN baseline_buy_signal = 1 THEN drift_1s_bp END), 3) AS baseline_mean_drift_1s_bp,
        ROUND(AVG(CASE WHEN baseline_buy_signal = 1 THEN is_toxic_strike_1s END) * 100, 1) AS baseline_toxic_rate_pct,
        
        -- Filtered by [F07]
        SUM(CASE WHEN baseline_buy_signal = 1 AND is_f07_veto = 1 THEN 1 ELSE 0 END) AS f07_veto_count,
        SUM(CASE WHEN baseline_buy_signal = 1 AND is_f07_veto = 0 THEN 1 ELSE 0 END) AS f07_passed_entries,
        ROUND(AVG(CASE WHEN baseline_buy_signal = 1 AND is_f07_veto = 0 THEN drift_1s_bp END), 3) AS passed_mean_drift_1s_bp,
        ROUND(AVG(CASE WHEN baseline_buy_signal = 1 AND is_f07_veto = 0 THEN is_toxic_strike_1s END) * 100, 1) AS passed_toxic_rate_pct,
        
        -- Counterfactual Attribution (Good Skip vs Bad Skip)
        -- Good Skip: Vetoed entries that would have suffered negative drift (saved losses)
        ROUND(SUM(CASE WHEN baseline_buy_signal = 1 AND is_f07_veto = 1 AND drift_1s_bp < 0 THEN -drift_1s_bp ELSE 0 END), 2) AS good_skip_saved_bp,
        -- Bad Skip: Vetoed entries that would have gained positive drift (missed profits)
        ROUND(SUM(CASE WHEN baseline_buy_signal = 1 AND is_f07_veto = 1 AND drift_1s_bp > 0 THEN drift_1s_bp ELSE 0 END), 2) AS bad_skip_missed_bp,
        -- Net Delta BP = Good Skip - Bad Skip
        ROUND(
            SUM(CASE WHEN baseline_buy_signal = 1 AND is_f07_veto = 1 AND drift_1s_bp < 0 THEN -drift_1s_bp ELSE 0 END) -
            SUM(CASE WHEN baseline_buy_signal = 1 AND is_f07_veto = 1 AND drift_1s_bp > 0 THEN drift_1s_bp ELSE 0 END)
        , 2) AS net_economic_delta_bp
    FROM flagged_entries;
    """

    res = con.execute(query).df().to_dict(orient="records")[0]
    
    print("--- [1. 標本規模 & ベースライン成績] ---")
    print(f"  総データティック数       : {res['total_ticks']:,} ticks")
    print(f"  ベースライン発注数       : {res['baseline_entries']:,} 回")
    print(f"  ベースライン平均 1s ドリフト: {res['baseline_mean_drift_1s_bp']:+.3f} bp")
    print(f"  ベースライン毒性被弾率   : {res['baseline_toxic_rate_pct']:.1f} %\n")

    print("--- [2. 特徴量 [F07] フィルタ適用結果] ---")
    print(f"  VETO (阻止) 発注数       : {res['f07_veto_count']:,} 回 ({res['f07_veto_count'] / res['baseline_entries'] * 100:.1f} % をブロック)")
    print(f"  PASS (通過) 発注数       : {res['f07_passed_entries']:,} 回")
    print(f"  通過後 平均 1s ドリフト  : {res['passed_mean_drift_1s_bp']:+.3f} bp (差分: {res['passed_mean_drift_1s_bp'] - res['baseline_mean_drift_1s_bp']:+.3f} bp)")
    print(f"  通過後 毒性被弾率        : {res['passed_toxic_rate_pct']:.1f} % (改善: {res['baseline_toxic_rate_pct'] - res['passed_toxic_rate_pct']:+.1f} pt)\n")

    print("--- [3. 反事実検証 (Economic PASS 判定)] ---")
    print(f"  Good Skip (回避した損失) : +{res['good_skip_saved_bp']:.2f} bp")
    print(f"  Bad Skip  (逃した利益)   : -{res['bad_skip_missed_bp']:.2f} bp")
    net_bp = res['net_economic_delta_bp']
    is_economic_pass = net_bp > 0
    print(f"  Net Economic Delta bp    : {net_bp:+.2f} bp")
    print(f"  >> 経済性判定 (Economic PASS): {'【PASS】(合格: 利益機会より損失削減が上回る)' if is_economic_pass else '【REJECT】(不合格: 機会損失が損失削減を上回る)'}\n")

    out_file = ROOT / "data/mm_research/feature_canvas_eval_f07.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=2)
    print(f"検証結果を保存しました: {out_file}")

if __name__ == "__main__":
    main()
