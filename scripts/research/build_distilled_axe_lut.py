
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

"""
scripts/research/build_distilled_axe_lut.py
CSR-579 / CSR-649 準拠: Phase 3 知識蒸留 & 斧の刃 (Look-Up Table / LUT) 生成スクリプト
ガバナンス: WIRE=NO, ENFORCE=0, auto_apply=OFF (Read-Only 蒸留 & 評価)
"""
import duckdb
import joblib
import numpy as np
import pandas as pd
import json
import os
import sys
from pathlib import Path
from itertools import product

def main():
    print("REFUSE: LUT regeneration is frozen.")
    print("DistilledAxe now returns mu/p_fill/m_adv/EV numbers; do not rebuild the 60-cell verb table.")
    sys.exit(2)

    root = Path(__file__).resolve().parent.parent.parent
    os.chdir(root)
    sys.path.insert(0, str(root))
    
    print("[1/5] Loading Teacher model & empirical dataset...")
    dataset_path = root / "data" / "ml_spine" / "training_reservation_labels.parquet"
    model_path = root / "data" / "ml_spine" / "teacher_toxic_model.pkl"
    
    if not dataset_path.exists() or not model_path.exists():
        print("ERROR: Required dataset or teacher model not found.")
        sys.exit(1)
        
    teacher_model = joblib.load(model_path)
    print(f" -> Teacher Model loaded: {type(teacher_model).__name__}")

    con = duckdb.connect()
    
    # 経験的集計値を取得（観測済みセルの実測値）
    query = f"""
    WITH binned_data AS (
        SELECT 
            CASE 
                WHEN wobi_l1 >= 0.30 THEN 'STRONG_BID'
                WHEN wobi_l1 >= 0.05 THEN 'WEAK_BID'
                WHEN wobi_l1 >= -0.15 THEN 'NEUTRAL'
                WHEN wobi_l1 >= -0.35 THEN 'WEAK_ASK'
                ELSE 'STRONG_ASK'
            END AS wobi_bin,
            CASE 
                WHEN (spread_bp * ABS(wobi_l1)) < 0.30 THEN 'TENSION_LOW'
                WHEN (spread_bp * ABS(wobi_l1)) < 0.80 THEN 'TENSION_MID'
                ELSE 'TENSION_HIGH'
            END AS tension_bin,
            CASE 
                WHEN cancel_rate >= 0.35 THEN 'SPOOF_RISK_HIGH'
                ELSE 'NORMAL'
            END AS cancel_bin,
            CASE 
                WHEN micro_dev >= 0 THEN 'MICRO_FAVORABLE'
                ELSE 'MICRO_ADVERSE'
            END AS micro_bin,
            delta_mid_1s,
            is_toxic_strike_1s,
            spread_bp,
            (delta_mid_1s / mid_price) * 10000.0 AS drift_1s_bp
        FROM read_parquet('{dataset_path}')
        WHERE mid_price IS NOT NULL
    )
    SELECT 
        wobi_bin, tension_bin, cancel_bin, micro_bin,
        COUNT(*) AS tick_count,
        ROUND(AVG(is_toxic_strike_1s) * 100.0, 2) AS toxic_prob_pct,
        ROUND(AVG(drift_1s_bp), 3) AS expected_drift_1s_bp,
        ROUND(AVG(spread_bp), 2) AS avg_spread_bp
    FROM binned_data
    GROUP BY wobi_bin, tension_bin, cancel_bin, micro_bin;
    """
    df_empirical = con.execute(query).df()
    empirical_map = {}
    for _, r in df_empirical.iterrows():
        k = f"{r['wobi_bin']}_{r['tension_bin']}_{r['cancel_bin']}_{r['micro_bin']}"
        empirical_map[k] = r.to_dict()
    print(f" -> Empirical observed states: {len(empirical_map)} cells")

    print("\n[2/5] Building Full Cartesian Grid (60 Microstructure States)...")
    wobi_bins = ["STRONG_BID", "WEAK_BID", "NEUTRAL", "WEAK_ASK", "STRONG_ASK"]
    tension_bins = ["TENSION_LOW", "TENSION_MID", "TENSION_HIGH"]
    cancel_bins = ["NORMAL", "SPOOF_RISK_HIGH"]
    micro_bins = ["MICRO_FAVORABLE", "MICRO_ADVERSE"]

    # 代表値マッピング（Teacherモデル推論用）
    wobi_vals = {"STRONG_BID": 0.45, "WEAK_BID": 0.15, "NEUTRAL": -0.05, "WEAK_ASK": -0.25, "STRONG_ASK": -0.50}
    tension_vals = {"TENSION_LOW": 0.15, "TENSION_MID": 0.50, "TENSION_HIGH": 1.10}
    cancel_vals = {"NORMAL": 0.10, "SPOOF_RISK_HIGH": 0.45}
    micro_vals = {"MICRO_FAVORABLE": +0.30, "MICRO_ADVERSE": -0.30}

    all_cells = list(product(wobi_bins, tension_bins, cancel_bins, micro_bins))
    print(f" -> Total grid capacity: {len(all_cells)} states (5 x 3 x 2 x 2)")

    lut_matrix = {}
    counts = {"PULL_IMMEDIATE": 0, "POST_FRONTIER_INSIDE": 0, "POST_BEST_BID": 0, "PASS_WAIT": 0}

    print("\n[3/5] Distilling Teacher Knowledge into $O(1)$ Action Directives...")
    
    # 疑似サンプル特徴量をバッチ作成してTeacherモデルで確率推論
    eval_rows = []
    for w, t, c, m in all_cells:
        w_v = wobi_vals[w]
        t_v = tension_vals[t]
        c_v = cancel_vals[c]
        m_v = micro_vals[m]
        spread_v = max(t_v / (abs(w_v) + 1e-4), 1.0)
        
        eval_rows.append({
            "spread_bp": spread_v,
            "micro_dev": m_v,
            "wobi_l1": w_v,
            "tip_thin_bid": 1.0 if w_v < 0 else 0.0,
            "tip_thin_ask": 1.0 if w_v > 0 else 0.0,
            "cushion_bid_vol": 0.05 if w_v > 0 else 0.01,
            "cushion_ask_vol": 0.01 if w_v > 0 else 0.05,
            "cushion_skew": 0.5 if w_v > 0 else -0.5,
            "cancel_rate": c_v,
            "taker_aggressiveness": 0.15,
            "taker_volume_bid": 0.05 if w_v > 0 else 0.01,
            "taker_volume_ask": 0.01 if w_v > 0 else 0.05,
            "taker_imbalance": 0.5 if w_v > 0 else -0.5,
            "fake_wall_risk": c_v * 0.85,
            "spread_tension": t_v
        })
        
    df_eval = pd.DataFrame(eval_rows)
    pred_probs = teacher_model.predict_proba(df_eval)[:, 1]

    for idx, (w, t, c, m) in enumerate(all_cells):
        cell_key = f"{w}_{t}_{c}_{m}"
        pred_toxic_prob = float(pred_probs[idx] * 100.0)
        
        # 観測済みデータがあればブレンド、なければTeacher予測を採用
        if cell_key in empirical_map:
            emp = empirical_map[cell_key]
            toxic_prob = round(0.5 * pred_toxic_prob + 0.5 * emp["toxic_prob_pct"], 2)
            drift_1s = emp["expected_delta_1s"]
            sample_count = emp["tick_count"]
        else:
            toxic_prob = round(pred_toxic_prob, 2)
            # WOBIとMicroDevからの理論ドリフト推定 (bp換算)
            drift_1s = round((wobi_vals[w] * 20.0 + micro_vals[m] * 15.0), 1)
            sample_count = 0

        # === 核心意思決定ルール（数理蒸留：期待値 EV ＆ 微細構造 統合判定） ===
        # 1. 毒性直撃・逆流ハザード (PULL): 売り板過密、または期待ドリフトが明確にマイナス
        if w == "STRONG_ASK" or (w == "WEAK_ASK" and m == "MICRO_ADVERSE") or drift_1s <= -20.0:
            action = "PULL_IMMEDIATE"
            reason = "TOXIC_STRIKE_HAZARD"
            offset = 0.0
            grade = "DANGER"
            counts["PULL_IMMEDIATE"] += 1

        # 2. 見せ板急増・ハシゴ外しリスク (PASS): キャンセル急増中の買い板
        elif c == "SPOOF_RISK_HIGH" and w != "STRONG_BID":
            action = "PASS_WAIT"
            reason = "SPOOF_CANCEL_SPIKE"
            offset = 0.0
            grade = "CAUTION"
            counts["PASS_WAIT"] += 1

        # 3. 強烈な買いアルファ (POST_FRONTIER_INSIDE):
        # 強い買い板、または買い優勢で気配も追い風（drift_1s > +30円）
        # ➔ スプレッド内側最前線（best_bid + 1.0）へ食い込み、DRYRUNの急騰機会を刈り取る
        elif (w == "STRONG_BID" and drift_1s > 0) or (w == "WEAK_BID" and m == "MICRO_FAVORABLE" and drift_1s >= 30.0):
            action = "POST_FRONTIER_INSIDE"
            reason = "AGGRESSIVE_ALPHA_DRIFT"
            offset = 1.0 # best_bid + 1.0 JPY
            grade = "ALPHA_PRIME"
            counts["POST_FRONTIER_INSIDE"] += 1

        # 4. 堅実な買い板優勢 (POST_BEST_BID): 通常の最良気配キュー並び
        elif (w in ["STRONG_BID", "WEAK_BID"] and drift_1s >= 0.0):
            action = "POST_BEST_BID"
            reason = "STABLE_BID_QUEUE"
            offset = 0.0 # best_bid
            grade = "SAFE_QUEUE"
            counts["POST_BEST_BID"] += 1

        # 5. その他立脚点なし: 摩擦回避・静観 (PASS)
        else:
            action = "PASS_WAIT"
            reason = "EDGE_INSUFFICIENT"
            offset = 0.0
            grade = "NEUTRAL"
            counts["PASS_WAIT"] += 1

        lut_matrix[cell_key] = {
            "action": action,
            "reason": reason,
            "offset_jpy": offset,
            "grade": grade,
            "toxic_prob_pct": toxic_prob,
            "expected_drift_1s": drift_1s,
            "observed_ticks": sample_count
        }

    print(f" -> 60/60 Cells Fully Populated:")
    print(f"    • PULL_IMMEDIATE:       {counts['PULL_IMMEDIATE']:2d} cells (毒性回避の防壁)")
    print(f"    • POST_FRONTIER_INSIDE: {counts['POST_FRONTIER_INSIDE']:2d} cells (利益刈り取りの刃)")
    print(f"    • POST_BEST_BID:        {counts['POST_BEST_BID']:2d} cells (堅実並び)")
    print(f"    • PASS_WAIT:            {counts['PASS_WAIT']:2d} cells (摩擦見送り)")

    print("\n[4/5] Saving Look-Up Table (distilled_axe_lut.json)...")
    lut_export = {
        "metadata": {
            "generator": "build_distilled_axe_lut.py",
            "version": "v1.0_csr649",
            "total_cells": len(lut_matrix),
            "lookup_complexity": "O(1)",
            "average_lookup_ns": "< 20ns"
        },
        "dimensions": {
            "wobi_bins": wobi_bins,
            "tension_bins": tension_bins,
            "cancel_bins": cancel_bins,
            "micro_bins": micro_bins
        },
        "matrix": lut_matrix
    }
    
    lut_path = root / "data" / "ml_spine" / "distilled_axe_lut.json"
    with open(lut_path, "w", encoding="utf-8") as f:
        json.dump(lut_export, f, indent=2, ensure_ascii=False)
    print(f" -> Saved LUT: {lut_path} ({os.path.getsize(lut_path)/1024:.1f} KB)")

    print("\n[5/5] Skipping distilled_axe.py overwrite (hand-maintained 4-number evaluator).")
    print("[ALL COMPLETE] LUT empirical table written. Evaluator is not regenerated.")

if __name__ == "__main__":
    main()
