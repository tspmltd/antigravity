#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Entry EV Path Profiler V3 OOS backtest — Train 75% / Test 25%.

POST ASOF features only. Path join: zero_mfe / hit_order.
Rule_ENTRY_V3_TOXIC_GATE: zero_mfe_pred>=0.75 & ev<-1.0 & top toxic, Skip<=15%.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
DuckDB threads=1 memory_limit=1GB.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

from scripts.research.entry_ev_v3_profiler import (  # noqa: E402
    CLASS_NORMAL,
    CLASS_PRIME,
    CLASS_TOXIC,
    SKIP_RATE_MAX,
    V3Params,
    apply_skip_rate_cap,
    fit_params,
    profile_post,
    save_params,
)

JST = timezone(timedelta(hours=9))
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"
OBS_PATH = ROOT / "data" / "audit" / "entry_ev_observations.jsonl"
FEATURE_LAKE = ROOT / "data" / "feature_lake"
OUT_REPORT = ROOT / "data" / "audit" / "entry_ev_v3_oos_report.json"
PARAMS_PATH = ROOT / "data" / "config" / "entry_ev_v3_params.json"
HARDSTOP_BP = 4.0
ASOF_TOL_MS = 3000
TRAIN_FRAC = 0.75
ZERO_MFE_BP = 0.5


def _parse_entry_ms(row: Dict[str, Any]) -> Optional[int]:
    for k in ("entry_time", "entry_ts", "ts_unix"):
        v = row.get(k)
        if v is None:
            continue
        try:
            if isinstance(v, (int, float)):
                fv = float(v)
                if fv > 1e12:
                    return int(fv)
                if fv > 1e9:
                    return int(fv * 1000.0)
                return int(fv * 1000.0)
            dt = datetime.fromisoformat(str(v))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=JST)
            return int(dt.timestamp() * 1000.0)
        except Exception:
            continue
    return None


def load_ledger_trades() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if UNIFIED_LEDGER.exists():
        with UNIFIED_LEDGER.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                ems = _parse_entry_ms(o)
                if ems is None or o.get("ret_bp") is None:
                    continue
                pnl = float(o["ret_bp"])
                mae = float(o.get("mae_bp") or 0.0)
                mfe = float(o.get("mfe_bp") or 0.0)
                rows.append(
                    {
                        "source": "UNIFIED",
                        "strategy_id": str(o.get("strategy") or ""),
                        "side": str(o.get("side") or "BUY").upper(),
                        "entry_ms": int(ems),
                        "realized_pnl_bp": pnl,
                        "mae_bp": mae,
                        "mfe_bp": mfe,
                        "zero_mfe": mfe < ZERO_MFE_BP,
                        "hit_order": _hit_order(mfe, mae),
                        "hardstop": abs(mae) >= HARDSTOP_BP or pnl <= -HARDSTOP_BP,
                    }
                )
    if TF_LEDGER.exists():
        with TF_LEDGER.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                ems = _parse_entry_ms(o)
                if ems is None or o.get("pnl_bp") is None:
                    continue
                pnl = float(o["pnl_bp"])
                mae = float(o.get("mae_bp") or 0.0)
                mfe = float(o.get("mfe_bp") or 0.0)
                rows.append(
                    {
                        "source": "TF",
                        "strategy_id": str(o.get("strategy_id") or ""),
                        "side": str(o.get("side") or "BUY").upper(),
                        "entry_ms": int(ems),
                        "realized_pnl_bp": pnl,
                        "mae_bp": mae,
                        "mfe_bp": mfe,
                        "zero_mfe": mfe < ZERO_MFE_BP,
                        "hit_order": _hit_order(mfe, mae),
                        "hardstop": abs(mae) >= HARDSTOP_BP or pnl <= -HARDSTOP_BP,
                    }
                )
    if OBS_PATH.exists():
        posts: Dict[str, Dict[str, Any]] = {}
        paths: Dict[str, Dict[str, Any]] = {}
        with OBS_PATH.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                tid = str(o.get("trace_id") or "")
                if not tid:
                    continue
                if o.get("event") == "POST_SNAPSHOT":
                    posts[tid] = o
                elif o.get("event") == "PATH_OUTCOME":
                    paths[tid] = o
        for tid, path in paths.items():
            p = posts.get(tid)
            if not p or path.get("realized_pnl_bp") is None:
                continue
            ems = _parse_entry_ms(p)
            if ems is None:
                continue
            pnl = float(path["realized_pnl_bp"])
            mae = float(path.get("mae_bp") or 0.0)
            mfe = float(path.get("mfe_bp") or 0.0)
            rows.append(
                {
                    "source": str(p.get("source") or "OBS"),
                    "strategy_id": str(p.get("strategy_id") or ""),
                    "side": str(p.get("side") or "BUY").upper(),
                    "entry_ms": int(ems),
                    "realized_pnl_bp": pnl,
                    "mae_bp": mae,
                    "mfe_bp": mfe,
                    "zero_mfe": bool(path.get("zero_mfe")) if path.get("zero_mfe") is not None else mfe < ZERO_MFE_BP,
                    "hit_order": str(path.get("hit_order") or _hit_order(mfe, mae)),
                    "hardstop": abs(mae) >= HARDSTOP_BP or pnl <= -HARDSTOP_BP,
                    "spread_bp": float(p.get("spread_bp") or 0.0),
                    "wobi_l1": float(p.get("wobi_l1") or 0.0),
                    "ofi_1s": float(p.get("ofi_1s") or 0.0),
                    "ofi_5s": float(p.get("ofi_5s") or 0.0),
                    "cancel_velocity_qty_1s": float(p.get("cancel_velocity_qty_1s") or 0.0),
                    "book_replenish_ratio": float(p.get("book_replenish_ratio") or 0.5),
                    "queue_depletion_rate": float(p.get("queue_depletion_rate") or 0.0),
                    "micro_dev_bp": float(p.get("micro_dev_bp") or 0.0),
                    "wobi_velocity_1s": float(p.get("wobi_velocity_1s") or 0.0),
                    "bid_depth_decay_1s": float(p.get("bid_depth_decay_1s") or 0.0),
                    "ask_depth_decay_1s": float(p.get("ask_depth_decay_1s") or 0.0),
                    "feat_source": "POST_FROZEN_OBS",
                }
            )
    rows.sort(key=lambda r: r["entry_ms"])
    return rows


def _hit_order(mfe: float, mae: float) -> str:
    if mfe >= 5.0 and abs(mae) < 4.0:
        return "HIT_MFE_5_FIRST"
    if abs(mae) >= 4.0:
        return "HIT_MAE_4_FIRST"
    return "OTHER"


def asof_feature_lake(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    need = [t for t in trades if t.get("feat_source") != "POST_FROZEN_OBS"]
    have = [t for t in trades if t.get("feat_source") == "POST_FROZEN_OBS"]
    if not need:
        return have
    try:
        import duckdb
        import pandas as pd
    except Exception as exc:
        print(f"[entry_ev_v3] IMPORT_FAIL {exc}", flush=True)
        return have

    tmin = min(t["entry_ms"] for t in need) - 15_000
    tmax = max(t["entry_ms"] for t in need) + 1_000
    days = set()
    for t in need:
        dt = datetime.fromtimestamp(t["entry_ms"] / 1000.0, tz=JST)
        days.add(dt.strftime("%Y-%m-%d"))
        days.add((dt - timedelta(days=1)).strftime("%Y-%m-%d"))
    globs = []
    for d in sorted(days):
        p = FEATURE_LAKE / f"date={d}"
        if p.exists():
            globs.append(str(p / "hour=*.parquet"))
    if not globs:
        print("[entry_ev_v3] feature_lake_empty", flush=True)
        return have

    con = duckdb.connect()
    con.execute("SET threads TO 1")
    con.execute("SET memory_limit = '1GB'")
    union = ", ".join(f"'{g}'" for g in globs)
    # Causal POST features + lag-derived velocity/decay (no fwd_/label_)
    q = f"""
    WITH raw AS (
      SELECT
        CAST(timestamp AS BIGINT) AS ts,
        CAST(spread_bp AS DOUBLE) AS spread_bp,
        CAST(bb_sz AS DOUBLE) AS bb_sz,
        CAST(ba_sz AS DOUBLE) AS ba_sz,
        CAST(l1_ratio AS DOUBLE) AS l1_ratio,
        CAST(micro_dev AS DOUBLE) AS micro_dev,
        CAST(micro_dev_delta_rate AS DOUBLE) AS micro_dev_delta_rate,
        CAST(cancel_velocity_qty_1s AS DOUBLE) AS cancel_velocity_qty_1s,
        CAST(book_replenish_ratio AS DOUBLE) AS book_replenish_ratio,
        CAST(queue_depletion_rate_bid AS DOUBLE) AS q_bid,
        CAST(queue_depletion_rate_ask AS DOUBLE) AS q_ask
      FROM read_parquet([{union}], union_by_name=true)
      WHERE CAST(timestamp AS BIGINT) >= {tmin} AND CAST(timestamp AS BIGINT) <= {tmax}
    ),
    lagged AS (
      SELECT
        ts,
        spread_bp,
        COALESCE(
          (bb_sz - ba_sz) / NULLIF(bb_sz + ba_sz, 0),
          (2.0 * l1_ratio) - 1.0,
          0.0
        ) AS wobi_l1,
        COALESCE(micro_dev_delta_rate, 0.0) AS ofi_1s,
        COALESCE(micro_dev, 0.0) AS ofi_5s,
        COALESCE(micro_dev, 0.0) AS micro_dev_bp,
        COALESCE(cancel_velocity_qty_1s, 0.0) AS cancel_velocity_qty_1s,
        COALESCE(book_replenish_ratio, 0.5) AS book_replenish_ratio,
        COALESCE(q_bid, 0.0) + COALESCE(q_ask, 0.0) AS queue_depletion_rate,
        bb_sz,
        ba_sz,
        lag(bb_sz, 1) OVER (ORDER BY ts) AS bb_lag,
        lag(ba_sz, 1) OVER (ORDER BY ts) AS ba_lag,
        lag(
          COALESCE(
            (bb_sz - ba_sz) / NULLIF(bb_sz + ba_sz, 0),
            (2.0 * l1_ratio) - 1.0,
            0.0
          ), 1
        ) OVER (ORDER BY ts) AS wobi_lag,
        lag(ts, 1) OVER (ORDER BY ts) AS ts_lag
      FROM raw
    )
    SELECT
      ts,
      spread_bp,
      wobi_l1,
      ofi_1s,
      ofi_5s,
      micro_dev_bp,
      cancel_velocity_qty_1s,
      book_replenish_ratio,
      queue_depletion_rate,
      CASE WHEN wobi_lag IS NOT NULL THEN wobi_l1 - wobi_lag ELSE 0.0 END AS wobi_velocity_1s,
      CASE
        WHEN bb_lag IS NOT NULL AND bb_lag > 1e-9 THEN (bb_sz / bb_lag) - 1.0
        ELSE 0.0
      END AS bid_depth_decay_1s,
      CASE
        WHEN ba_lag IS NOT NULL AND ba_lag > 1e-9 THEN (ba_sz / ba_lag) - 1.0
        ELSE 0.0
      END AS ask_depth_decay_1s,
      -- taker_trend / vr20 proxies (causal)
      ofi_1s AS taker_trend_10s,
      (1.0 + LEAST(4.0, ABS(ofi_1s) * 8.0 + GREATEST(0.0, cancel_velocity_qty_1s) * 20.0)) AS vol_ratio_20
    FROM lagged
    ORDER BY ts
    """
    try:
        book = con.execute(q).df()
    except Exception as exc:
        print(f"[entry_ev_v3] duckdb_fail {type(exc).__name__}:{exc}", flush=True)
        con.close()
        return have
    con.close()
    if book is None or book.empty:
        print("[entry_ev_v3] book_empty", flush=True)
        return have

    tdf = __import__("pandas").DataFrame(need).sort_values("entry_ms")
    book = book.sort_values("ts")
    merged = __import__("pandas").merge_asof(
        tdf,
        book,
        left_on="entry_ms",
        right_on="ts",
        direction="backward",
        tolerance=ASOF_TOL_MS,
    )
    out: List[Dict[str, Any]] = list(have)
    n_hit = 0
    pd = __import__("pandas")
    for _, r in merged.iterrows():
        if pd.isna(r.get("ts")):
            continue
        n_hit += 1
        out.append(
            {
                "source": r["source"],
                "strategy_id": r["strategy_id"],
                "side": r["side"],
                "entry_ms": int(r["entry_ms"]),
                "realized_pnl_bp": float(r["realized_pnl_bp"]),
                "mae_bp": float(r.get("mae_bp") or 0.0),
                "mfe_bp": float(r.get("mfe_bp") or 0.0),
                "zero_mfe": bool(r.get("zero_mfe")),
                "hit_order": str(r.get("hit_order") or _hit_order(float(r.get("mfe_bp") or 0.0), float(r.get("mae_bp") or 0.0))),
                "hardstop": bool(r.get("hardstop")),
                "spread_bp": float(r.get("spread_bp") or 0.0),
                "wobi_l1": float(r.get("wobi_l1") or 0.0),
                "ofi_1s": float(r.get("ofi_1s") or 0.0),
                "ofi_5s": float(r.get("ofi_5s") or 0.0),
                "cancel_velocity_qty_1s": float(r.get("cancel_velocity_qty_1s") or 0.0),
                "book_replenish_ratio": float(r.get("book_replenish_ratio") or 0.5),
                "queue_depletion_rate": float(r.get("queue_depletion_rate") or 0.0),
                "micro_dev_bp": float(r.get("micro_dev_bp") or 0.0),
                "wobi_velocity_1s": float(r.get("wobi_velocity_1s") or 0.0),
                "bid_depth_decay_1s": float(r.get("bid_depth_decay_1s") or 0.0),
                "ask_depth_decay_1s": float(r.get("ask_depth_decay_1s") or 0.0),
                "taker_trend_10s": float(r.get("taker_trend_10s") or 0.0),
                "vol_ratio_20": float(r.get("vol_ratio_20") or 1.0),
                "feat_source": "FEATURE_LAKE_ASOF",
            }
        )
    print(
        f"[entry_ev_v3] asof need={len(need)} hit={n_hit} obs_frozen={len(have)} "
        f"book_rows={len(book)} globs={len(globs)}",
        flush=True,
    )
    out.sort(key=lambda r: r["entry_ms"])
    return out


def time_split(
    rows: List[Dict[str, Any]], frac: float = TRAIN_FRAC
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    if not rows:
        return [], []
    rows = sorted(rows, key=lambda r: r["entry_ms"])
    n = len(rows)
    cut = max(1, int(math.floor(n * float(frac))))
    if cut >= n:
        cut = n - 1
    return rows[:cut], rows[cut:]


def annotate(rows: List[Dict[str, Any]], params: V3Params) -> List[Dict[str, Any]]:
    out = []
    for r in rows:
        prof = profile_post(r, str(r.get("side") or "BUY"), params)
        rr = dict(r)
        rr.update(prof)
        # Path labels: recompute from mfe/mae (never from predictors)
        mfe = float(rr.get("mfe_bp") or 0.0)
        mae = float(rr.get("mae_bp") or 0.0)
        rr["zero_mfe"] = bool(mfe < ZERO_MFE_BP)
        rr["hit_order"] = str(rr.get("hit_order") or _hit_order(mfe, mae))
        # gate: toxic class + zero_mfe_pred high + ev negative
        rr["v3_toxic_gate"] = bool(
            rr.get("inlet_class") == CLASS_TOXIC
            and float(rr.get("zero_mfe_pred") or 0.0) >= float(params.toxic_zero_mfe_gate)
            and float(rr.get("predicted_entry_ev_bp") or 0.0) < float(params.toxic_ev_bp)
        )
        out.append(rr)
    return apply_skip_rate_cap(out, max_rate=float(params.skip_rate_max))


def class_table(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    classes = (CLASS_PRIME, CLASS_NORMAL, CLASS_TOXIC)
    n_all = max(1, len(rows))
    out: Dict[str, Any] = {}
    for cls in classes:
        rs = [r for r in rows if r.get("inlet_class") == cls]
        n = len(rs)
        if n == 0:
            out[cls] = {
                "N": 0,
                "Share_pct": 0.0,
                "WinRate_pct": 0.0,
                "Zero_MFE_Rate_pct": 0.0,
                "P_plus5_before_minus4_pct": 0.0,
                "Avg_PnL_bp": 0.0,
                "Sum_PnL_bp": 0.0,
            }
            continue
        pnls = [float(r["realized_pnl_bp"]) for r in rs]
        wins = sum(1 for p in pnls if p > 0)
        zm = sum(1 for r in rs if r.get("zero_mfe"))
        hit5 = sum(1 for r in rs if r.get("hit_order") == "HIT_MFE_5_FIRST")
        out[cls] = {
            "N": n,
            "Share_pct": round(100.0 * n / n_all, 4),
            "WinRate_pct": round(100.0 * wins / n, 4),
            "Zero_MFE_Rate_pct": round(100.0 * zm / n, 4),
            "P_plus5_before_minus4_pct": round(100.0 * hit5 / n, 4),
            "Avg_PnL_bp": round(sum(pnls) / n, 6),
            "Sum_PnL_bp": round(sum(pnls), 6),
        }
    return out


def spearman_ic(pred: List[float], actual: List[float]) -> Tuple[float, float]:
    if len(pred) < 3:
        return float("nan"), float("nan")
    try:
        from scipy import stats

        rho, p = stats.spearmanr(pred, actual)
        if rho is None or (isinstance(rho, float) and math.isnan(rho)):
            return float("nan"), float("nan")
        return float(rho), float(p)
    except Exception:
        import numpy as np

        a = np.asarray(pred, dtype=float)
        b = np.asarray(actual, dtype=float)
        ra = a.argsort().argsort().astype(float)
        rb = b.argsort().argsort().astype(float)
        ra -= ra.mean()
        rb -= rb.mean()
        denom = float(np.sqrt((ra ** 2).sum() * (rb ** 2).sum()))
        if denom <= 0:
            return float("nan"), float("nan")
        return float((ra * rb).sum() / denom), float("nan")


def gate_cf(test: List[Dict[str, Any]]) -> Dict[str, Any]:
    baseline = sum(float(r["realized_pnl_bp"]) for r in test)
    pass_rows = [r for r in test if not r.get("v3_toxic_gate")]
    skip_rows = [r for r in test if r.get("v3_toxic_gate")]
    good = bad = 0.0
    for r in skip_rows:
        pnl = float(r["realized_pnl_bp"])
        if pnl < 0:
            good += -pnl
        elif pnl > 0:
            bad += pnl
    net = good - bad
    remaining = sum(float(r["realized_pnl_bp"]) for r in pass_rows)
    skip_rate = len(skip_rows) / max(1, len(test))
    ok_delta = net > 0
    ok_rate = skip_rate <= SKIP_RATE_MAX + 1e-12
    verdict = "V3_OOS_PASS" if (ok_delta and ok_rate) else "V3_OBSERVE_ONLY"
    return {
        "rule_id": "Rule_ENTRY_V3_TOXIC_GATE",
        "Baseline_Sum_bp": round(baseline, 6),
        "Pass_N": len(pass_rows),
        "Skip_N": len(skip_rows),
        "Skip_Rate_pct": round(100.0 * skip_rate, 4),
        "GoodSkip_bp": round(good, 6),
        "BadSkip_bp": round(bad, 6),
        "OOS_Net_Delta_bp": round(net, 6),
        "OOS_Remaining_Net_bp": round(remaining, 6),
        "verdict": verdict,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Entry EV V3 OOS backtest")
    ap.add_argument("--out", type=Path, default=OUT_REPORT)
    ap.add_argument("--params-out", type=Path, default=PARAMS_PATH)
    ap.add_argument("--train-frac", type=float, default=TRAIN_FRAC)
    args = ap.parse_args(argv)

    print(
        f"[entry_ev_v3] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    raw = load_ledger_trades()
    print(f"[entry_ev_v3] raw_trades={len(raw)}", flush=True)
    joined = asof_feature_lake(raw)
    print(f"[entry_ev_v3] with_features={len(joined)}", flush=True)

    train, test = time_split(joined, frac=float(args.train_frac))
    print(f"[entry_ev_v3] train={len(train)} test={len(test)}", flush=True)

    params = fit_params(train)
    # If OOS will be observe-only on fail, still save fitted params for SHADOW
    train_ann = annotate(train, params)
    test_ann = annotate(test, params)

    oos_by_class = class_table(test_ann)
    # IC: toxic_score vs pnl (expect negative), vs zero_mfe (expect positive)
    scores = [float(r["toxic_inlet_score"]) for r in test_ann]
    pnls = [float(r["realized_pnl_bp"]) for r in test_ann]
    zeros = [1.0 if r.get("zero_mfe") else 0.0 for r in test_ann]
    rho_pnl, p_pnl = spearman_ic(scores, pnls)
    rho_zm, p_zm = spearman_ic(scores, zeros)
    cf = gate_cf(test_ann)

    # Fail-safe: if not PASS, force gate off in saved params flag
    params_out = params
    if cf["verdict"] != "V3_OOS_PASS":
        # keep model but mark observe_only; raise toxic threshold to 1.01 → no veto
        params_out.toxic_score_threshold = 1.01
        params_out.skip_rate_max = 0.0
    save_params(params_out, args.params_out)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "n_raw": len(raw),
        "n_with_features": len(joined),
        "train_n": len(train),
        "test_n": len(test),
        "train_frac": float(args.train_frac),
        "oos_by_class": oos_by_class,
        "spearman": {
            "toxic_score_vs_pnl": {"rho": rho_pnl, "p_value": p_pnl},
            "toxic_score_vs_zero_mfe": {"rho": rho_zm, "p_value": p_zm},
        },
        "counterfactual": cf,
        "params_path": str(args.params_out.relative_to(ROOT)),
        "observe_only": cf["verdict"] != "V3_OOS_PASS",
        "feature_notes": {
            "leak_guard": "POST ASOF only; no fwd_/label_/FILL predictors",
            "path_join": "zero_mfe / hit_order from path outcomes (labels only)",
            "skip_cap": f"<={SKIP_RATE_MAX:.0%}",
            "asof_tolerance_ms": ASOF_TOL_MS,
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)

    for cls, s in oos_by_class.items():
        print(
            f"[entry_ev_v3] OOS_{cls} N={s['N']} Share%={s['Share_pct']:.2f} "
            f"WinRate%={s['WinRate_pct']:.2f} ZeroMFE%={s['Zero_MFE_Rate_pct']:.2f} "
            f"P(+5_-4)%={s['P_plus5_before_minus4_pct']:.2f} "
            f"Avg={s['Avg_PnL_bp']:+.4f} Sum={s['Sum_PnL_bp']:+.4f}",
            flush=True,
        )
    print(
        f"[entry_ev_v3] IC_pnl rho={rho_pnl if rho_pnl==rho_pnl else 'nan'} "
        f"p={p_pnl if p_pnl==p_pnl else 'nan'} | "
        f"IC_zeroMFE rho={rho_zm if rho_zm==rho_zm else 'nan'} "
        f"p={p_zm if p_zm==p_zm else 'nan'}",
        flush=True,
    )
    print(
        f"[entry_ev_v3] CF Baseline={cf['Baseline_Sum_bp']:+.4f} "
        f"Pass_N={cf['Pass_N']} Skip_N={cf['Skip_N']}({cf['Skip_Rate_pct']:.2f}%) "
        f"GoodSkip={cf['GoodSkip_bp']:+.4f} BadSkip={cf['BadSkip_bp']:+.4f} "
        f"NetDelta={cf['OOS_Net_Delta_bp']:+.4f} Remaining={cf['OOS_Remaining_Net_bp']:+.4f} "
        f"verdict={cf['verdict']}",
        flush=True,
    )
    print(f"[entry_ev_v3] saved_report={args.out} params={args.params_out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
