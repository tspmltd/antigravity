#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Calibrate PositionEV LUT + OOS 3-exit CF. Train 75% / Test 25%.

POST/entry ASOF features + mid path from feature_lake (causal lags only).
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
DuckDB threads=1 memory_limit=1GB.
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

from scripts.research.position_ev_evaluator import (  # noqa: E402
    ACTION_FLATTEN_HARD,
    ACTION_FLATTEN_SOFT,
    ACTION_HOLD,
    EXIT_PROF_TF_REVERSAL,
    EXIT_PROF_TF_TREND,
    EXIT_PROF_UNIFIED_MM,
    HARDSTOP_BP,
    PRIOR,
    LiveFeatures,
    PROFILE_FN,
    align_bin,
    cell_key,
    dd_bin,
    flatten_px,
    hold_bin,
    infer_group,
    pnl_at_px,
    state_vector,
    unreal_bin,
)

JST = timezone(timedelta(hours=9))
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"
FEATURE_LAKE = ROOT / "data" / "feature_lake"
OUT_LUT = ROOT / "data" / "config" / "position_ev_3exits_lut.json"
OUT_OOS = ROOT / "data" / "audit" / "position_ev_3exits_oos.json"
TRAIN_FRAC = 0.75
ASOF_TOL_MS = 3000
PATH_STEP_S = 5.0  # sample every 5s along hold
MAX_PATH_POINTS = 40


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


def load_trades() -> List[Dict[str, Any]]:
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
                hold = float(o.get("hold_s") or 0.0)
                pnl = float(o["ret_bp"])
                mae = float(o.get("mae_bp") or 0.0)
                mfe = float(o.get("mfe_bp") or 0.0)
                rows.append(
                    {
                        "source": "UNIFIED",
                        "strategy_id": str(o.get("strategy") or ""),
                        "side": str(o.get("side") or "BUY").upper(),
                        "entry_ms": int(ems),
                        "hold_s": hold,
                        "realized_pnl_bp": pnl,
                        "mfe_bp": mfe,
                        "mae_bp": -abs(mae) if mae > 0 else mae,
                        "hardstop": abs(mae) >= HARDSTOP_BP or pnl <= -HARDSTOP_BP,
                        "group": infer_group("UNIFIED", str(o.get("strategy") or "")),
                        "entry_px": float(o.get("entry_price") or o.get("entry_px") or 0.0),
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
                hold = float(o.get("hold_s") or 0.0)
                pnl = float(o["pnl_bp"])
                mae = float(o.get("mae_bp") or 0.0) if o.get("mae_bp") is not None else 0.0
                mfe = float(o.get("mfe_bp") or 0.0)
                sid = str(o.get("strategy_id") or "")
                rows.append(
                    {
                        "source": "TF",
                        "strategy_id": sid,
                        "side": str(o.get("side") or "BUY").upper(),
                        "entry_ms": int(ems),
                        "hold_s": hold,
                        "realized_pnl_bp": pnl,
                        "mfe_bp": mfe,
                        "mae_bp": mae if mae <= 0 else -abs(mae),
                        "hardstop": abs(mae) >= HARDSTOP_BP or pnl <= -HARDSTOP_BP,
                        "group": infer_group("TF", sid),
                        "entry_px": float(o.get("entry_px") or o.get("entry_price") or 0.0),
                    }
                )
    rows.sort(key=lambda r: r["entry_ms"])
    return rows


def load_mid_book(tmin: int, tmax: int, days: List[str]) -> Any:
    import duckdb

    globs = []
    for d in days:
        p = FEATURE_LAKE / f"date={d}"
        if p.exists():
            globs.append(str(p / "hour=*.parquet"))
    if not globs:
        return None
    con = duckdb.connect()
    con.execute("SET threads TO 1")
    con.execute("SET memory_limit = '1GB'")
    union = ", ".join(f"'{g}'" for g in globs)
    q = f"""
    WITH raw AS (
      SELECT
        CAST(timestamp AS BIGINT) AS ts,
        CAST(mid AS DOUBLE) AS mid,
        CAST(bb AS DOUBLE) AS bb,
        CAST(ba AS DOUBLE) AS ba,
        CAST(spread_bp AS DOUBLE) AS spread_bp,
        CAST(bb_sz AS DOUBLE) AS bb_sz,
        CAST(ba_sz AS DOUBLE) AS ba_sz,
        CAST(l1_ratio AS DOUBLE) AS l1_ratio,
        CAST(micro_dev AS DOUBLE) AS micro_dev,
        CAST(micro_dev_delta_rate AS DOUBLE) AS micro_dev_delta_rate,
        CAST(cancel_velocity_qty_1s AS DOUBLE) AS cancel_velocity_qty_1s,
        CAST(book_replenish_ratio AS DOUBLE) AS book_replenish_ratio
      FROM read_parquet([{union}], union_by_name=true)
      WHERE CAST(timestamp AS BIGINT) >= {tmin} AND CAST(timestamp AS BIGINT) <= {tmax}
    ),
    feat AS (
      SELECT
        ts, mid, bb, ba, spread_bp,
        COALESCE((bb_sz-ba_sz)/NULLIF(bb_sz+ba_sz,0), (2.0*l1_ratio)-1.0, 0.0) AS wobi_l1,
        COALESCE(micro_dev_delta_rate, 0.0) AS ofi_1s,
        COALESCE(cancel_velocity_qty_1s, 0.0) AS cancel_velocity_qty_1s,
        COALESCE(book_replenish_ratio, 0.5) AS book_replenish_ratio,
        lag(bb_sz,1) OVER (ORDER BY ts) AS bb_lag,
        lag(ba_sz,1) OVER (ORDER BY ts) AS ba_lag,
        bb_sz, ba_sz
      FROM raw
    )
    SELECT
      ts, mid, bb, ba, spread_bp, wobi_l1, ofi_1s, cancel_velocity_qty_1s, book_replenish_ratio,
      CASE WHEN bb_lag IS NOT NULL AND bb_lag>1e-9 THEN (bb_sz/bb_lag)-1.0 ELSE 0.0 END AS bid_depth_decay_1s,
      CASE WHEN ba_lag IS NOT NULL AND ba_lag>1e-9 THEN (ba_sz/ba_lag)-1.0 ELSE 0.0 END AS ask_depth_decay_1s
    FROM feat ORDER BY ts
    """
    try:
        df = con.execute(q).df()
    except Exception as exc:
        print(f"[pos_ev_cal] duckdb_fail {type(exc).__name__}:{exc}", flush=True)
        con.close()
        return None
    con.close()
    return df


def build_paths(trades: List[Dict[str, Any]], book: Any) -> List[Dict[str, Any]]:
    """Attach sampled mid path + live features along each hold (backward ASOF)."""
    if book is None or getattr(book, "empty", True):
        return []
    import pandas as pd
    import numpy as np

    book = book.sort_values("ts")
    ts_arr = book["ts"].to_numpy(dtype=np.int64)
    out: List[Dict[str, Any]] = []
    for tr in trades:
        entry_ms = int(tr["entry_ms"])
        hold_s = max(1.0, float(tr.get("hold_s") or 1.0))
        exit_ms = entry_ms + int(hold_s * 1000.0)
        # sample times
        n_pts = min(MAX_PATH_POINTS, max(2, int(hold_s / PATH_STEP_S) + 1))
        samples = []
        for i in range(n_pts):
            frac = i / (n_pts - 1)
            t_ms = int(entry_ms + frac * (exit_ms - entry_ms))
            # backward asof index
            idx = int(np.searchsorted(ts_arr, t_ms, side="right") - 1)
            if idx < 0:
                continue
            if t_ms - int(ts_arr[idx]) > ASOF_TOL_MS and i > 0:
                # allow entry looser
                if t_ms - int(ts_arr[idx]) > 10_000:
                    continue
            row = book.iloc[idx]
            mid = float(row["mid"] or 0.0)
            if mid <= 0:
                continue
            entry_px = float(tr.get("entry_px") or 0.0)
            if entry_px <= 0:
                entry_px = mid  # fallback
            hold_sec = max(0.0, (t_ms - entry_ms) / 1000.0)
            unreal = pnl_at_px(tr["side"], entry_px, mid)
            live = LiveFeatures(
                ofi_1s=float(row.get("ofi_1s") or 0.0),
                wobi_l1=float(row.get("wobi_l1") or 0.0),
                cancel_velocity_qty_1s=float(row.get("cancel_velocity_qty_1s") or 0.0),
                book_replenish_ratio=float(row.get("book_replenish_ratio") or 0.5),
                bid_depth_decay_1s=float(row.get("bid_depth_decay_1s") or 0.0),
                ask_depth_decay_1s=float(row.get("ask_depth_decay_1s") or 0.0),
                spread_bp=float(row.get("spread_bp") or 0.0),
                mid=mid,
                bb=float(row.get("bb") or mid),
                ba=float(row.get("ba") or mid),
            )
            samples.append(
                {
                    "t_ms": t_ms,
                    "hold_sec": hold_sec,
                    "mid": mid,
                    "unreal": unreal,
                    "live": live,
                    "entry_px": entry_px,
                }
            )
        if len(samples) < 2:
            continue
        # path mfe/mae running
        mfe = mae = samples[0]["unreal"]
        for s in samples:
            mfe = max(mfe, s["unreal"])
            mae = min(mae, s["unreal"])
            s["mfe"] = mfe
            s["mae"] = mae
        tr2 = dict(tr)
        tr2["entry_px"] = samples[0]["entry_px"]
        tr2["path"] = samples
        out.append(tr2)
    return out


def fit_lut(train_paths: List[Dict[str, Any]]) -> Dict[str, Any]:
    """For each state cell, estimate E[final_pnl - unreal_now] and P(hardstop|state)."""
    buckets: Dict[str, List[Tuple[float, int]]] = defaultdict(list)
    for tr in train_paths:
        final = float(tr["realized_pnl_bp"])
        hs = 1 if tr.get("hardstop") else 0
        for s in tr["path"]:
            st = state_vector(
                side=tr["side"],
                hold_sec=s["hold_sec"],
                unrealized_pnl_bp=s["unreal"],
                mfe_bp=s["mfe"],
                mae_bp=s["mae"],
                live=s["live"],
            )
            ck = cell_key(st["hold_bin"], st["unreal_bin"], st["dd_bin"], st["align_bin"])
            cont = final - float(s["unreal"])
            buckets[ck].append((cont, hs))

    table: Dict[str, Any] = {}
    for ck, rows in buckets.items():
        n = len(rows)
        cont_sum = sum(c for c, _ in rows)
        hs_sum = sum(h for _, h in rows)
        # Bayes shrink toward 0 / 0.2
        cont_ev = (cont_sum + 0.0 * PRIOR) / (n + PRIOR)
        p_hs = (hs_sum + PRIOR * 0.2) / (n + PRIOR)
        parts = [int(x) for x in ck.split(":")]
        table[ck] = {
            "hold_bin": parts[0],
            "unreal_bin": parts[1],
            "dd_bin": parts[2],
            "align_bin": parts[3],
            "n": n,
            "cont_ev_bp": round(float(cont_ev), 6),
            "p_hardstop": round(float(p_hs), 6),
        }
    # ensure grid presence (sparse OK; lookup has heuristic fallback)
    return {
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "built_jst": datetime.now(JST).isoformat(),
        "prior": PRIOR,
        "n_train_trades": len(train_paths),
        "n_cells": len(table),
        "table": table,
    }


def simulate_profile(
    paths: List[Dict[str, Any]], lut: Dict[str, Any], profile: str
) -> Dict[str, Any]:
    fn = PROFILE_FN[profile]
    baseline = sum(float(t["realized_pnl_bp"]) for t in paths)
    trig = 0
    good = bad = 0.0
    hs_before = sum(1 for t in paths if t.get("hardstop"))
    hs_after = 0
    remaining = 0.0
    for tr in paths:
        final = float(tr["realized_pnl_bp"])
        fired = None
        for s in tr["path"]:
            st = state_vector(
                side=tr["side"],
                hold_sec=s["hold_sec"],
                unrealized_pnl_bp=s["unreal"],
                mfe_bp=s["mfe"],
                mae_bp=s["mae"],
                live=s["live"],
            )
            ck = cell_key(st["hold_bin"], st["unreal_bin"], st["dd_bin"], st["align_bin"])
            cell = (lut.get("table") or {}).get(ck) or {}
            cont = float(cell.get("cont_ev_bp") or 0.0)
            p_hs = float(cell.get("p_hardstop") or 0.2)
            if not cell:
                cont = -0.15 * st["drawdown_from_mfe_bp"] + 0.10 * st["live_ofi_align"] * 10.0
                if st["wall_collapsed"]:
                    cont -= 1.5
                    p_hs = min(0.95, p_hs + 0.25)
            act = fn(st, cont, p_hs)
            if act != ACTION_HOLD:
                live = s["live"]
                px = flatten_px(tr["side"], live.bb, live.ba, act)
                early = pnl_at_px(tr["side"], s["entry_px"], px)
                fired = {"early": early, "hold": s["hold_sec"], "action": act}
                break
        if fired is None:
            remaining += final
            if tr.get("hardstop"):
                hs_after += 1
            continue
        trig += 1
        early = float(fired["early"])
        remaining += early
        if final < early:
            good += early - final
        elif final > early:
            bad += final - early
        # hardstop avoided if early exit before would-be hardstop and early > -HARDSTOP
        if tr.get("hardstop") and early > -HARDSTOP_BP:
            pass  # avoided
        elif early <= -HARDSTOP_BP:
            hs_after += 1
        elif tr.get("hardstop"):
            hs_after += 1  # still count if early also hardstop-ish — already handled
        # if not baseline hardstop, after only if early is hardstop
        if not tr.get("hardstop") and early <= -HARDSTOP_BP:
            hs_after += 1

    n = max(1, len(paths))
    net = good - bad
    return {
        "profile": profile,
        "Trades_N": len(paths),
        "Trig_N": trig,
        "Baseline_Sum_bp": round(baseline, 6),
        "GoodExit_bp": round(good, 6),
        "BadExit_bp": round(bad, 6),
        "OOS_Net_Delta_bp": round(net, 6),
        "OOS_Remaining_Net_bp": round(remaining, 6),
        "HardStop_Before_pct": round(100.0 * hs_before / n, 4),
        "HardStop_After_pct": round(100.0 * hs_after / n, 4),
    }


def time_split(rows: List[Dict[str, Any]], frac: float = TRAIN_FRAC):
    rows = sorted(rows, key=lambda r: r["entry_ms"])
    if len(rows) < 2:
        return rows, []
    cut = max(1, int(math.floor(len(rows) * frac)))
    if cut >= len(rows):
        cut = len(rows) - 1
    return rows[:cut], rows[cut:]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Calibrate PositionEV 3-exit LUT + OOS")
    ap.add_argument("--lut-out", type=Path, default=OUT_LUT)
    ap.add_argument("--oos-out", type=Path, default=OUT_OOS)
    ap.add_argument("--train-frac", type=float, default=TRAIN_FRAC)
    args = ap.parse_args(argv)

    print(
        f"[pos_ev_cal] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    trades = load_trades()
    print(f"[pos_ev_cal] trades={len(trades)}", flush=True)
    if len(trades) < 4:
        print("[pos_ev_cal] insufficient trades", flush=True)
        return 1

    tmin = min(t["entry_ms"] for t in trades) - 10_000
    tmax = max(t["entry_ms"] + int(max(1.0, t.get("hold_s") or 1.0) * 1000) for t in trades) + 5_000
    days = set()
    for t in trades:
        dt = datetime.fromtimestamp(t["entry_ms"] / 1000.0, tz=JST)
        days.add(dt.strftime("%Y-%m-%d"))
        days.add((dt - timedelta(days=1)).strftime("%Y-%m-%d"))
        days.add((dt + timedelta(days=1)).strftime("%Y-%m-%d"))

    book = load_mid_book(tmin, tmax, sorted(days))
    print(
        f"[pos_ev_cal] book_rows={0 if book is None else len(book)} days={len(days)}",
        flush=True,
    )
    paths = build_paths(trades, book)
    print(f"[pos_ev_cal] paths={len(paths)}", flush=True)
    train, test = time_split(paths, frac=float(args.train_frac))
    print(f"[pos_ev_cal] train={len(train)} test={len(test)}", flush=True)

    lut = fit_lut(train)
    args.lut_out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.lut_out.with_suffix(".tmp")
    tmp.write_text(json.dumps(lut, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.lut_out)

    oos = {}
    for prof in (EXIT_PROF_UNIFIED_MM, EXIT_PROF_TF_TREND, EXIT_PROF_TF_REVERSAL):
        # filter by natural group affinity but also evaluate all trades for each profile
        stats = simulate_profile(test, lut, prof)
        oos[prof] = stats
        print(
            f"[pos_ev_cal] {prof} Trades={stats['Trades_N']} Trig={stats['Trig_N']} "
            f"Base={stats['Baseline_Sum_bp']:+.2f} Good={stats['GoodExit_bp']:+.2f} "
            f"Bad={stats['BadExit_bp']:+.2f} Net={stats['OOS_Net_Delta_bp']:+.2f} "
            f"HS%{stats['HardStop_Before_pct']:.1f}->{stats['HardStop_After_pct']:.1f}",
            flush=True,
        )

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "n_trades": len(trades),
        "n_paths": len(paths),
        "train_n": len(train),
        "test_n": len(test),
        "lut_cells": lut["n_cells"],
        "oos_by_profile": oos,
        "notes": {
            "execution_model": "FLATTEN_SOFT=passive opposite best; FLATTEN_HARD=cross unfavorable; never MARKET",
            "shadow_only": True,
            "path_step_s": PATH_STEP_S,
        },
    }
    args.oos_out.parent.mkdir(parents=True, exist_ok=True)
    tmp2 = args.oos_out.with_suffix(".tmp")
    tmp2.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp2, args.oos_out)
    print(f"[pos_ev_cal] lut={args.lut_out} oos={args.oos_out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
