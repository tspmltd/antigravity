#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Predictability Frontier Profiler v2 (市場予測可能性フロンティア計測器)

目的:
  1) 方向は事前予測できるか？ (Directional Accuracy, Rank IC, Half-life by Horizon)
  2) 何BPまでであれば事前予測できるのか？ (MFE Reach Frontier & Net Directional Edge)

集計対象:
  - tf2bp_shadow: observations + outcomes (83,484 records)
  - dev_agent_dataset: 757,217 records
"""
from __future__ import annotations

import glob
import json
import math
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, List

import numpy as np
import pandas as pd
from scipy import stats
from sklearn.metrics import roc_auc_score

AG = Path("/home/azureuser/antigravity")
OUT_DIR = AG / "data" / "mm_research" / "predictability_frontier"
OUT_DIR.mkdir(parents=True, exist_ok=True)
REPORT_PATH = OUT_DIR / "predictability_frontier_report.json"


def load_dataset() -> pd.DataFrame:
    print("Loading tf2bp_shadow data...")
    obs_files = sorted(glob.glob(str(AG / "data/tf2bp_shadow/observations/date=*/observations.jsonl")))
    out_files = sorted(glob.glob(str(AG / "data/tf2bp_shadow/outcomes/date=*/outcomes.jsonl")))

    outcomes_map = {}
    for f in out_files:
        with open(f, "r") as fp:
            for line in fp:
                try:
                    obj = json.loads(line)
                    oid = obj.get("observation_id")
                    if oid:
                        outcomes_map[oid] = obj
                except Exception:
                    continue

    rows = []
    for f in obs_files:
        with open(f, "r") as fp:
            for line in fp:
                try:
                    obs = json.loads(line)
                    oid = obs.get("observation_id")
                    out = outcomes_map.get(oid)
                    if not out:
                        continue
                    
                    mid = float(obs.get("mid", 1.0))
                    r = {
                        "observation_id": oid,
                        "timestamp": obs.get("timestamp"),
                        "spread_bp": float(obs.get("spread", 0.0)) / mid * 1e4 if mid else 0.0,
                        "imbalance": float(obs.get("imbalance", 0.0) or 0.0),
                        "micro_dev_bp": float(obs.get("micro_dev", 0.0) or 0.0) / mid * 1e4 if mid else 0.0,
                        "raw_ask_score": float(obs.get("raw_ask_score", 0.0) or 0.0),
                        "raw_bid_score": float(obs.get("raw_bid_score", 0.0) or 0.0),
                        "p2": float(obs.get("p2", 0.0) or 0.5),
                        "flow_delta60": float(obs.get("flow_delta60", 0.0) or 0.0),
                        "max_favorable_mid_bp": float(out.get("max_favorable_mid_bp", 0.0) or 0.0),
                        "max_adverse_mid_bp": float(out.get("max_adverse_mid_bp", 0.0) or 0.0),
                        "ret_10s_bp": float(out.get("futures", {}).get("h10", {}).get("future_return_bp", 0.0) or 0.0),
                        "ret_20s_bp": float(out.get("futures", {}).get("h20", {}).get("future_return_bp", 0.0) or 0.0),
                        "ret_30s_bp": float(out.get("futures", {}).get("h30", {}).get("future_return_bp", 0.0) or 0.0),
                        "ret_60s_bp": float(out.get("futures", {}).get("h60", {}).get("future_return_bp", 0.0) or 0.0),
                        "ret_120s_bp": float(out.get("futures", {}).get("h120", {}).get("future_return_bp", 0.0) or 0.0),
                        "ret_180s_bp": float(out.get("futures", {}).get("h180", {}).get("future_return_bp", 0.0) or 0.0),
                        "ret_300s_bp": float(out.get("futures", {}).get("h300", {}).get("future_return_bp", 0.0) or 0.0),
                    }
                    rows.append(r)
                except Exception:
                    continue

    df = pd.DataFrame(rows)
    print(f"Loaded {len(df):,} shadow records.")
    return df


def analyze_direction_predictability(df_shadow: pd.DataFrame, parquet_path: Path) -> Dict[str, Any]:
    print("Auditing Direction Predictability across horizons...")
    horizons = ["ret_10s_bp", "ret_20s_bp", "ret_30s_bp", "ret_60s_bp", "ret_120s_bp", "ret_180s_bp", "ret_300s_bp"]
    table = []

    for h in horizons:
        name = h.replace("ret_", "").replace("_bp", "")
        y = df_shadow[h].to_numpy()
        valid = ~np.isnan(y) & (y != 0.0)
        
        row = {"horizon": name}
        for f, label in [("imbalance", "imb"), ("micro_dev_bp", "mdev"), ("flow_delta60", "flow")]:
            x = df_shadow[f].to_numpy()
            sub = valid & ~np.isnan(x) & (x != 0.0)
            xv = x[sub]
            yv = y[sub]
            if len(xv) < 1000:
                continue

            # Rank IC
            ric, pval = stats.spearmanr(xv, yv)
            # Hit rate: sign(x) == sign(y)
            hit = float(np.mean((xv > 0) == (yv > 0)))
            # Top 10% hit rate
            q90 = np.percentile(xv, 90)
            q10 = np.percentile(xv, 10)
            t_hit = float(np.mean(yv[xv >= q90] > 0)) if np.sum(xv >= q90) > 0 else 0.5
            b_hit = float(np.mean(yv[xv <= q10] < 0)) if np.sum(xv <= q10) > 0 else 0.5
            top10_hit = (t_hit + b_hit) / 2.0

            row[f"{label}_rank_ic"] = round(ric, 4)
            row[f"{label}_pval"] = float(f"{pval:.2e}")
            row[f"{label}_all_hit"] = round(hit, 4)
            row[f"{label}_top10_hit"] = round(top10_hit, 4)

        table.append(row)

    # Dev agent parquet IC
    dev_summary = {}
    if parquet_path.exists():
        df_dev = pd.read_parquet(parquet_path)
        for h in ["future_return_30s_bp", "future_return_60s_bp", "future_return_120s_bp"]:
            y = df_dev[h].to_numpy()
            v = ~np.isnan(y)
            for f in ["feat_imbalance", "feat_micro_dev", "feat_depth_ratio", "feat_taker_aggressiveness"]:
                x = df_dev[f].to_numpy()
                sv = v & ~np.isnan(x)
                ric, _ = stats.spearmanr(x[sv], y[sv])
                dev_summary[f"{h}_{f}"] = round(ric, 4)

    return {
        "horizon_table": table,
        "dev_parquet_rank_ic": dev_summary,
    }


def analyze_amplitude_frontier(df_shadow: pd.DataFrame) -> Dict[str, Any]:
    print("Auditing Amplitude Frontier (K = 0.5bp ~ 5.0bp)...")
    k_targets = [0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0, 5.0]

    ask_df = df_shadow.copy()
    score = ask_df["raw_ask_score"].to_numpy()
    mfe = ask_df["max_favorable_mid_bp"].to_numpy()
    mae = ask_df["max_adverse_mid_bp"].to_numpy()
    spread = ask_df["spread_bp"].to_numpy()

    # Filter to non-zero ask score (signals)
    active_mask = (score >= 0.55)
    print(f"Active TF2BP ask signals (score >= 0.55): {np.sum(active_mask):,}")

    frontier_table = []

    for k in k_targets:
        # Metric A: Pure MFE Reach (exact hit2 spec: did MFE reach +K bp?)
        hit_k = (mfe >= k).astype(int)
        
        # Metric B: First-Hit with SL = -2.0bp (CSR-495 / _next2 spec: reached +K before -2.0bp SL)
        hit_k_sl2 = ((mfe >= k) & (mae > -2.0)).astype(int)

        # Base rate among all active signals
        base_reach = float(np.mean(hit_k[active_mask]))
        base_sl2 = float(np.mean(hit_k_sl2[active_mask]))

        # Score bands (Low, Mid, High, Top)
        bands = [(0.55, 0.70), (0.70, 0.85), (0.85, 0.95), (0.95, 1.01)]
        reach_rates = []
        sl2_rates = []

        for lo, hi in bands:
            b_mask = (score >= lo) & (score < hi)
            n_b = np.sum(b_mask)
            if n_b >= 10:
                reach_rates.append(round(float(np.mean(hit_k[b_mask])), 4))
                sl2_rates.append(round(float(np.mean(hit_k_sl2[b_mask])), 4))
            else:
                reach_rates.append(None)
                sl2_rates.append(None)

        # Monotonicity check on MFE Reach
        valid_reach = [r for r in reach_rates if r is not None]
        is_monotone = len(valid_reach) >= 3 and all(x <= y + 0.015 for x, y in zip(valid_reach[:-1], valid_reach[1:]))

        # Discrimination AUC (score vs hit_k)
        auc = 0.5
        try:
            if len(np.unique(hit_k[active_mask])) == 2:
                auc = float(roc_auc_score(hit_k[active_mask], score[active_mask]))
        except Exception:
            pass

        # Top Decile Reach Rate
        top_rate = reach_rates[3] if reach_rates[3] is not None else base_reach
        top_sl2_rate = sl2_rates[3] if sl2_rates[3] is not None else base_sl2

        # Net Edge Calculation for Maker vs Taker:
        # Target +K with SL = -2.0bp
        payoff_bp = (top_sl2_rate * k) + ((1.0 - top_sl2_rate) * -2.0)
        avg_sp = float(np.mean(spread[(score >= 0.95)])) if np.sum(score >= 0.95) > 10 else 1.0
        net_maker_edge = payoff_bp + (avg_sp * 0.4)
        net_taker_edge = payoff_bp - (avg_sp * 0.8)

        # Feasibility verdict
        is_predictable = bool(is_monotone and (auc > 0.52 or (top_rate - base_reach) > 0.02))
        has_positive_edge = bool(net_maker_edge > 0.0)

        frontier_table.append({
            "k_bp": k,
            "samples_active": int(np.sum(active_mask)),
            "base_mfe_reach": round(base_reach, 4),
            "reach_low": reach_rates[0],
            "reach_mid": reach_rates[1],
            "reach_high": reach_rates[2],
            "reach_top": reach_rates[3],
            "reach_monotone": is_monotone,
            "auc": round(auc, 4),
            "sl2_top_rate": round(top_sl2_rate, 4),
            "net_payoff_sl2_bp": round(payoff_bp, 3),
            "avg_spread_bp": round(avg_sp, 2),
            "net_maker_edge_bp": round(net_maker_edge, 3),
            "net_taker_edge_bp": round(net_taker_edge, 3),
            "is_predictable": is_predictable,
            "has_positive_edge": has_positive_edge,
            "status": "SWEET_SPOT" if (is_predictable and has_positive_edge) else ("PREDICTABLE_NO_EDGE" if is_predictable else "RANDOM_WALK")
        })

    return {
        "frontier_table": frontier_table,
    }


def main():
    print("=" * 72)
    print("Predictability Frontier Profiler v2")
    print(f"Timestamp: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 72)

    df_shadow = load_dataset()
    parquet_path = AG / "data" / "mm_research" / "dev_agent" / "dev_agent_dataset.parquet"

    dir_res = analyze_direction_predictability(df_shadow, parquet_path)
    amp_res = analyze_amplitude_frontier(df_shadow)

    report = {
        "directive": "CSR-602 / Predictability Frontier Profiler v2",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S JST"),
        "total_records": len(df_shadow),
        "directional_predictability": dir_res,
        "amplitude_frontier": amp_res,
    }

    with open(REPORT_PATH, "w") as fp:
        json.dump(report, fp, indent=2)

    print(f"\n[OK] Report saved to {REPORT_PATH}")
    print("=" * 72)
    print("AMPLITUDE FRONTIER TABLE (MFE Reach & Net Edge vs Target K bp):")
    print(f"{'K (bp)':<6} | {'BaseReach':<10} | {'Low':<6} | {'Mid':<6} | {'High':<6} | {'Top':<6} | {'Monotone':<8} | {'SL2 Top%':<9} | {'Net Maker EV':<12} | {'Status'}")
    print("-" * 105)
    for r in amp_res["frontier_table"]:
        low_s = f"{r['reach_low']*100:.1f}%" if r['reach_low'] is not None else "N/A"
        mid_s = f"{r['reach_mid']*100:.1f}%" if r['reach_mid'] is not None else "N/A"
        high_s = f"{r['reach_high']*100:.1f}%" if r['reach_high'] is not None else "N/A"
        top_s = f"{r['reach_top']*100:.1f}%" if r['reach_top'] is not None else "N/A"
        sl2_s = f"{r['sl2_top_rate']*100:.1f}%" if r['sl2_top_rate'] is not None else "N/A"
        print(f"{r['k_bp']:<6.2f} | {r['base_mfe_reach']*100:<9.1f}% | {low_s:<6} | {mid_s:<6} | {high_s:<6} | {top_s:<6} | {str(r['reach_monotone']):<8} | {sl2_s:<9} | {r['net_maker_edge_bp']:<+11.2f}bp | {r['status']}")
    print("=" * 72)


if __name__ == "__main__":
    main()
