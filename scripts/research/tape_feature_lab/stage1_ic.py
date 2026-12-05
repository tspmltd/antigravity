# -*- coding: utf-8 -*-
"""Stage1: single-feature forward-return separation with strict OOS gates.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from scripts.research.tape_feature_lab.features import compute_all_features
from scripts.research.tape_feature_lab.loaders import (
    DEFAULT_TAPE_ROOT,
    TapeChunk,
    concat_chunks,
    iter_tape_chunks,
    wall_ms_cutoff_hours_ago,
)
from scripts.research.tape_feature_lab.queue_io import QueueItem, upsert_queue_item
from scripts.research.tape_feature_lab.schema import assert_no_leak_feature_names

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
FORCE_CROSS_SLIP_BP = -1.5
HORIZONS_S = (10, 30, 60, 120, 300, 600, 900, 1200)
TICK_SEC = 0.2
PASS_MIN_N = 30
PASS_MIN_MED = 0.0  # median_bp > 0
PASS_MIN_L3 = 0.0
PASS_MIN_PF = 1.2
# Auto-origin only (hand-written features keep legacy IS med>0 rule)
IS_FLOOR_STRICT = True
IS_FLOOR_MIN_PF = 1.1
IS_FLOOR_MIN_L3 = 0.0
IS_FLOOR_MIN_N = 20
DEFAULT_OUT_DIR = (
    Path(__file__).resolve().parents[3] / "data" / "mm_research" / "tape_feature_lab"
)


def feature_origin(name: str) -> str:
    return "auto" if str(name).startswith("auto_") else "hand"


def _pct(xs: np.ndarray, p: float) -> float:
    if xs.size == 0:
        return float("nan")
    return float(np.percentile(xs, p))


def score_pnls(xs: Sequence[float]) -> Dict[str, Any]:
    arr = np.asarray(list(xs), dtype=np.float64)
    arr = arr[np.isfinite(arr)]
    n = int(arr.size)
    if n == 0:
        return {
            "N": 0,
            "median_bp": None,
            "leave_top3_net_bp": None,
            "PF": None,
            "maxDD": None,
            "sum_bp": None,
        }
    med = float(np.median(arr))
    top3 = np.sort(arr)[::-1][:3]
    l3 = float(arr.sum() - top3.sum())
    gp = float(arr[arr > 0].sum())
    gl = float(-arr[arr < 0].sum())
    if gl > 0:
        pf = gp / gl
    elif gp > 0:
        pf = float("inf")
    else:
        pf = None
    eq = 0.0
    peak = 0.0
    maxdd = 0.0
    for x in arr:
        eq += float(x)
        peak = max(peak, eq)
        maxdd = min(maxdd, eq - peak)
    return {
        "N": n,
        "median_bp": med,
        "leave_top3_net_bp": l3,
        "PF": pf,
        "maxDD": maxdd,
        "sum_bp": float(arr.sum()),
    }


def rank_ic(x: np.ndarray, y: np.ndarray) -> Optional[float]:
    mask = np.isfinite(x) & np.isfinite(y)
    if int(mask.sum()) < 3:
        return None
    xr = x[mask].argsort().argsort().astype(np.float64)
    yr = y[mask].argsort().argsort().astype(np.float64)
    if xr.std() < 1e-12 or yr.std() < 1e-12:
        return None
    return float(np.corrcoef(xr, yr)[0, 1])


def _horizon_steps(h_s: int) -> int:
    return max(1, int(round(float(h_s) / TICK_SEC)))


def forward_ret_bp(mid: np.ndarray, steps: int) -> np.ndarray:
    n = len(mid)
    out = np.full(n, np.nan, dtype=np.float64)
    if steps <= 0 or n <= steps:
        return out
    out[: n - steps] = (mid[steps:] - mid[: n - steps]) / mid[: n - steps] * 1e4
    return out


def virtual_trade_pnls(
    feature: np.ndarray,
    fwd_ret: np.ndarray,
    *,
    cost_bp: float = FORCE_CROSS_SLIP_BP,
) -> np.ndarray:
    """side=sign(feature); pnl = side*fwd + cost (forced-cross haircut)."""
    side = np.sign(feature)
    side = np.where(side == 0.0, np.nan, side)
    pnl = side * fwd_ret + float(cost_bp)
    pnl = np.where(np.isfinite(feature) & np.isfinite(fwd_ret) & np.isfinite(side), pnl, np.nan)
    return pnl


def time_split_mask(wall_ms: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """IS = first half by time, OOS = second half; train max_ts < test min_ts."""
    n = len(wall_ms)
    if n < 2:
        return np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
    order = np.argsort(wall_ms, kind="mergesort")
    split = n // 2
    is_idx = order[:split]
    oos_idx = order[split:]
    # enforce strict time separation
    if len(is_idx) and len(oos_idx):
        max_is = int(wall_ms[is_idx].max())
        # drop any oos with ts <= max_is (should not happen if sorted)
        oos_idx = oos_idx[wall_ms[oos_idx] > max_is]
    is_m = np.zeros(n, dtype=bool)
    oos_m = np.zeros(n, dtype=bool)
    is_m[is_idx] = True
    oos_m[oos_idx] = True
    return is_m, oos_m


def _auto_is_floor_ok(is_sc: Dict[str, Any]) -> bool:
    """IS_FLOOR_STRICT for origin=auto: PF>1.1 ∧ L3>0 ∧ N>=20."""
    if not IS_FLOOR_STRICT:
        return True
    n = int(is_sc.get("N") or 0)
    l3 = is_sc.get("leave_top3_net_bp")
    pf = is_sc.get("PF")
    if n < IS_FLOOR_MIN_N:
        return False
    if l3 is None or not (float(l3) > IS_FLOOR_MIN_L3):
        return False
    if pf is None or not math.isfinite(float(pf)) or not (float(pf) > IS_FLOOR_MIN_PF):
        return False
    return True


def evaluate_feature_horizon(
    feature: np.ndarray,
    mid: np.ndarray,
    wall_ms: np.ndarray,
    horizon_s: int,
    *,
    origin: str = "hand",
) -> Dict[str, Any]:
    steps = _horizon_steps(horizon_s)
    fwd = forward_ret_bp(mid, steps)
    pnls = virtual_trade_pnls(feature, fwd)
    is_m, oos_m = time_split_mask(wall_ms)
    is_vals = pnls[is_m]
    oos_vals = pnls[oos_m]
    is_vals = is_vals[np.isfinite(is_vals)]
    oos_vals = oos_vals[np.isfinite(oos_vals)]
    is_sc = score_pnls(is_vals)
    oos_sc = score_pnls(oos_vals)
    ic_is = rank_ic(feature[is_m], fwd[is_m])
    ic_oos = rank_ic(feature[oos_m], fwd[oos_m])

    oos_n = int(oos_sc["N"] or 0)
    oos_med = oos_sc["median_bp"]
    oos_l3 = oos_sc["leave_top3_net_bp"]
    oos_pf = oos_sc["PF"]
    is_med = is_sc["median_bp"]

    sign_ok = (
        is_med is not None
        and oos_med is not None
        and math.isfinite(is_med)
        and math.isfinite(oos_med)
        and ((is_med > 0 and oos_med > 0) or (is_med < 0 and oos_med < 0))
    )
    # Gate requires positive OOS median (user rule); sign consistency still required
    passed = (
        oos_n >= PASS_MIN_N
        and oos_med is not None
        and oos_med > PASS_MIN_MED
        and oos_l3 is not None
        and oos_l3 > PASS_MIN_L3
        and oos_pf is not None
        and math.isfinite(float(oos_pf))
        and float(oos_pf) > PASS_MIN_PF
        and sign_ok
        and is_med is not None
        and is_med > 0
    )
    is_floor_ok = True
    if origin == "auto":
        is_floor_ok = _auto_is_floor_ok(is_sc)
        passed = bool(passed) and is_floor_ok
    return {
        "horizon_s": horizon_s,
        "IS": is_sc,
        "OOS": oos_sc,
        "rank_ic_IS": ic_is,
        "rank_ic_OOS": ic_oos,
        "sign_consistent": bool(sign_ok),
        "is_floor_ok": bool(is_floor_ok),
        "origin": origin,
        "OOS_pass": bool(passed),
    }


def load_window_chunk(
    *,
    hours: float,
    tape_root: Path = DEFAULT_TAPE_ROOT,
    strict: bool = True,
) -> TapeChunk:
    since = wall_ms_cutoff_hours_ago(hours)
    chunks = list(
        iter_tape_chunks(tape_root, since_wall_ms=since, strict=strict)
    )
    if not chunks:
        raise FileNotFoundError(
            f"No tape rows in last {hours}h under {tape_root} (since_wall_ms={since})"
        )
    return concat_chunks(chunks)


def run_stage1(
    *,
    hours: float = 6.0,
    tape_root: Path = DEFAULT_TAPE_ROOT,
    out_dir: Path = DEFAULT_OUT_DIR,
    backlog_path: Optional[Path] = None,
    update_queue: bool = True,
    strict: bool = True,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute Stage1 over recent tape window; write scorecard JSON."""
    t0 = datetime.now(JST)
    run_id = run_id or t0.strftime("%Y%m%d_%H%M%S")
    chunk = load_window_chunk(hours=hours, tape_root=tape_root, strict=strict)
    feats = compute_all_features(chunk)
    assert_no_leak_feature_names(list(feats.keys()))

    results: List[Dict[str, Any]] = []
    any_pass = False
    for fname in sorted(feats.keys()):
        series = feats[fname]
        origin = feature_origin(fname)
        per_h: List[Dict[str, Any]] = []
        feat_pass = False
        for h in HORIZONS_S:
            ev = evaluate_feature_horizon(
                series, chunk.mid, chunk.wall_ms, h, origin=origin
            )
            per_h.append(ev)
            if ev["OOS_pass"]:
                feat_pass = True
                any_pass = True
        # Best OOS by L3 among horizons with N>=1
        scored = [e for e in per_h if (e["OOS"]["N"] or 0) > 0]
        best = None
        if scored:
            best = max(
                scored,
                key=lambda e: (
                    float(e["OOS"]["leave_top3_net_bp"] or -1e18),
                    float(e["OOS"]["median_bp"] or -1e18),
                ),
            )
        row = {
            "feature": fname,
            "origin": origin,
            "horizons": per_h,
            "best_horizon": best,
            "any_oos_pass": bool(feat_pass),
        }
        results.append(row)

        if update_queue and backlog_path is not None:
            status = "pass_stage1" if feat_pass else "fail"
            note = "no_valid_oos"
            if best is not None:
                o = best["OOS"]
                note = (
                    f"h={best['horizon_s']} N={o['N']} med={o['median_bp']} "
                    f"L3={o['leave_top3_net_bp']} PF={o['PF']} pass={feat_pass}"
                )[:180]
            upsert_queue_item(
                QueueItem(
                    id=f"TF_S1_{run_id}_{fname}"[:80],
                    status=status,
                    feat=fname,
                    note=note,
                ),
                backlog_path=backlog_path,
            )

    t1 = datetime.now(JST)
    report = {
        "ts_jst": t1.isoformat(),
        "run_id": run_id,
        "stage": "stage1",
        "governance": {
            "WIRE": "NO",
            "ENFORCE": 0,
            "LIVE": "OFF",
            "AUTO_APPLY_LIVE": False,
        },
        "data": {
            "tape_root": str(tape_root),
            "hours": float(hours),
            "n_rows": int(chunk.n),
            "wall_ms_start": int(chunk.wall_ms.min()) if chunk.n else None,
            "wall_ms_end": int(chunk.wall_ms.max()) if chunk.n else None,
            "cost_cross_bp": FORCE_CROSS_SLIP_BP,
            "horizons_s": list(HORIZONS_S),
            "pass_rule": (
                "OOS N>=30 AND median_bp>0 AND leave_top3_net_bp>0 AND PF>1.2 "
                "AND IS/OOS sign consistent AND IS median>0; "
                "auto origin also IS PF>1.1 AND IS L3>0 AND IS N>=20"
            ),
        },
        "n_features": len(results),
        "n_passed": sum(1 for r in results if r["any_oos_pass"]),
        "any_pass": bool(any_pass),
        "elapsed_sec": (t1 - t0).total_seconds(),
        "results": results,
    }

    try:
        from scripts.research.tape_feature_lab.auto_gen.lifecycle import (
            apply_stage1_lifecycle,
        )

        report["auto_lifecycle"] = apply_stage1_lifecycle(report)
    except Exception as exc:
        report["auto_lifecycle"] = {"error": f"{type(exc).__name__}: {exc}"}

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"stage1_scorecard_{run_id}.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    report["scorecard_path"] = str(out_path)
    return report
