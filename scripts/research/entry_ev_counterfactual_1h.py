#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Entry EV Inlet Gate SHADOW counterfactual (1h JST window) — observe-only.

V2 Rule_ENTRY_EV_GATE + V3 Rule_ENTRY_V3_TOXIC_GATE (path-joined toxic veto).
Does not alter DRYRUN entry/exit. WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import argparse
import json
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

from scripts.research.build_entry_ev_lut import join_traces, load_events  # noqa: E402
from scripts.research.entry_ev_observer import DEFAULT_OBS_PATH  # noqa: E402
from scripts.research.entry_ev_v3_profiler import (  # noqa: E402
    CLASS_PRIME,
    CLASS_TOXIC,
    SKIP_RATE_MAX,
    apply_skip_rate_cap,
    load_params,
    profile_post,
)

JST = timezone(timedelta(hours=9))
LUT_PATH = ROOT / "data" / "config" / "distilled_entry_ev_lut.json"
EVAL_LOG = ROOT / "data" / "audit" / "entry_ev_shadow_eval.jsonl"
V3_EVAL_LOG = ROOT / "data" / "audit" / "entry_ev_v3_shadow_eval.jsonl"

SKIP_TAGS = frozenset({"TOXIC_TAIL", "TOXIC_INLET"})
FAV_TAGS = frozenset({"STRONG_FAVORABLE", "FAVORABLE", "PRIME_INLET"})
WATCH_TAGS = frozenset({"WATCH_INLET"})


def hour_aligned_bounds(now: Optional[datetime] = None) -> Tuple[datetime, datetime]:
    n = now or datetime.now(JST)
    end = n.replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=1)
    return start, end


def _parse_ts(v: Any) -> Optional[datetime]:
    if v is None:
        return None
    try:
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(float(v), JST)
        dt = datetime.fromisoformat(str(v))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.astimezone(JST)
    except Exception:
        return None


def load_lut(path: Path = LUT_PATH) -> Dict[str, Any]:
    if not path.exists():
        return {"table": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"table": {}}


def lut_version(lut: Dict[str, Any]) -> str:
    return str(lut.get("lut_version") or "v2")


def regime_for_trace(tr: Dict[str, Any], table: Dict[str, Any]) -> str:
    ck = str(tr.get("cell") or "")
    cell = table.get(ck) or {}
    return str(cell.get("regime_tag") or "NEUTRAL")


def run_cf(
    *,
    hour_start: datetime,
    hour_end: datetime,
    obs_path: Path = DEFAULT_OBS_PATH,
    lut_path: Path = LUT_PATH,
) -> Dict[str, Any]:
    """Legacy/V2 CF (kept for digest compatibility)."""
    lut = load_lut(lut_path)
    table = lut.get("table") or {}
    ver = lut_version(lut)
    events = load_events(obs_path)
    posts_in_window = []
    for e in events:
        if e.get("event") != "POST_SNAPSHOT":
            continue
        ts = _parse_ts(e.get("ts_jst") or e.get("ts_unix"))
        if ts is None:
            continue
        if hour_start <= ts < hour_end:
            posts_in_window.append(e)
    all_traces = join_traces(events, version=ver if ver in ("v1", "v2") else "v2")
    by_tid = {t["trace_id"]: t for t in all_traces}
    window_traces = []
    for p in posts_in_window:
        tid = str(p.get("trace_id") or "")
        if tid in by_tid:
            window_traces.append(by_tid[tid])

    pass_rows: List[Dict[str, Any]] = []
    skip_rows: List[Dict[str, Any]] = []
    watch_rows: List[Dict[str, Any]] = []
    fav_pnls: List[float] = []
    tox_pnls: List[float] = []

    for tr in window_traces:
        tag = regime_for_trace(tr, table)
        pnl = tr.get("realized_pnl_bp")
        pnl_f = float(pnl) if pnl is not None and tr.get("filled") else 0.0
        if tag in FAV_TAGS and tr.get("filled") and pnl is not None:
            fav_pnls.append(float(pnl))
        if tag in SKIP_TAGS and tr.get("filled") and pnl is not None:
            tox_pnls.append(float(pnl))
        if tag in SKIP_TAGS:
            skip_rows.append({**tr, "regime_tag": tag, "pnl_bp": pnl_f})
        else:
            pass_rows.append({**tr, "regime_tag": tag, "pnl_bp": pnl_f})
            if tag in WATCH_TAGS:
                watch_rows.append({**tr, "regime_tag": tag, "pnl_bp": pnl_f})

    good_skip = 0.0
    bad_skip = 0.0
    for r in skip_rows:
        if not r.get("filled") or r.get("realized_pnl_bp") is None:
            continue
        pnl = float(r["realized_pnl_bp"])
        if pnl < 0:
            good_skip += -pnl
        elif pnl > 0:
            bad_skip += pnl
    net_delta = good_skip - bad_skip
    remaining = sum(
        float(r["pnl_bp"])
        for r in pass_rows
        if r.get("filled") and r.get("realized_pnl_bp") is not None
    )
    fav_avg = sum(fav_pnls) / len(fav_pnls) if fav_pnls else 0.0
    tox_avg = sum(tox_pnls) / len(tox_pnls) if tox_pnls else 0.0

    return {
        "rule_id": "Rule_ENTRY_EV_GATE",
        "lut_version": ver,
        "window_start_jst": hour_start.isoformat(),
        "window_end_jst": hour_end.isoformat(),
        "Pass_N": len(pass_rows),
        "Skip_N": len(skip_rows),
        "Watch_N": len(watch_rows),
        "GoodSkip_bp": round(good_skip, 6),
        "BadSkip_bp": round(bad_skip, 6),
        "Net_Delta_bp": round(net_delta, 6),
        "Remaining_Net_bp": round(remaining, 6),
        "Favorable_Avg_bp": round(fav_avg, 6),
        "Toxic_Avg_bp": round(tox_avg, 6),
        "n_window_posts": len(window_traces),
        "lut_cells": len(table),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
    }


def run_cf_v3(
    *,
    hour_start: datetime,
    hour_end: datetime,
    obs_path: Path = DEFAULT_OBS_PATH,
) -> Dict[str, Any]:
    """V3 path-profiler CF: Rule_ENTRY_V3_TOXIC_GATE (SHADOW only)."""
    params = load_params()
    events = load_events(obs_path)
    posts: Dict[str, Dict[str, Any]] = {}
    paths: Dict[str, Dict[str, Any]] = {}
    for e in events:
        tid = str(e.get("trace_id") or "")
        if not tid:
            continue
        if e.get("event") == "POST_SNAPSHOT":
            ts = _parse_ts(e.get("ts_jst") or e.get("ts_unix"))
            if ts is None or not (hour_start <= ts < hour_end):
                continue
            posts[tid] = e
        elif e.get("event") == "PATH_OUTCOME":
            paths[tid] = e

    rows: List[Dict[str, Any]] = []
    for tid, p in posts.items():
        side = str(p.get("side") or "BUY")
        # Prefer already-frozen V3 fields on POST; else recompute from POST feats
        if p.get("toxic_inlet_score") is not None and p.get("inlet_class"):
            prof = {
                "entry_ofi_align": p.get("entry_ofi_align"),
                "book_decay_pressure": p.get("book_decay_pressure"),
                "toxic_cancel_exhaustion": p.get("toxic_cancel_exhaustion"),
                "regime_trend_vr_imb": p.get("regime_trend_vr_imb"),
                "toxic_inlet_score": float(p.get("toxic_inlet_score") or 0.0),
                "zero_mfe_pred": float(p.get("zero_mfe_pred") or 0.0),
                "predicted_entry_ev_bp": float(p.get("predicted_entry_ev_bp") or 0.0),
                "inlet_class": str(p.get("inlet_class") or "NORMAL_INLET"),
                "v3_toxic_gate": bool(p.get("v3_toxic_gate")),
            }
        else:
            prof = profile_post(p, side, params)
        path = paths.get(tid) or {}
        filled = tid in paths  # path outcome implies filled path tracked
        pnl = path.get("realized_pnl_bp")
        zero_mfe = path.get("zero_mfe")
        hit_order = path.get("hit_order")
        row = {
            "trace_id": tid,
            "side": side,
            **prof,
            "filled": filled,
            "realized_pnl_bp": float(pnl) if pnl is not None else None,
            "zero_mfe": zero_mfe,
            "hit_order": hit_order,
        }
        # enforce gate rule: toxic class + high zero_mfe_pred + negative EV
        row["v3_toxic_gate"] = bool(
            row.get("inlet_class") == CLASS_TOXIC
            and float(row.get("zero_mfe_pred") or 0.0) >= float(params.toxic_zero_mfe_gate)
            and float(row.get("predicted_entry_ev_bp") or 0.0) < float(params.toxic_ev_bp)
        )
        rows.append(row)

    # fail-safe skip cap
    max_rate = float(params.skip_rate_max) if float(params.skip_rate_max) > 0 else 0.0
    if max_rate > 0:
        rows = apply_skip_rate_cap(rows, max_rate=min(max_rate, SKIP_RATE_MAX))
    else:
        # observe-only params: force no skips
        for r in rows:
            r["v3_toxic_gate"] = False

    pass_rows = [r for r in rows if not r.get("v3_toxic_gate")]
    skip_rows = [r for r in rows if r.get("v3_toxic_gate")]
    prime = [r for r in rows if r.get("inlet_class") == CLASS_PRIME]
    toxic = [r for r in rows if r.get("inlet_class") == CLASS_TOXIC]

    good = bad = 0.0
    for r in skip_rows:
        if r.get("realized_pnl_bp") is None:
            continue
        pnl = float(r["realized_pnl_bp"])
        if pnl < 0:
            good += -pnl
        elif pnl > 0:
            bad += pnl
    remaining = sum(
        float(r["realized_pnl_bp"])
        for r in pass_rows
        if r.get("realized_pnl_bp") is not None
    )

    def _zm_rate(rs: List[Dict[str, Any]]) -> float:
        with_path = [r for r in rs if r.get("zero_mfe") is not None]
        if not with_path:
            return 0.0
        return 100.0 * sum(1 for r in with_path if r.get("zero_mfe")) / len(with_path)

    return {
        "rule_id": "Rule_ENTRY_V3_TOXIC_GATE",
        "lut_version": "v3",
        "window_start_jst": hour_start.isoformat(),
        "window_end_jst": hour_end.isoformat(),
        "Pass_N": len(pass_rows),
        "Skip_N": len(skip_rows),
        "Skip_Rate_pct": round(100.0 * len(skip_rows) / max(1, len(rows)), 4),
        "Prime_N": len(prime),
        "Toxic_N": len(toxic),
        "GoodSkip_bp": round(good, 6),
        "BadSkip_bp": round(bad, 6),
        "Net_Delta_bp": round(good - bad, 6),
        "Remaining_Net_bp": round(remaining, 6),
        "Prime_ZeroMFE_pct": round(_zm_rate(prime), 4),
        "Toxic_ZeroMFE_pct": round(_zm_rate(toxic), 4),
        "n_window_posts": len(rows),
        "observe_only": max_rate <= 0.0,
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
    }


def append_eval(row: Dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(row)
    payload["ts_jst"] = datetime.now(JST).isoformat()
    with path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(payload, ensure_ascii=False) + "\n")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Entry EV Inlet Gate 1h CF (V2+V3)")
    ap.add_argument("--obs", type=Path, default=DEFAULT_OBS_PATH)
    ap.add_argument("--lut", type=Path, default=LUT_PATH)
    ap.add_argument("--eval-log", type=Path, default=EVAL_LOG)
    ap.add_argument("--v3-eval-log", type=Path, default=V3_EVAL_LOG)
    ap.add_argument("--no-append", action="store_true")
    args = ap.parse_args(argv)

    start, end = hour_aligned_bounds()
    res = run_cf(hour_start=start, hour_end=end, obs_path=args.obs, lut_path=args.lut)
    res3 = run_cf_v3(hour_start=start, hour_end=end, obs_path=args.obs)
    if not args.no_append:
        append_eval(res, args.eval_log)
        append_eval(res3, args.v3_eval_log)
    print(
        f"[entry_ev_cf] rule={res['rule_id']} lut={res.get('lut_version')} "
        f"window={res['window_start_jst']}..{res['window_end_jst']} "
        f"Pass_N={res['Pass_N']} Skip_N(Tail)={res['Skip_N']} Watch_N={res['Watch_N']} "
        f"GoodSkip_bp={res['GoodSkip_bp']:+.4f} BadSkip_bp={res['BadSkip_bp']:+.4f} "
        f"Net_Delta_bp={res['Net_Delta_bp']:+.4f} Remaining_Net_bp={res['Remaining_Net_bp']:+.4f}",
        flush=True,
    )
    print(
        f"[entry_ev_cf_v3] rule={res3['rule_id']} "
        f"Pass_N={res3['Pass_N']} Skip_N={res3['Skip_N']} "
        f"Net_Delta_bp={res3['Net_Delta_bp']:+.4f} Remaining_Net_bp={res3['Remaining_Net_bp']:+.4f} "
        f"Prime_ZeroMFE={res3['Prime_ZeroMFE_pct']:.2f} Toxic_ZeroMFE={res3['Toxic_ZeroMFE_pct']:.2f} "
        f"observe_only={res3.get('observe_only')}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
