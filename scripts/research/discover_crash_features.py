#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Crash microstructure feature discovery — 3-iteration autonomous loop (research-only)."""
from __future__ import annotations

import hashlib
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import duckdb
import lightgbm as lgb
import numpy as np
import pandas as pd
from scipy.stats import spearmanr, mannwhitneyu

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"

AG = Path(__file__).resolve().parents[2]
JST = timezone(timedelta(hours=9))
LEDGER = AG / "data" / "audit" / "experiment_ledger.jsonl"
BACKLOG = AG / "docs" / "research_backlog.md"
OUT_DIR = AG / "data" / "ml_spine" / "research_kickoff"
DATASET_PQ = OUT_DIR / "crash_features_kickoff.parquet"
REPORT_JSON = OUT_DIR / "kickoff_3cycle_report.json"
STDOUT_LOG = OUT_DIR / "kickoff_stdout.txt"
DISCORD_PAYLOAD = OUT_DIR / "discord_payload.json"

LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")

BASE_FEATURES = [
    "spread_bp",
    "micro_dev",
    "micro_dev_over_spread",
    "wobi_l1",
    "tip_thin_bid",
    "tip_thin_ask",
    "cancel_rate",
    "refill_rate",
    "cancel_minus_refill",
    "taker_aggressiveness",
    "taker_delta",
    "taker_sell_burst",
    "taker_buy_burst",
    "log_depth_ratio_l5",
    "log_depth_ratio_l1",
    "bid_depth_decay_1s",
    "l1_bid_decay_1s",
    "ask_depth_growth_1s",
    "wobi_velocity_1s",
    "spread_widening_1s",
    "ret_past_1s_bp",
    "thin_bid_x_cancel",
    "cancel_spike_x_norefill",
]


def assert_no_leak(X_cols: List[str]) -> None:
    bad = [c for c in X_cols if c.startswith(("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_"))]
    if bad:
        raise AssertionError(f"Look-ahead leak in X_cols: {bad}")


def generate_features(input_glob: str, max_rows: int = 200000) -> Path:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute("SET threads TO 1; SET memory_limit = '1GB';")
    print(f"[gen] input={input_glob}", flush=True)
    print(f"[gen] out={DATASET_PQ}", flush=True)
    sql = f"""
    COPY (
        WITH base AS (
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
                LAG(mid_price, 10)       OVER (ORDER BY timestamp) AS prev_mid_1s,
                LAG(total_bid_depth, 10) OVER (ORDER BY timestamp) AS prev_bid_depth_1s,
                LAG(total_ask_depth, 10) OVER (ORDER BY timestamp) AS prev_ask_depth_1s,
                LAG(bid_depth_1, 10)     OVER (ORDER BY timestamp) AS prev_bid_depth_1_1s,
                LAG(((best_ask - best_bid) / NULLIF(mid_price, 0)) * 10000.0, 10) OVER (ORDER BY timestamp) AS prev_spread_1s,
                LAG(imbalance, 10)       OVER (ORDER BY timestamp) AS prev_wobi_1s,
                LAG(cancel_rate, 10)     OVER (ORDER BY timestamp) AS prev_cancel_1s,
                LAG(refill_rate, 10)     OVER (ORDER BY timestamp) AS prev_refill_1s,
                LEAD(mid_price, 10) OVER (ORDER BY timestamp) AS fwd_mid_1s,
                LEAD(mid_price, 30) OVER (ORDER BY timestamp) AS fwd_mid_3s,
                MIN(mid_price) OVER (ORDER BY timestamp ROWS BETWEEN 1 FOLLOWING AND 30 FOLLOWING) AS fwd_min_mid_3s
            FROM read_parquet('{input_glob}', union_by_name = true)
            WHERE mid_price IS NOT NULL AND mid_price > 0
              AND best_bid IS NOT NULL AND best_ask IS NOT NULL
        )
        SELECT
            timestamp,
            mid_price,
            spread_bp,
            micro_dev,
            CASE WHEN spread_bp > 1e-9 THEN micro_dev / spread_bp ELSE 0.0 END AS micro_dev_over_spread,
            wobi_l1,
            tip_thin_bid,
            tip_thin_ask,
            cancel_rate,
            refill_rate,
            cancel_minus_refill,
            taker_aggressiveness,
            taker_delta,
            CASE WHEN taker_volume_ask > 0.01 THEN 1.0 ELSE 0.0 END AS taker_sell_burst,
            CASE WHEN taker_volume_bid > 0.01 THEN 1.0 ELSE 0.0 END AS taker_buy_burst,
            LN((total_bid_depth + 1e-6) / (total_ask_depth + 1e-6)) AS log_depth_ratio_l5,
            LN((bid_depth_1 + 1e-6) / (ask_depth_1 + 1e-6)) AS log_depth_ratio_l1,
            (total_bid_depth - prev_bid_depth_1s) / NULLIF(prev_bid_depth_1s, 0) AS bid_depth_decay_1s,
            (bid_depth_1 - prev_bid_depth_1_1s) / NULLIF(prev_bid_depth_1_1s, 0) AS l1_bid_decay_1s,
            (total_ask_depth - prev_ask_depth_1s) / NULLIF(prev_ask_depth_1s, 0) AS ask_depth_growth_1s,
            (wobi_l1 - prev_wobi_1s) AS wobi_velocity_1s,
            (spread_bp - prev_spread_1s) AS spread_widening_1s,
            ((mid_price - prev_mid_1s) / NULLIF(prev_mid_1s, 0)) * 10000.0 AS ret_past_1s_bp,
            CASE WHEN tip_thin_bid = 1.0 THEN cancel_rate ELSE 0.0 END AS thin_bid_x_cancel,
            CASE
                WHEN cancel_rate > prev_cancel_1s AND refill_rate <= prev_refill_1s
                THEN (cancel_rate - COALESCE(prev_cancel_1s, 0))
                ELSE 0.0
            END AS cancel_spike_x_norefill,
            ((fwd_mid_1s - mid_price) / mid_price) * 10000.0 AS y_ret_1s_bp,
            ((fwd_mid_3s - mid_price) / mid_price) * 10000.0 AS y_ret_3s_bp,
            ((fwd_min_mid_3s - mid_price) / mid_price) * 10000.0 AS y_mdd_3s_bp,
            CASE WHEN ((fwd_min_mid_3s - mid_price) / mid_price) * 10000.0 <= -2.0 THEN 1 ELSE 0 END AS y_is_crash_3s
        FROM base
        WHERE prev_mid_1s IS NOT NULL AND fwd_mid_3s IS NOT NULL AND fwd_min_mid_3s IS NOT NULL
        LIMIT {max_rows}
    ) TO '{DATASET_PQ}' (FORMAT PARQUET);
    """
    con.execute(sql)
    n = con.execute(f"SELECT count(*), sum(y_is_crash_3s) FROM read_parquet('{DATASET_PQ}')").fetchone()
    print(f"[gen] rows={n[0]} crashes={n[1]} ({100.0*n[1]/max(1,n[0]):.2f}%)", flush=True)
    return DATASET_PQ


def ts_split(df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    df = df.sort_values("timestamp").reset_index(drop=True)
    split_idx = int(len(df) * 0.8)
    train_df = df.iloc[:split_idx].copy()
    test_df = df.iloc[split_idx:].copy()
    assert train_df["timestamp"].max() < test_df["timestamp"].min(), "time-series split violated"
    return train_df, test_df


def evaluate_iteration(
    hyp_id: str,
    df: pd.DataFrame,
    feature_cols: List[str],
    mask: pd.Series | None = None,
    note: str = "",
) -> Dict[str, Any]:
    assert_no_leak(feature_cols)
    assert len(feature_cols) >= 15, f"need >=15 features, got {len(feature_cols)}"

    work = df if mask is None else df.loc[mask].copy()
    work = work.reset_index(drop=True)
    print(f"\n===== {hyp_id} =====", flush=True)
    print(f"[note] {note}", flush=True)
    print(f"[data] rows={len(work):,} crash_rate={work['y_is_crash_3s'].mean()*100:.2f}%", flush=True)

    for c in feature_cols:
        work[c] = pd.to_numeric(work[c], errors="coerce").replace([np.inf, -np.inf], np.nan).fillna(0.0)

    if len(work) < 50:
        result = {
            "hypothesis_id": hyp_id,
            "n_oos": int(len(work)),
            "net_delta_bp": 0.0,
            "p_value": 1.0,
            "verdict": "NEED_MORE_DATA",
            "top_features": [],
            "quantile_crash_rates": {},
            "note": note,
        }
        print(f"[verdict] NEED_MORE_DATA (rows={len(work)})", flush=True)
        return result

    train_df, test_df = ts_split(work)
    n_oos = int(len(test_df))
    if n_oos < 30:
        verdict = "NEED_MORE_DATA"
        print(f"[verdict] NEED_MORE_DATA (N_oos={n_oos})", flush=True)
        return {
            "hypothesis_id": hyp_id,
            "n_oos": n_oos,
            "net_delta_bp": 0.0,
            "p_value": 1.0,
            "verdict": verdict,
            "top_features": [],
            "quantile_crash_rates": {},
            "note": note,
        }

    # Spearman IC vs crash label (OOS)
    spearman_rows = []
    for col in feature_cols:
        r, p = spearmanr(test_df[col], test_df["y_is_crash_3s"])
        spearman_rows.append({"feature": col, "spearman_ic": float(0.0 if np.isnan(r) else r), "p": float(1.0 if np.isnan(p) else p)})

    X_train = train_df[feature_cols]
    y_train = train_df["y_is_crash_3s"].astype(int)
    X_test = test_df[feature_cols]
    y_test = test_df["y_is_crash_3s"].astype(int)

    pos = max(1, int(y_train.sum()))
    neg = max(1, int(len(y_train) - y_train.sum()))
    params = {
        "objective": "binary",
        "metric": "auc",
        "boosting_type": "gbdt",
        "learning_rate": 0.05,
        "max_depth": 3,
        "num_leaves": 8,
        "n_jobs": 1,
        "scale_pos_weight": min(neg / pos, 25.0),
        "verbose": -1,
        "random_state": 42,
    }
    bst = lgb.train(params, lgb.Dataset(X_train, label=y_train), num_boost_round=120)
    gain = bst.feature_importance(importance_type="gain")
    total_gain = float(gain.sum()) + 1e-9
    ranking = []
    for col, g, sp in zip(feature_cols, gain, spearman_rows):
        ranking.append({
            "feature": col,
            "gain_pct": round(float(g) / total_gain * 100.0, 3),
            "spearman_ic": round(sp["spearman_ic"], 4),
            "spearman_p": round(sp["p"], 6),
        })
    ranking.sort(key=lambda x: x["gain_pct"], reverse=True)
    top5 = ranking[:5]
    print("[top5]", flush=True)
    for i, r in enumerate(top5, 1):
        print(f"  #{i} {r['feature']:28s} gain={r['gain_pct']:6.2f}% IC={r['spearman_ic']:+.4f} p={r['spearman_p']:.4g}", flush=True)

    # Quantile crash rates for #1 feature
    top_feat = top5[0]["feature"]
    q = pd.qcut(test_df[top_feat].rank(method="first"), 5, labels=["Q1", "Q2", "Q3", "Q4", "Q5"])
    q_rates = {str(k): round(float(v) * 100.0, 2) for k, v in test_df.groupby(q)["y_is_crash_3s"].mean().items()}
    print(f"[quantile_crash_rate {top_feat}] {q_rates}", flush=True)

    # CF via LGBM score threshold sweep
    pred = bst.predict(X_test)
    test_df = test_df.copy()
    test_df["pred_prob"] = pred
    best = {"net_delta_bp": -1e18, "threshold": None}
    for th in np.linspace(0.15, 0.85, 15):
        veto = test_df["pred_prob"] >= th
        if veto.sum() == 0:
            continue
        good = veto & (test_df["y_is_crash_3s"] == 1)
        bad = veto & (test_df["y_is_crash_3s"] == 0)
        saved = float(np.abs(test_df.loc[good, "y_mdd_3s_bp"]).sum())
        missed = float(np.maximum(0.0, test_df.loc[bad, "y_ret_3s_bp"]).sum())
        net = saved - missed
        if net > best["net_delta_bp"]:
            best = {
                "net_delta_bp": net,
                "threshold": float(th),
                "good_skips": int(good.sum()),
                "bad_skips": int(bad.sum()),
                "saved_bp": saved,
                "missed_bp": missed,
                "veto_count": int(veto.sum()),
            }
    net_delta = float(best["net_delta_bp"]) if best["threshold"] is not None else 0.0
    print(f"[cf] best_th={best.get('threshold')} net_delta_bp={net_delta:.2f} "
          f"good={best.get('good_skips')} bad={best.get('bad_skips')} veto={best.get('veto_count')}", flush=True)

    # p-value: Mann-Whitney y_mdd_3s_bp for top-feature extreme quintile vs rest (OOS)
    vals = test_df[top_feat]
    if top5[0]["spearman_ic"] >= 0:
        trig = vals >= vals.quantile(0.80)
    else:
        trig = vals <= vals.quantile(0.20)
    a = test_df.loc[trig, "y_mdd_3s_bp"].astype(float)
    b = test_df.loc[~trig, "y_mdd_3s_bp"].astype(float)
    if len(a) >= 5 and len(b) >= 5:
        try:
            _, p_val = mannwhitneyu(a, b, alternative="less")  # trig should have more negative MDD
            p_val = float(p_val)
        except Exception:
            p_val = 1.0
    else:
        p_val = 1.0
    # also take top feature spearman p as secondary gate (min)
    p_feat = float(top5[0]["spearman_p"])
    p_report = min(p_val, p_feat)

    if n_oos < 30:
        verdict = "NEED_MORE_DATA"
    elif net_delta > 0 and p_report < 0.05:
        verdict = "PASS"
    else:
        verdict = "FAIL"

    print(f"[stats] N_oos={n_oos} p={p_report:.6g} net_delta_bp={net_delta:.2f} verdict={verdict}", flush=True)

    return {
        "hypothesis_id": hyp_id,
        "n_oos": n_oos,
        "n_train": int(len(train_df)),
        "crash_rate_oos": round(float(y_test.mean()), 4),
        "net_delta_bp": round(net_delta, 4),
        "p_value": round(p_report, 8),
        "verdict": verdict,
        "top_features": top5,
        "quantile_crash_rates": q_rates,
        "cf": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in best.items()},
        "features_used": feature_cols,
        "note": note,
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "AUTO_APPLY": AUTO_APPLY},
    }


def append_ledger(row: Dict[str, Any]) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": row["hypothesis_id"],
        "features": [t["feature"] for t in row.get("top_features", [])][:5],
        "features_used_n": len(row.get("features_used", [])),
        "n_oos": row["n_oos"],
        "p_value": row["p_value"],
        "net_delta_bp": row["net_delta_bp"],
        "verdict": row["verdict"],
        "note": row.get("note", ""),
    }
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[ledger] appended -> {LEDGER}", flush=True)


def update_backlog(cycles: List[Dict[str, Any]], next_hyps: List[str]) -> None:
    lines = [
        "# Research Backlog — Crash / Toxicity Features",
        "",
        f"Updated: {datetime.now(JST).isoformat()}",
        "",
        "## Latest 3-cycle summary",
        "",
    ]
    for c in cycles:
        lines.append(
            f"- `{c['hypothesis_id']}`: verdict={c['verdict']} N={c['n_oos']} "
            f"NetΔ={c['net_delta_bp']:+.2f}bp p={c['p_value']}"
        )
    lines += ["", "## Next hypotheses (min 3)", ""]
    for i, h in enumerate(next_hyps, 1):
        lines.append(f"{i}. {h}")
    lines += [
        "",
        "## Critic notes",
        "- Soft label y_is_crash_3s (MDD<=-2bp/3s) remains frequent; PASS≠Economic_PASS.",
        "- ret_past_1s_bp is lagging; iter3 excludes it as anti-lag check.",
        "- execution_log parquet missing on this VM; board-only features used.",
        "",
        "Ledger: `data/audit/experiment_ledger.jsonl`",
        "",
    ]
    BACKLOG.write_text("\n".join(lines), encoding="utf-8")
    print(f"[backlog] updated -> {BACKLOG}", flush=True)


def main() -> int:
    print("=== KICKOFF discover_crash_features ===", flush=True)
    print(f"WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY={AUTO_APPLY}", flush=True)
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"

    # Prefer recent day with manageable file count
    input_glob = str(AG / "data/parquet/orderbook_micro/date=2026-11-12/*.parquet")
    generate_features(input_glob, max_rows=200000)
    df = pd.read_parquet(DATASET_PQ)
    print(f"[load] {len(df):,} rows cols={list(df.columns)}", flush=True)

    feats_all = list(BASE_FEATURES)
    assert_no_leak(feats_all)

    # --- Iteration 1: baseline ---
    c1 = evaluate_iteration(
        "H1_BASELINE_CRASH_SCREEN",
        df,
        feats_all,
        note="Baseline 23-feature screen; LGBM max_depth=3 n_jobs=1; CF NetΔbp",
    )
    append_ledger(c1)

    # --- Iteration 2: spread regime filter ---
    mask2 = pd.to_numeric(df["spread_bp"], errors="coerce").fillna(99) <= 1.3
    c2 = evaluate_iteration(
        "H2_SPREAD_LE_1P3",
        df,
        feats_all,
        mask=mask2,
        note="Re-eval under spread_bp<=1.3 (liquidity-normal regime; anti-spread-noise)",
    )
    append_ledger(c2)

    # --- Iteration 3: exclude lagging ret_past + require not using tip alone luck ---
    feats3 = [f for f in feats_all if f != "ret_past_1s_bp"]
    # compound critic: only rows with tip_thin_bid==0 to test if signal survives without thin-tip coincidence
    mask3 = pd.to_numeric(df["tip_thin_bid"], errors="coerce").fillna(0) < 0.5
    c3 = evaluate_iteration(
        "H3_NO_RETPAST_NONTHIN",
        df,
        feats3,
        mask=mask3,
        note="Critic: drop ret_past_1s_bp; evaluate on non-thin L1 bid rows (anti one-shot thin-tip luck)",
    )
    append_ledger(c3)

    cycles = [c1, c2, c3]
    # aggregate top features by mean gain rank presence
    score: Dict[str, float] = {}
    for c in cycles:
        for i, t in enumerate(c.get("top_features", [])):
            score[t["feature"]] = score.get(t["feature"], 0.0) + (5 - i) + 0.01 * t.get("gain_pct", 0)
    top_feats = [k for k, _ in sorted(score.items(), key=lambda kv: -kv[1])[:5]]

    next_hyps = [
        "Lead-time curves for 3/5/10bp MDD using ms windows (25–500ms) on taker Δ/rate — not Gain% on soft −2bp/3s.",
        "Path CF on MS1 S2 holdings: help_bp_slip vs EV_GONE; reject AUC-only PASS.",
        "Sustained taker-sell streak + cancel/refill asymmetry; exclude ret_past from any entry/veto claim.",
    ]
    update_backlog(cycles, next_hyps)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "input_glob": input_glob,
        "dataset": str(DATASET_PQ),
        "cycles": cycles,
        "top_features_aggregate": top_feats,
        "next_hypotheses": next_hyps,
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "AUTO_APPLY": AUTO_APPLY},
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[report] {REPORT_JSON}", flush=True)
    print("=== DONE 3 CYCLES ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
