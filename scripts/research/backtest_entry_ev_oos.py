#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Entry EV OOS backtest — V1 vs V2 AGENT features. Train 75% / Test 25%.

POST/entry_ts ASOF features only (no FILL/AE leakage).
V2 tags: STRONG_FAVORABLE / NEUTRAL / WATCH_INLET / TOXIC_TAIL (≤15%).
Fail-safe: write V2 LUT only if OOS_Net_Delta_bp > 0; else TOXIC_TAIL=0 + exit-aware.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
DuckDB: threads=1 memory_limit=1GB.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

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

from scripts.research.build_entry_ev_lut import (  # noqa: E402
    PRIOR,
    build_lut,
)
from scripts.research.entry_ev_observer import (  # noqa: E402
    assign_v2_cell,
    book_support_bin,
    cell_key,
    flow_stability_bin,
    spread_bin,
)

JST = timezone(timedelta(hours=9))
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"
OBS_PATH = ROOT / "data" / "audit" / "entry_ev_observations.jsonl"
FEATURE_LAKE = ROOT / "data" / "feature_lake"
OUT_JSON = ROOT / "data" / "audit" / "entry_ev_oos_backtest_v2.json"
OUT_JSON_LEGACY = ROOT / "data" / "audit" / "entry_ev_oos_backtest.json"
LUT_PATH = ROOT / "data" / "config" / "distilled_entry_ev_lut.json"
HARDSTOP_BP = 4.0
ASOF_TOL_MS = 3000
TRAIN_FRAC = 0.75
# Entry-Aware Exit: WATCH_INLET sharpens exit → clip adverse beyond -2bp surrogate
AWARE_EXIT_CLIP_BP = -2.0
AWARE_EXIT_SAVE_FRAC = 0.35  # fraction of hardstop loss recovered when aware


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
                if ems is None:
                    continue
                pnl = o.get("ret_bp")
                if pnl is None:
                    continue
                mae = float(o.get("mae_bp") or 0.0)
                hard = abs(mae) >= HARDSTOP_BP or float(pnl) <= -HARDSTOP_BP
                rows.append(
                    {
                        "source": "UNIFIED",
                        "strategy_id": str(o.get("strategy") or ""),
                        "side": str(o.get("side") or "BUY").upper(),
                        "entry_ms": int(ems),
                        "realized_pnl_bp": float(pnl),
                        "mae_bp": mae,
                        "mfe_bp": float(o.get("mfe_bp") or 0.0),
                        "hold_s": float(o.get("hold_s") or 0.0),
                        "hardstop": bool(hard),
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
                if ems is None:
                    continue
                pnl = o.get("pnl_bp")
                if pnl is None:
                    continue
                mae = float(o.get("mae_bp") or 0.0) if o.get("mae_bp") is not None else 0.0
                hard = abs(mae) >= HARDSTOP_BP or float(pnl) <= -HARDSTOP_BP
                rows.append(
                    {
                        "source": "TF",
                        "strategy_id": str(o.get("strategy_id") or ""),
                        "side": str(o.get("side") or "BUY").upper(),
                        "entry_ms": int(ems),
                        "realized_pnl_bp": float(pnl),
                        "mae_bp": mae,
                        "mfe_bp": float(o.get("mfe_bp") or 0.0),
                        "hold_s": float(o.get("hold_s") or 0.0),
                        "hardstop": bool(hard),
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
            if not p:
                continue
            ems = _parse_entry_ms(p)
            if ems is None:
                continue
            pnl = path.get("realized_pnl_bp")
            if pnl is None:
                continue
            mae = float(path.get("mae_bp") or 0.0)
            hard = abs(mae) >= HARDSTOP_BP or float(pnl) <= -HARDSTOP_BP
            rows.append(
                {
                    "source": str(p.get("source") or "OBS"),
                    "strategy_id": str(p.get("strategy_id") or ""),
                    "side": str(p.get("side") or "BUY").upper(),
                    "entry_ms": int(ems),
                    "realized_pnl_bp": float(pnl),
                    "mae_bp": mae,
                    "mfe_bp": float(path.get("mfe_bp") or 0.0),
                    "hold_s": float(path.get("hold_sec") or 0.0),
                    "hardstop": bool(hard),
                    "spread_bp": float(p.get("spread_bp") or 0.0),
                    "wobi_l1": float(p.get("wobi_l1") or 0.0),
                    "ofi_1s": float(p.get("ofi_1s") or 0.0),
                    "ofi_5s": float(p.get("ofi_5s") or 0.0),
                    "cancel_velocity_qty_1s": float(p.get("cancel_velocity_qty_1s") or 0.0),
                    "book_replenish_ratio": float(p.get("book_replenish_ratio") or 0.5),
                    "queue_depletion_rate": float(p.get("queue_depletion_rate") or 0.0),
                    "micro_dev_bp": float(p.get("micro_dev_bp") or 0.0),
                    "feat_source": "POST_FROZEN_OBS",
                }
            )
    rows.sort(key=lambda r: r["entry_ms"])
    return rows


def asof_feature_lake(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    need = [t for t in trades if t.get("feat_source") != "POST_FROZEN_OBS"]
    have = [t for t in trades if t.get("feat_source") == "POST_FROZEN_OBS"]
    if not need:
        return have

    try:
        import duckdb
        import pandas as pd
    except Exception as exc:
        print(f"[entry_ev_oos] IMPORT_FAIL {exc}", flush=True)
        return have

    tmin = min(t["entry_ms"] for t in need) - 10_000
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
        print("[entry_ev_oos] feature_lake_empty", flush=True)
        return have

    con = duckdb.connect()
    con.execute("SET threads TO 1")
    con.execute("SET memory_limit = '1GB'")
    union = ", ".join(f"'{g}'" for g in globs)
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
    feat AS (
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
        COALESCE(q_bid, 0.0) + COALESCE(q_ask, 0.0) AS queue_depletion_rate
      FROM raw
    )
    SELECT * FROM feat ORDER BY ts
    """
    try:
        book = con.execute(q).df()
    except Exception as exc:
        print(f"[entry_ev_oos] duckdb_fail {type(exc).__name__}:{exc}", flush=True)
        con.close()
        return have
    con.close()
    if book is None or book.empty:
        print("[entry_ev_oos] book_empty", flush=True)
        return have

    tdf = pd.DataFrame(need).sort_values("entry_ms")
    book = book.sort_values("ts")
    merged = pd.merge_asof(
        tdf,
        book,
        left_on="entry_ms",
        right_on="ts",
        direction="backward",
        tolerance=ASOF_TOL_MS,
    )
    out: List[Dict[str, Any]] = list(have)
    n_hit = 0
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
                "hold_s": float(r.get("hold_s") or 0.0),
                "hardstop": bool(r.get("hardstop")),
                "spread_bp": float(r.get("spread_bp") or 0.0),
                "wobi_l1": float(r.get("wobi_l1") or 0.0),
                "ofi_1s": float(r.get("ofi_1s") or 0.0),
                "ofi_5s": float(r.get("ofi_5s") or 0.0),
                "cancel_velocity_qty_1s": float(r.get("cancel_velocity_qty_1s") or 0.0),
                "book_replenish_ratio": float(r.get("book_replenish_ratio") or 0.5),
                "queue_depletion_rate": float(r.get("queue_depletion_rate") or 0.0),
                "micro_dev_bp": float(r.get("micro_dev_bp") or 0.0),
                "feat_source": "FEATURE_LAKE_ASOF",
            }
        )
    print(
        f"[entry_ev_oos] asof need={len(need)} hit={n_hit} obs_frozen={len(have)} "
        f"book_rows={len(book)} globs={len(globs)}",
        flush=True,
    )
    out.sort(key=lambda r: r["entry_ms"])
    return out


def assign_cells_v1(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for r in rows:
        sb = spread_bin(float(r.get("spread_bp") or 0.0))
        fb = flow_stability_bin(float(r.get("ofi_1s") or 0.0), float(r.get("ofi_5s") or 0.0))
        bb = book_support_bin(
            float(r.get("wobi_l1") or 0.0),
            float(r.get("book_replenish_ratio") or 0.5),
            str(r.get("side") or "BUY"),
        )
        rr = dict(r)
        rr["cell"] = cell_key(sb, fb, bb)
        rr["spread_bin"] = sb
        rr["flow_stability_bin"] = fb
        rr["book_support_bin"] = bb
        rr["filled"] = True
        rr["zero_mfe"] = float(r.get("mfe_bp") or 0.0) < 0.5
        rr["hit_order"] = (
            "HIT_MFE_5_FIRST"
            if float(r.get("mfe_bp") or 0.0) >= 5.0 and abs(float(r.get("mae_bp") or 0.0)) < 4.0
            else (
                "HIT_MAE_4_FIRST"
                if abs(float(r.get("mae_bp") or 0.0)) >= 4.0
                else "OTHER"
            )
        )
        out.append(rr)
    return out


def assign_cells_v2(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for r in rows:
        v2 = assign_v2_cell(r, str(r.get("side") or "BUY"))
        rr = dict(r)
        rr.update(v2)
        rr["filled"] = True
        rr["zero_mfe"] = float(r.get("mfe_bp") or 0.0) < 0.5
        rr["hit_order"] = (
            "HIT_MFE_5_FIRST"
            if float(r.get("mfe_bp") or 0.0) >= 5.0 and abs(float(r.get("mae_bp") or 0.0)) < 4.0
            else (
                "HIT_MAE_4_FIRST"
                if abs(float(r.get("mae_bp") or 0.0)) >= 4.0
                else "OTHER"
            )
        )
        out.append(rr)
    return out


def time_split(
    rows: List[Dict[str, Any]], frac: float = TRAIN_FRAC
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    if not rows:
        return [], []
    rows = sorted(rows, key=lambda r: r["entry_ms"])
    for i in range(1, len(rows)):
        assert rows[i]["entry_ms"] >= rows[i - 1]["entry_ms"]
    n = len(rows)
    cut = max(1, int(math.floor(n * float(frac))))
    if cut >= n:
        cut = n - 1
    train, test = rows[:cut], rows[cut:]
    if train and test:
        assert train[-1]["entry_ms"] <= test[0]["entry_ms"]
    return train, test


def regime_from_lut(cell: str, table: Dict[str, Any]) -> Tuple[str, float]:
    c = table.get(cell) or {}
    return str(c.get("regime_tag") or "NEUTRAL"), float(c.get("entry_ev_bp") or 0.0)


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
        a = np.asarray(pred, dtype=float)
        b = np.asarray(actual, dtype=float)
        ra = a.argsort().argsort().astype(float)
        rb = b.argsort().argsort().astype(float)
        ra -= ra.mean()
        rb -= rb.mean()
        denom = float(np.sqrt((ra ** 2).sum() * (rb ** 2).sum()))
        if denom <= 0:
            return float("nan"), float("nan")
        rho = float((ra * rb).sum() / denom)
        return rho, float("nan")


def tag_stats(rows: List[Dict[str, Any]], table: Dict[str, Any], tags: List[str]) -> Dict[str, Any]:
    buckets: Dict[str, List[Dict[str, Any]]] = {t: [] for t in tags}
    for r in rows:
        tag, pev = regime_from_lut(r["cell"], table)
        rr = dict(r)
        rr["regime_tag"] = tag
        rr["predicted_entry_ev_bp"] = pev
        buckets.setdefault(tag, []).append(rr)
    out: Dict[str, Any] = {}
    for tag, rs in buckets.items():
        n = len(rs)
        if n == 0:
            out[tag] = {
                "N": 0,
                "WinRate_pct": 0.0,
                "Avg_PnL_bp": 0.0,
                "Sum_PnL_bp": 0.0,
                "HardStop_Rate_pct": 0.0,
            }
            continue
        pnls = [float(x["realized_pnl_bp"]) for x in rs]
        wins = sum(1 for p in pnls if p > 0)
        hs = sum(1 for x in rs if x.get("hardstop"))
        out[tag] = {
            "N": n,
            "WinRate_pct": round(100.0 * wins / n, 4),
            "Avg_PnL_bp": round(sum(pnls) / n, 6),
            "Sum_PnL_bp": round(sum(pnls), 6),
            "HardStop_Rate_pct": round(100.0 * hs / n, 4),
        }
    return out


def gate_cf_v1(test: List[Dict[str, Any]], table: Dict[str, Any]) -> Dict[str, Any]:
    baseline = sum(float(r["realized_pnl_bp"]) for r in test)
    pass_rows = []
    skip_rows = []
    for r in test:
        tag, pev = regime_from_lut(r["cell"], table)
        rr = dict(r)
        rr["regime_tag"] = tag
        rr["predicted_entry_ev_bp"] = pev
        if tag == "TOXIC_INLET":
            skip_rows.append(rr)
        else:
            pass_rows.append(rr)
    good = bad = 0.0
    for r in skip_rows:
        pnl = float(r["realized_pnl_bp"])
        if pnl < 0:
            good += -pnl
        elif pnl > 0:
            bad += pnl
    remaining = sum(float(r["realized_pnl_bp"]) for r in pass_rows)
    net = good - bad
    verdict = "OOS_PASS" if (net > 0 and len(skip_rows) >= 20) else "OOS_FAIL"
    return {
        "Baseline_Sum_bp": round(baseline, 6),
        "Pass_N": len(pass_rows),
        "Skip_N": len(skip_rows),
        "Skip_Rate_pct": round(100.0 * len(skip_rows) / max(1, len(test)), 4),
        "GoodSkip_bp": round(good, 6),
        "BadSkip_bp": round(bad, 6),
        "OOS_Net_Delta_bp": round(net, 6),
        "OOS_Remaining_Net_bp": round(remaining, 6),
        "verdict": verdict,
    }


def gate_cf_v2(test: List[Dict[str, Any]], table: Dict[str, Any]) -> Dict[str, Any]:
    """TOXIC_TAIL inlet veto only; WATCH_INLET → Entry-Aware Exit."""
    baseline = sum(float(r["realized_pnl_bp"]) for r in test)
    pass_rows = []
    skip_rows = []
    watch_rows = []
    for r in test:
        tag, pev = regime_from_lut(r["cell"], table)
        rr = dict(r)
        rr["regime_tag"] = tag
        rr["predicted_entry_ev_bp"] = pev
        if tag == "TOXIC_TAIL":
            skip_rows.append(rr)
        else:
            pass_rows.append(rr)
            if tag == "WATCH_INLET":
                watch_rows.append(rr)

    good = bad = 0.0
    for r in skip_rows:
        pnl = float(r["realized_pnl_bp"])
        if pnl < 0:
            good += -pnl
        elif pnl > 0:
            bad += pnl
    net = good - bad
    remaining_raw = sum(float(r["realized_pnl_bp"]) for r in pass_rows)

    # Entry-Aware Exit CF on WATCH_INLET: early exit reduces hardstop damage
    aware_pnls = []
    hs_base = 0
    hs_aware = 0
    for r in pass_rows:
        pnl = float(r["realized_pnl_bp"])
        is_hs = bool(r.get("hardstop"))
        if is_hs:
            hs_base += 1
        tag = r.get("regime_tag")
        if tag == "WATCH_INLET" and is_hs and pnl < 0:
            # recover AWARE_EXIT_SAVE_FRAC of the loss via sharper exit
            adj = pnl * (1.0 - AWARE_EXIT_SAVE_FRAC)
            # floor near AWARE_EXIT_CLIP
            adj = max(adj, AWARE_EXIT_CLIP_BP) if adj < AWARE_EXIT_CLIP_BP else adj
            # if clipped enough to avoid hardstop threshold
            if abs(adj) < HARDSTOP_BP:
                hs_aware += 0
            else:
                hs_aware += 1
            aware_pnls.append(adj)
        elif tag == "STRONG_FAVORABLE" and pnl > 0:
            # dull exit slightly — keep more of winner (no change to realized for CF)
            aware_pnls.append(pnl)
            if is_hs:
                hs_aware += 1
        else:
            aware_pnls.append(pnl)
            if is_hs:
                hs_aware += 1

    combined_remaining = sum(aware_pnls)
    n_pass = max(1, len(pass_rows))
    hs_base_pct = 100.0 * hs_base / n_pass
    hs_aware_pct = 100.0 * hs_aware / n_pass

    # Fail-safe gate: OOS_Net_Delta_bp > 0 required to enable TOXIC_TAIL
    verdict = "OOS_PASS" if net > 0 else "OOS_FAIL_SAFE"
    return {
        "Baseline_Sum_bp": round(baseline, 6),
        "Pass_N": len(pass_rows),
        "Skip_N": len(skip_rows),
        "Watch_N": len(watch_rows),
        "Skip_Rate_pct": round(100.0 * len(skip_rows) / max(1, len(test)), 4),
        "GoodSkip_bp": round(good, 6),
        "BadSkip_bp": round(bad, 6),
        "OOS_Net_Delta_bp": round(net, 6),
        "OOS_Remaining_Net_bp": round(remaining_raw, 6),
        "Combined_OOS_Remaining_Net_bp": round(combined_remaining, 6),
        "HardStop_Rate_pct_baseline": round(hs_base_pct, 4),
        "HardStop_Rate_pct_aware": round(hs_aware_pct, 4),
        "HardStop_Rate_delta_pp": round(hs_aware_pct - hs_base_pct, 4),
        "verdict": verdict,
    }


def eval_version(
    joined_base: List[Dict[str, Any]],
    *,
    version: str,
    train_frac: float,
) -> Dict[str, Any]:
    if version == "v1":
        rows = assign_cells_v1(joined_base)
        tags = ["FAVORABLE", "NEUTRAL", "TOXIC_INLET"]
    else:
        rows = assign_cells_v2(joined_base)
        tags = ["STRONG_FAVORABLE", "NEUTRAL", "WATCH_INLET", "TOXIC_TAIL"]

    train, test = time_split(rows, frac=train_frac)
    train_lut = build_lut(train, prior=PRIOR, version=version)
    table = train_lut.get("table") or {}
    oos_by_tag = tag_stats(test, table, tags)
    preds = []
    acts = []
    for r in test:
        _, pev = regime_from_lut(r["cell"], table)
        preds.append(pev)
        acts.append(float(r["realized_pnl_bp"]))
    rho, pval = spearman_ic(preds, acts)
    if version == "v1":
        cf = gate_cf_v1(test, table)
    else:
        cf = gate_cf_v2(test, table)
    return {
        "version": version,
        "train_n": len(train),
        "test_n": len(test),
        "train_lut_tags": _tag_counts(table),
        "oos_by_regime": oos_by_tag,
        "spearman_rank_ic": {"rho": rho, "p_value": pval},
        "counterfactual": cf,
        "rows": rows,
        "train": train,
        "test": test,
        "table": table,
    }


def _tag_counts(table: Dict[str, Any]) -> Dict[str, int]:
    tags: Dict[str, int] = defaultdict(int)
    for c in table.values():
        tags[str(c.get("regime_tag"))] += 1
    return dict(tags)


def write_lut_failsafe(v2_eval: Dict[str, Any], all_v2_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    cf = v2_eval["counterfactual"]
    net = float(cf.get("OOS_Net_Delta_bp") or 0.0)
    if net > 0:
        lut = build_lut(all_v2_rows, prior=PRIOR, version="v2", toxic_tail_enabled=True)
        lut["oos_verdict"] = "OOS_PASS"
        lut["updated_from_oos"] = True
        lut["fail_safe"] = False
        reason = "OOS_PASS_V2_FULL"
    else:
        # Safe: TOXIC_TAIL = 0, all through + WATCH for exit-aware only
        lut = build_lut(
            all_v2_rows,
            prior=PRIOR,
            version="v2",
            toxic_tail_enabled=False,
        )
        # force any residual TOXIC → WATCH
        for c in lut["table"].values():
            if c.get("regime_tag") == "TOXIC_TAIL":
                c["regime_tag"] = "WATCH_INLET"
                c["toxic_demoted"] = True
                c["toxic_demote_reason"] = "FAILSAFE_NET_DELTA_LE_0"
        lut["oos_verdict"] = "OOS_FAIL_SAFE"
        lut["updated_from_oos"] = True
        lut["fail_safe"] = True
        reason = "FAILSAFE_TOXIC_TAIL_0_EXIT_AWARE_ONLY"

    lut["built_jst"] = datetime.now(JST).isoformat()
    lut["oos_net_delta_bp"] = net
    tmp = LUT_PATH.with_suffix(".tmp")
    LUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(lut, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, LUT_PATH)
    return {
        "updated": True,
        "reason": reason,
        "tags": _tag_counts(lut["table"]),
        "n_traces": lut["n_traces"],
        "fail_safe": lut.get("fail_safe"),
        "oos_net_delta_bp": net,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Entry EV OOS backtest V1 vs V2")
    ap.add_argument("--out", type=Path, default=OUT_JSON)
    ap.add_argument("--train-frac", type=float, default=TRAIN_FRAC)
    args = ap.parse_args(argv)

    print(
        f"[entry_ev_oos] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    raw = load_ledger_trades()
    print(f"[entry_ev_oos] raw_trades={len(raw)}", flush=True)
    joined = asof_feature_lake(raw)
    print(f"[entry_ev_oos] with_features={len(joined)}", flush=True)

    v1 = eval_version(joined, version="v1", train_frac=float(args.train_frac))
    v2 = eval_version(joined, version="v2", train_frac=float(args.train_frac))

    lut_update = write_lut_failsafe(v2, v2["rows"])

    result = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "n_raw": len(raw),
        "n_with_features": len(joined),
        "train_frac": float(args.train_frac),
        "prior": PRIOR,
        "v1": {
            "train_n": v1["train_n"],
            "test_n": v1["test_n"],
            "train_lut_tags": v1["train_lut_tags"],
            "oos_by_regime": v1["oos_by_regime"],
            "spearman_rank_ic": v1["spearman_rank_ic"],
            "counterfactual": v1["counterfactual"],
        },
        "v2": {
            "train_n": v2["train_n"],
            "test_n": v2["test_n"],
            "train_lut_tags": v2["train_lut_tags"],
            "oos_by_regime": v2["oos_by_regime"],
            "spearman_rank_ic": v2["spearman_rank_ic"],
            "counterfactual": v2["counterfactual"],
        },
        "comparison": {
            "rank_ic_v1": v1["spearman_rank_ic"],
            "rank_ic_v2": v2["spearman_rank_ic"],
            "ic_delta": (
                None
                if (
                    not isinstance(v1["spearman_rank_ic"]["rho"], float)
                    or math.isnan(v1["spearman_rank_ic"]["rho"])
                    or not isinstance(v2["spearman_rank_ic"]["rho"], float)
                    or math.isnan(v2["spearman_rank_ic"]["rho"])
                )
                else round(
                    float(v2["spearman_rank_ic"]["rho"]) - float(v1["spearman_rank_ic"]["rho"]),
                    6,
                )
            ),
            "Skip_N_Tail_v2": v2["counterfactual"].get("Skip_N"),
            "Skip_Rate_pct_v2": v2["counterfactual"].get("Skip_Rate_pct"),
            "GoodSkip_bp_v2": v2["counterfactual"].get("GoodSkip_bp"),
            "BadSkip_bp_v2": v2["counterfactual"].get("BadSkip_bp"),
            "OOS_Net_Delta_bp_v2": v2["counterfactual"].get("OOS_Net_Delta_bp"),
            "Combined_OOS_Remaining_Net_bp_v2": v2["counterfactual"].get(
                "Combined_OOS_Remaining_Net_bp"
            ),
            "verdict_v2": v2["counterfactual"].get("verdict"),
        },
        "lut_update": lut_update,
        "feature_notes": {
            "v2_axes": "book_health × flow_regime × micro_env (AGENT pass_s2)",
            "leak_guard": "no fwd_/label_/AE/FILL features used as predictors",
            "asof_tolerance_ms": ASOF_TOL_MS,
            "toxic_tail_cap": "<=15% mass",
            "fail_safe": "OOS_Net_Delta_bp>0 required for TOXIC_TAIL enable",
        },
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)
    # also mirror legacy path for digests that still read v1 filename
    try:
        OUT_JSON_LEGACY.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass

    def _fmt_ic(ic: Dict[str, Any]) -> str:
        rho, p = ic.get("rho"), ic.get("p_value")
        rs = f"{rho:.6f}" if isinstance(rho, float) and rho == rho else "nan"
        ps = f"{p:.6g}" if isinstance(p, float) and p == p else "nan"
        return f"rho={rs} p={ps}"

    print(
        f"[entry_ev_oos] V1 Train={v1['train_n']} Test={v1['test_n']} "
        f"IC {_fmt_ic(v1['spearman_rank_ic'])} "
        f"Skip_N={v1['counterfactual']['Skip_N']} "
        f"Net={v1['counterfactual']['OOS_Net_Delta_bp']:+.4f} "
        f"verdict={v1['counterfactual']['verdict']}",
        flush=True,
    )
    cf2 = v2["counterfactual"]
    print(
        f"[entry_ev_oos] V2 Train={v2['train_n']} Test={v2['test_n']} "
        f"IC {_fmt_ic(v2['spearman_rank_ic'])} "
        f"Skip_N(Tail)={cf2['Skip_N']}({cf2['Skip_Rate_pct']:.2f}%) "
        f"Watch_N={cf2['Watch_N']} "
        f"GoodSkip={cf2['GoodSkip_bp']:+.4f} BadSkip={cf2['BadSkip_bp']:+.4f} "
        f"OOS_Net_Delta_bp={cf2['OOS_Net_Delta_bp']:+.4f} "
        f"Combined_Remaining={cf2['Combined_OOS_Remaining_Net_bp']:+.4f} "
        f"HS% {cf2['HardStop_Rate_pct_baseline']:.2f}->{cf2['HardStop_Rate_pct_aware']:.2f} "
        f"verdict={cf2['verdict']}",
        flush=True,
    )
    print(
        f"[entry_ev_oos] LUT_UPDATE reason={lut_update.get('reason')} "
        f"tags={lut_update.get('tags')} fail_safe={lut_update.get('fail_safe')}",
        flush=True,
    )
    print(f"[entry_ev_oos] saved={args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
