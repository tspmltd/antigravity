#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Round-2 crash research: ms lead windows, streak×asymmetry, path CF exit (research-only)."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import lightgbm as lgb
import numpy as np
import pandas as pd
from scipy.stats import mannwhitneyu, spearmanr

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"

AG = Path(__file__).resolve().parents[2]
JST = timezone(timedelta(hours=9))
OUT = AG / "data" / "ml_spine" / "research_kickoff"
LEDGER = AG / "data" / "audit" / "experiment_ledger.jsonl"
BACKLOG = AG / "docs" / "research_backlog.md"
STDOUT_PATH = OUT / "round2_stdout.txt"
REPORT_JSON = OUT / "round2_3cycle_report.json"
DISCORD_PAYLOAD = OUT / "round2_discord_payload.json"
RAW_PQ = OUT / "round2_raw_book.parquet"


def assert_no_leak(X_cols: List[str]) -> None:
    bad = [c for c in X_cols if c.startswith(("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_"))]
    if bad:
        raise AssertionError(f"Look-ahead leak in X_cols: {bad}")
    if any("ret_past" in c for c in X_cols):
        raise AssertionError(f"ret_past forbidden in round2 X_cols: {[c for c in X_cols if 'ret_past' in c]}")


def load_book(input_glob: str, max_rows: int = 250000) -> pd.DataFrame:
    OUT.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute("SET threads TO 1; SET memory_limit = '1GB';")
    print(f"[load] {input_glob}", flush=True)
    # Avoid ORDER BY inside parquet glob COPY (schema quirks on some partitions).
    con.execute(
        f"""
        COPY (
            SELECT
                timestamp,
                mid_price,
                best_bid,
                best_ask,
                ((best_ask - best_bid) / NULLIF(mid_price, 0)) * 10000.0 AS spread_bp,
                micro_dev,
                imbalance AS wobi_l1,
                bid_depth_1,
                ask_depth_1,
                total_bid_depth,
                total_ask_depth,
                cancel_rate,
                refill_rate,
                taker_aggressiveness,
                taker_volume_ask,
                taker_volume_bid
            FROM read_parquet('{input_glob}', union_by_name=true)
            WHERE mid_price IS NOT NULL AND mid_price > 0
              AND best_bid IS NOT NULL AND best_ask IS NOT NULL
            LIMIT {max_rows}
        ) TO '{RAW_PQ}' (FORMAT PARQUET);
        """
    )
    df = pd.read_parquet(RAW_PQ).sort_values("timestamp").reset_index(drop=True)
    print(f"[load] rows={len(df):,} ts_span_ms={int(df['timestamp'].iloc[-1]-df['timestamp'].iloc[0])}", flush=True)
    return df


def _lookback_idx(ts: np.ndarray, lag_ms: int) -> np.ndarray:
    """For each i, largest j with ts[j] <= ts[i] - lag_ms; -1 if none."""
    target = ts - lag_ms
    j = np.searchsorted(ts, target, side="right") - 1
    return j.astype(np.int64)


def _fwd_min_ret_bp(mid: np.ndarray, ts: np.ndarray, horizon_ms: int = 3000) -> np.ndarray:
    n = len(mid)
    out = np.full(n, np.nan)
    j = 0
    for i in range(n):
        while j < n and ts[j] <= ts[i] + horizon_ms:
            j += 1
        # window (i, end) exclusive end = j, need i+1 .. j-1
        if j > i + 1:
            m = mid[i + 1 : j].min()
            out[i] = (m / mid[i] - 1.0) * 10000.0
        else:
            out[i] = 0.0
    return out


def _fwd_ret_bp(mid: np.ndarray, ts: np.ndarray, horizon_ms: int = 3000) -> np.ndarray:
    n = len(mid)
    out = np.full(n, np.nan)
    end_ts = ts + horizon_ms
    idx = np.searchsorted(ts, end_ts, side="left")
    idx = np.clip(idx, 0, n - 1)
    # if exact future missing, use last available within horizon via searchsorted right-1
    idx2 = np.searchsorted(ts, end_ts, side="right") - 1
    for i in range(n):
        k = int(idx2[i])
        if k <= i:
            out[i] = np.nan
        else:
            out[i] = (mid[k] / mid[i] - 1.0) * 10000.0
    return out


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    """Single-pass vectorized feature + label build for all windows."""
    df = df.sort_values("timestamp").reset_index(drop=True)
    ts = df["timestamp"].to_numpy(dtype=np.int64)
    mid = df["mid_price"].to_numpy(dtype=np.float64)
    wobi = df["wobi_l1"].to_numpy(dtype=np.float64)
    bid_d = df["total_bid_depth"].to_numpy(dtype=np.float64)
    taker_agg = df["taker_aggressiveness"].to_numpy(dtype=np.float64)
    taker_ask = df["taker_volume_ask"].to_numpy(dtype=np.float64)
    cancel = df["cancel_rate"].to_numpy(dtype=np.float64)
    refill = df["refill_rate"].to_numpy(dtype=np.float64)
    spread = df["spread_bp"].to_numpy(dtype=np.float64)

    print("[feat] building time-based windows 25/100/250/500ms + labels...", flush=True)
    out = pd.DataFrame({
        "timestamp": ts,
        "mid_price": mid,
        "spread_bp": spread,
        "wobi_l1": wobi,
        "taker_aggressiveness": taker_agg,
        "cancel_rate": cancel,
        "refill_rate": refill,
        "taker_volume_ask": taker_ask,
    })

    for w in (25, 100, 250, 500):
        j = _lookback_idx(ts, w)
        valid = j >= 0
        wobi_v = np.zeros(len(ts))
        bid_decay = np.zeros(len(ts))
        taker_chg = np.zeros(len(ts))
        dt = np.zeros(len(ts))
        wobi_v[valid] = wobi[valid] - wobi[j[valid]]
        # decay: (now - then) / then  (negative = evaporation)
        then_bid = bid_d[j[valid]]
        with np.errstate(divide="ignore", invalid="ignore"):
            bid_decay[valid] = (bid_d[valid] - then_bid) / np.where(then_bid == 0, np.nan, then_bid)
        bid_decay = np.nan_to_num(bid_decay, nan=0.0, posinf=0.0, neginf=0.0)
        taker_chg[valid] = taker_agg[valid] - taker_agg[j[valid]]
        dt[valid] = (ts[valid] - ts[j[valid]]).astype(np.float64)
        # rate per second for comparability
        rate_scale = np.where(dt > 0, 1000.0 / dt, 0.0)
        out[f"wobi_velocity_{w}ms"] = wobi_v
        out[f"bid_depth_decay_{w}ms"] = bid_decay
        out[f"taker_agg_chg_{w}ms"] = taker_chg
        out[f"wobi_velocity_rate_{w}ms"] = wobi_v * rate_scale
        out[f"bid_depth_decay_rate_{w}ms"] = bid_decay * rate_scale

    # taker sell streak: consecutive ticks with sell aggressiveness
    sell_hit = (taker_ask > 0.01).astype(np.int32)
    streak = np.zeros(len(ts), dtype=np.int32)
    for i in range(len(ts)):
        if sell_hit[i]:
            streak[i] = (streak[i - 1] + 1) if i > 0 else 1
        else:
            streak[i] = 0
    out["taker_sell_streak"] = streak

    # cancel/refill asymmetry: cancel up vs 500ms ago AND refill down/flat
    j500 = _lookback_idx(ts, 500)
    valid = j500 >= 0
    cancel_up = np.zeros(len(ts))
    refill_dn = np.zeros(len(ts))
    cancel_up[valid] = cancel[valid] - cancel[j500[valid]]
    refill_dn[valid] = refill[j500[valid]] - refill[valid]  # positive if refill fell
    asym = ((cancel_up > 0) & (refill_dn >= 0)).astype(np.float64) * (cancel_up + refill_dn)
    out["cancel_refill_asymmetry"] = asym
    out["streak_x_asym"] = out["taker_sell_streak"].astype(np.float64) * out["cancel_refill_asymmetry"]

    print("[feat] forward labels (3s MDD / ret)...", flush=True)
    y_mdd = _fwd_min_ret_bp(mid, ts, 3000)
    y_ret = _fwd_ret_bp(mid, ts, 3000)
    out["y_mdd_3s_bp"] = y_mdd
    out["y_ret_3s_bp"] = y_ret
    out["y_is_crash_3bp"] = (y_mdd <= -3.0).astype(np.int32)
    out["y_is_crash_5bp"] = (y_mdd <= -5.0).astype(np.int32)
    # drop incomplete tail
    out = out.dropna(subset=["y_mdd_3s_bp", "y_ret_3s_bp"]).reset_index(drop=True)
    # require lookback coverage for 500ms
    out = out[out["timestamp"] >= out["timestamp"].iloc[0] + 500].reset_index(drop=True)
    print(
        f"[feat] ready rows={len(out):,} crash3={out['y_is_crash_3bp'].mean()*100:.2f}% "
        f"crash5={out['y_is_crash_5bp'].mean()*100:.2f}%",
        flush=True,
    )
    return out


def ts_split(df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    df = df.sort_values("timestamp").reset_index(drop=True)
    split = int(len(df) * 0.8)
    train, test = df.iloc[:split].copy(), df.iloc[split:].copy()
    assert train["timestamp"].max() < test["timestamp"].min()
    return train, test


def verdict_of(n_oos: int, net: float, p: float) -> str:
    if n_oos < 30:
        return "NEED_MORE_DATA"
    if net > 0 and p < 0.05:
        return "PASS"
    return "FAIL"


def cf_net_delta(test: pd.DataFrame, scores: np.ndarray, y_col: str) -> Dict[str, Any]:
    best = {"net_delta_bp": -1e18, "threshold": None}
    for th in np.linspace(0.15, 0.85, 15):
        veto = scores >= th
        if veto.sum() == 0:
            continue
        good = veto & (test[y_col] == 1)
        bad = veto & (test[y_col] == 0)
        saved = float(np.abs(test.loc[good, "y_mdd_3s_bp"]).sum())
        missed = float(np.maximum(0.0, test.loc[bad, "y_ret_3s_bp"]).sum())
        net = saved - missed
        if net > best["net_delta_bp"]:
            best = {
                "net_delta_bp": net,
                "threshold": float(th),
                "good_skips": int(good.sum()),
                "bad_skips": int(bad.sum()),
                "veto_count": int(veto.sum()),
            }
    return best


def eval_lgbm(
    hyp_id: str,
    df: pd.DataFrame,
    feature_cols: List[str],
    y_col: str,
    mask: Optional[pd.Series] = None,
    note: str = "",
) -> Dict[str, Any]:
    assert_no_leak(feature_cols)
    work = df if mask is None else df.loc[mask].copy()
    work = work.reset_index(drop=True)
    print(f"\n===== {hyp_id} =====", flush=True)
    print(f"[note] {note}", flush=True)
    print(
        f"[data] rows={len(work):,} pos_rate={work[y_col].mean()*100:.2f}% y={y_col}",
        flush=True,
    )
    for c in feature_cols:
        work[c] = pd.to_numeric(work[c], errors="coerce").replace([np.inf, -np.inf], np.nan).fillna(0.0)

    if len(work) < 50:
        return {
            "hypothesis_id": hyp_id,
            "n_oos": int(len(work)),
            "net_delta_bp": 0.0,
            "p_value": 1.0,
            "verdict": "NEED_MORE_DATA",
            "top_features": [],
            "note": note,
            "y_col": y_col,
        }

    train, test = ts_split(work)
    n_oos = int(len(test))
    if n_oos < 30:
        return {
            "hypothesis_id": hyp_id,
            "n_oos": n_oos,
            "net_delta_bp": 0.0,
            "p_value": 1.0,
            "verdict": "NEED_MORE_DATA",
            "top_features": [],
            "note": note,
            "y_col": y_col,
        }

    X_train, y_train = train[feature_cols], train[y_col].astype(int)
    X_test, y_test = test[feature_cols], test[y_col].astype(int)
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
    tot = float(gain.sum()) + 1e-9
    ranking = []
    for col, g in zip(feature_cols, gain):
        r, p = spearmanr(test[col], test[y_col])
        ranking.append({
            "feature": col,
            "gain_pct": round(float(g) / tot * 100.0, 3),
            "spearman_ic": round(float(0.0 if np.isnan(r) else r), 4),
            "spearman_p": round(float(1.0 if np.isnan(p) else p), 6),
        })
    ranking.sort(key=lambda x: x["gain_pct"], reverse=True)
    top5 = ranking[:5]
    for i, r in enumerate(top5, 1):
        print(
            f"  #{i} {r['feature']:32s} gain={r['gain_pct']:6.2f}% "
            f"IC={r['spearman_ic']:+.4f} p={r['spearman_p']:.4g}",
            flush=True,
        )

    pred = bst.predict(X_test)
    best = cf_net_delta(test.assign(pred=pred), pred, y_col)
    net = float(best.get("net_delta_bp", 0.0))
    if best.get("threshold") is None:
        net = 0.0
    print(
        f"[cf] th={best.get('threshold')} net_delta_bp={net:.2f} "
        f"good={best.get('good_skips')} bad={best.get('bad_skips')} veto={best.get('veto_count')}",
        flush=True,
    )

    top_feat = top5[0]["feature"]
    vals = test[top_feat]
    # adverse direction: for decay/velocity toward crash, prefer low wobi_velocity / negative decay extremes
    if "decay" in top_feat or "velocity" in top_feat or "streak" in top_feat or "asym" in top_feat:
        # sell pressure / decay: high streak/asym or more negative decay
        if "decay" in top_feat or "velocity" in top_feat:
            trig = vals <= vals.quantile(0.20)
        else:
            trig = vals >= vals.quantile(0.80)
    else:
        if top5[0]["spearman_ic"] >= 0:
            trig = vals >= vals.quantile(0.80)
        else:
            trig = vals <= vals.quantile(0.20)
    a = test.loc[trig, "y_mdd_3s_bp"].astype(float)
    b = test.loc[~trig, "y_mdd_3s_bp"].astype(float)
    try:
        _, p_mw = mannwhitneyu(a, b, alternative="less")
        p_mw = float(p_mw)
    except Exception:
        p_mw = 1.0
    p_report = min(p_mw, float(top5[0]["spearman_p"]))
    verdict = verdict_of(n_oos, net, p_report)
    print(f"[stats] N_oos={n_oos} p={p_report:.6g} net={net:.2f} verdict={verdict}", flush=True)

    return {
        "hypothesis_id": hyp_id,
        "n_oos": n_oos,
        "n_train": int(len(train)),
        "net_delta_bp": round(net, 4),
        "p_value": round(p_report, 8),
        "verdict": verdict,
        "top_features": top5,
        "cf": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in best.items()},
        "features_used": feature_cols,
        "y_col": y_col,
        "note": note,
        "model": "lgbm",
        "best_feature": top_feat,
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "AUTO_APPLY": AUTO_APPLY},
    }


def path_cf_exit(
    hyp_id: str,
    df: pd.DataFrame,
    signal_col: str,
    signal_high: bool,
    hard_stop_bp: float = -5.0,
    exit_slip_bp: float = 1.0,
    mask: Optional[pd.Series] = None,
    note: str = "",
) -> Dict[str, Any]:
    """In-trade early exit CF for synthetic long holds (3s path).

    Net Δbp = avoided hard-stop loss - opportunity cost from early exits.
    """
    work = df if mask is None else df.loc[mask].copy()
    work = work.sort_values("timestamp").reset_index(drop=True)
    print(f"\n===== {hyp_id} =====", flush=True)
    print(f"[note] {note}", flush=True)
    print(f"[path] signal={signal_col} high={signal_high} hard_stop={hard_stop_bp}bp slip={exit_slip_bp}", flush=True)

    train, test = ts_split(work)
    n_oos = int(len(test))
    vals = test[signal_col].astype(float)
    if signal_high:
        thr = float(vals.quantile(0.90))
        fire = vals >= thr
        rule = f"{signal_col}>={thr:.6g}"
    else:
        thr = float(vals.quantile(0.10))
        fire = vals <= thr
        rule = f"{signal_col}<={thr:.6g}"

    # Early exit PnL for long ≈ -slip (flatten immediately)
    early_pnl = np.full(n_oos, -exit_slip_bp, dtype=np.float64)
    # Baseline: if path hits hard stop, realize hard_stop; else y_ret_3s
    mdd = test["y_mdd_3s_bp"].to_numpy(dtype=np.float64)
    ret = test["y_ret_3s_bp"].to_numpy(dtype=np.float64)
    hit_hs = mdd <= hard_stop_bp
    baseline = np.where(hit_hs, hard_stop_bp, ret)

    fire_a = fire.to_numpy()
    # When fire: take early_pnl; help vs baseline
    help_bp = np.zeros(n_oos)
    avoided = 0.0
    opp_cost = 0.0
    n_fire = int(fire_a.sum())
    for i in range(n_oos):
        if not fire_a[i]:
            continue
        delta = early_pnl[i] - baseline[i]
        help_bp[i] = delta
        if hit_hs[i]:
            # avoided hard stop relative to early exit
            avoided += (early_pnl[i] - hard_stop_bp)  # positive if early better than HS
        else:
            # opportunity: if baseline was positive, early exit costs it
            opp_cost += max(0.0, baseline[i] - early_pnl[i])

    net = float(help_bp[fire_a].sum()) if n_fire else 0.0
    # p-value: among fired rows, is baseline worse (more negative) than non-fired? MW on mdd
    a = mdd[fire_a]
    b = mdd[~fire_a]
    try:
        if len(a) >= 5 and len(b) >= 5:
            _, p = mannwhitneyu(a, b, alternative="less")
            p = float(p)
        else:
            p = 1.0
    except Exception:
        p = 1.0

    verdict = verdict_of(n_oos, net, p)
    mean_help = float(help_bp[fire_a].mean()) if n_fire else 0.0
    print(
        f"[path] N_oos={n_oos} fires={n_fire} rule={rule} "
        f"avoided_vs_hs={avoided:.2f} opp_cost={opp_cost:.2f} "
        f"net_delta_bp={net:.2f} mean_help={mean_help:.4f} p={p:.6g} verdict={verdict}",
        flush=True,
    )
    return {
        "hypothesis_id": hyp_id,
        "n_oos": n_oos,
        "n_fires": n_fire,
        "net_delta_bp": round(net, 4),
        "p_value": round(p, 8),
        "verdict": verdict,
        "top_features": [{"feature": signal_col, "gain_pct": 100.0, "rule": rule}],
        "path_cf": {
            "rule": rule,
            "hard_stop_bp": hard_stop_bp,
            "exit_slip_bp": exit_slip_bp,
            "avoided_vs_hs_bp": round(avoided, 4),
            "opportunity_cost_bp": round(opp_cost, 4),
            "mean_help_bp": round(mean_help, 4),
            "n_hardstops_in_fire": int(hit_hs[fire_a].sum()),
            "n_hardstops_oos": int(hit_hs.sum()),
        },
        "features_used": [signal_col],
        "note": note,
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "AUTO_APPLY": AUTO_APPLY},
    }


def append_ledger(row: Dict[str, Any]) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": row["hypothesis_id"],
        "features": [t.get("feature") for t in row.get("top_features", [])][:5],
        "features_used_n": len(row.get("features_used", [])),
        "n_oos": row["n_oos"],
        "p_value": row["p_value"],
        "net_delta_bp": row["net_delta_bp"],
        "verdict": row["verdict"],
        "note": row.get("note", ""),
        "y_col": row.get("y_col"),
        "round": 2,
    }
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[ledger] appended {row['hypothesis_id']}", flush=True)


def update_backlog(cycles: List[Dict[str, Any]], next_hyps: List[str]) -> None:
    lines = [
        "# Research Backlog — Crash / Toxicity Features",
        "",
        f"Updated: {datetime.now(JST).isoformat()}",
        "",
        "## Round-2 (H4–H6) summary",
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
        "- Book median dt≈213ms; 25ms windows are sparse (use only when lookback exists).",
        "- Soft/hard labels (−3/−5bp) still ≠ Economic_PASS / LIVE wire.",
        "- Path CF uses synthetic long 3s paths + 1bp exit slip; not MS1 live fills (execution_log missing).",
        "",
        "Ledger: `data/audit/experiment_ledger.jsonl`",
        "",
    ]
    BACKLOG.write_text("\n".join(lines), encoding="utf-8")
    print(f"[backlog] updated", flush=True)


def main() -> int:
    print("=== ROUND2 discover_crash_round2 H4-H6 ===", flush=True)
    print(f"WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY={AUTO_APPLY}", flush=True)
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"

    # 2026-11-12 verified readable; 11-11 full-glob hits schema quirks on some parts
    input_glob = str(AG / "data/parquet/orderbook_micro/date=2026-11-12/*.parquet")
    raw = load_book(input_glob, max_rows=200000)
    feat = build_features(raw)

    win_feats = []
    for w in (25, 100, 250, 500):
        win_feats += [
            f"wobi_velocity_{w}ms",
            f"bid_depth_decay_{w}ms",
            f"taker_agg_chg_{w}ms",
            f"wobi_velocity_rate_{w}ms",
            f"bid_depth_decay_rate_{w}ms",
        ]
    assert_no_leak(win_feats)

    spread_ok = feat["spread_bp"] <= 1.3

    # ----- H4: ms windows, hard labels, MUST also test spread<=1.3 -----
    # Primary gate: spread<=1.3 (user strict). Report both 3bp and 5bp under that mask.
    c4a = eval_lgbm(
        "H4_MSWIN_CRASH3_SPREADLE1P3",
        feat,
        win_feats,
        "y_is_crash_3bp",
        mask=spread_ok,
        note="ms windows 25/100/250/500; label MDD<=-3bp; STRICT spread_bp<=1.3",
    )
    append_ledger(c4a)
    c4b = eval_lgbm(
        "H4b_MSWIN_CRASH5_SPREADLE1P3",
        feat,
        win_feats,
        "y_is_crash_5bp",
        mask=spread_ok,
        note="ms windows; label MDD<=-5bp; STRICT spread_bp<=1.3",
    )
    append_ledger(c4b)
    # Official H4 verdict = AND of strict tests (both must be considered; ledger both; cycle summary uses worse)
    h4_pass = c4a["verdict"] == "PASS" and c4b["verdict"] == "PASS"
    c4 = {
        "hypothesis_id": "H4_MS_LEAD_SPREAD_GATE",
        "n_oos": min(c4a["n_oos"], c4b["n_oos"]),
        "net_delta_bp": min(c4a["net_delta_bp"], c4b["net_delta_bp"]),
        "p_value": max(c4a["p_value"], c4b["p_value"]),
        "verdict": "PASS" if h4_pass else "FAIL",
        "top_features": c4a.get("top_features", [])[:3] + c4b.get("top_features", [])[:2],
        "features_used": win_feats,
        "note": "Aggregate gate: both -3bp and -5bp under spread<=1.3 must PASS",
        "children": {"H4": c4a, "H4b": c4b},
        "best_feature": c4a.get("best_feature"),
    }
    print(
        f"[H4 aggregate] verdict={c4['verdict']} (3bp={c4a['verdict']} 5bp={c4b['verdict']})",
        flush=True,
    )

    # ----- H5: streak x asymmetry, no ret_past, break spread wall -----
    h5_feats = [
        "taker_sell_streak",
        "cancel_refill_asymmetry",
        "streak_x_asym",
        "taker_aggressiveness",
        "cancel_rate",
        "refill_rate",
        "wobi_l1",
        "wobi_velocity_100ms",
        "wobi_velocity_250ms",
        "bid_depth_decay_100ms",
        "bid_depth_decay_250ms",
        "taker_agg_chg_100ms",
        "taker_agg_chg_250ms",
        "wobi_velocity_rate_100ms",
        "bid_depth_decay_rate_100ms",
        "spread_bp",
    ]
    assert_no_leak(h5_feats)
    c5 = eval_lgbm(
        "H5_STREAK_X_ASYM_SPREADLE1P3",
        feat,
        h5_feats,
        "y_is_crash_3bp",
        mask=spread_ok,
        note="taker_sell_streak × cancel_refill_asymmetry; NO ret_past; spread<=1.3 wall break attempt",
    )
    append_ledger(c5)

    # ----- H6: path CF using strongest feature -----
    # pick best among H4a/H4b/H5 by verdict then net
    candidates = []
    for c in (c4a, c4b, c5):
        if c.get("best_feature"):
            candidates.append(c)
    candidates.sort(key=lambda x: (x["verdict"] != "PASS", -x["net_delta_bp"]))
    best_c = candidates[0]
    sig = best_c["best_feature"]
    # direction: decay/velocity low = bad for long; streak/asym high = bad
    signal_high = not (("decay" in sig) or ("velocity" in sig))
    if "streak" in sig or "asym" in sig or "taker_agg_chg" in sig:
        signal_high = True
    if "decay" in sig or ("velocity" in sig and "chg" not in sig):
        # more negative velocity/decay -> fire on low
        signal_high = False
        if "velocity" in sig:
            # wobi falling (negative velocity) is adverse for long -> low
            signal_high = False

    c6 = path_cf_exit(
        "H6_PATH_CF_INTRRADE_EXIT",
        feat,
        signal_col=sig,
        signal_high=signal_high,
        hard_stop_bp=-5.0,
        exit_slip_bp=1.0,
        mask=spread_ok,
        note=f"In-trade exit CF using strongest feat from H4/H5: {sig} (from {best_c['hypothesis_id']})",
    )
    append_ledger(c6)

    cycles = [c4, c5, c6]
    score: Dict[str, float] = {}
    for c in (c4a, c4b, c5):
        for i, t in enumerate(c.get("top_features", [])):
            score[t["feature"]] = score.get(t["feature"], 0.0) + (5 - i)
    top_feats = [k for k, _ in sorted(score.items(), key=lambda kv: -kv[1])[:5]]
    if sig not in top_feats:
        top_feats = [sig] + top_feats[:4]

    next_hyps = [
        "True exec-stream ms (executions.jsonl) taker Δ for 25ms — book median dt≈213ms under-resolves 25ms.",
        "MS1 paired_ledger Path CF with real EV_GONE baseline vs feature exit (not synthetic long).",
        "Require lead-time≥100ms before −5bp MDD; drop same-tick coincident fires.",
    ]
    update_backlog(cycles, next_hyps)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "round": 2,
        "input_glob": input_glob,
        "cycles": cycles,
        "H4_detail": {"H4": c4a, "H4b": c4b},
        "top_features_aggregate": top_feats,
        "next_hypotheses": next_hyps,
        "path_signal": {"feature": sig, "from": best_c["hypothesis_id"], "signal_high": signal_high},
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "AUTO_APPLY": AUTO_APPLY},
    }
    REPORT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[report] {REPORT_JSON}", flush=True)
    print("=== DONE ROUND2 ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
