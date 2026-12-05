#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified A/B Δbp metrics: LaneA (frozen PROT) vs LaneB (*_PROT_MLB).

Governance: LIVE=OFF / WIRE=NO / ENFORCE=0 / AUTO_APPLY_LIVE=False

Article5 Rule4: report med / L3 / PF / maxDD deltas — never sumΔ alone.
Filters: sim_model=liveparity_v1 AND sim_model_version=live282_v2_strict.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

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

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"

REQUIRED_SIM_MODEL = "liveparity_v1"
REQUIRED_SIM_MODEL_VERSION = "live282_v2_strict"

# GO 2026-11-22: single LaneA/B pair (WOBIMM near-dup of MS1x2 removed from elite)
PAIRS = (
    ("MS1x2_PROT", "MS1x2_PROT_MLB"),
)

DEFAULT_EPOCH_PATH = ROOT / "data" / "config" / "unified_ab_epoch.json"
AB_EPOCH_ID = "IH_CONTEV_PHASE_BC_V1"


def load_ab_epoch_start(epoch_path: Path = DEFAULT_EPOCH_PATH) -> Tuple[Optional[datetime], str]:
    """Return (started_at_jst, epoch_id) for Cum Δ isolation."""
    if not epoch_path.exists():
        return None, AB_EPOCH_ID
    try:
        doc = json.loads(epoch_path.read_text(encoding="utf-8"))
    except Exception:
        return None, AB_EPOCH_ID
    eid = str(doc.get("ab_epoch") or doc.get("epoch_id") or AB_EPOCH_ID)
    ts = doc.get("started_at_jst")
    if not ts:
        return None, eid
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.astimezone(JST), eid
    except Exception:
        return None, eid


def _parse_ts(row: Dict[str, Any]) -> Optional[datetime]:
    for k in ("exit_time", "time", "entry_time"):
        v = row.get(k)
        if not v:
            continue
        try:
            return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        except Exception:
            continue
    return None


def _scorecard(rets: List[float]) -> Dict[str, float]:
    from scripts.research.prot_normal_paired import leave_top_k_net_bp

    if not rets:
        return {
            "sum_bp": 0.0,
            "median_bp": 0.0,
            "leave_top3_net_bp": 0.0,
            "PF": 0.0,
            "maxDD": 0.0,
            "n": 0,
        }
    arr = np.asarray(rets, dtype=float)
    wins = float(arr[arr > 0].sum())
    losses = float((-arr[arr < 0]).sum())
    pf = wins / losses if losses > 0 else (999.0 if wins > 0 else 0.0)
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    max_dd = float((eq - peak).min())
    return {
        "sum_bp": float(arr.sum()),
        "median_bp": float(np.median(arr)),
        "leave_top3_net_bp": float(leave_top_k_net_bp(rets, 3)),
        "PF": float(pf),
        "maxDD": max_dd,
        "n": int(arr.size),
    }


def _rets_and_bad(rows: List[Dict[str, Any]]) -> Tuple[List[float], int]:
    rets: List[float] = []
    bad = 0
    for r in rows:
        try:
            ret = float(r.get("ret_bp") or 0.0)
        except Exception:
            continue
        rets.append(ret)
        tag = str(r.get("exit_tag") or "")
        if (
            ("ML_INVENTORY_HAZARD_EXIT" in tag or "ML_INVENTORY_HAZARD" in tag)
            and ret > 0
        ):
            bad += 1
    return rets, bad


def compute_ab_delta(
    ledger_path: Path = DEFAULT_LEDGER,
    hour_start: Optional[datetime] = None,
    hour_end: Optional[datetime] = None,
    epoch_path: Path = DEFAULT_EPOCH_PATH,
) -> Dict[str, Any]:
    """Compute 1h and cumulative LaneB−LaneA with full scorecard deltas.

    Cum Δ is truncated at unified_ab_epoch.json started_at (Phase C ContEV epoch)
    so pre-epoch liability (e.g. -219bp) does not pollute the new series.
    """
    assert LIVE == "OFF" and AUTO_APPLY_LIVE is False
    epoch_start, epoch_id = load_ab_epoch_start(epoch_path)
    by_strat: Dict[str, List[Dict[str, Any]]] = {a: [] for a, b in PAIRS}
    by_strat.update({b: [] for a, b in PAIRS})
    cum_by: Dict[str, List[Dict[str, Any]]] = {k: [] for k in by_strat}

    if not ledger_path.exists():
        return _empty_result(epoch_id=epoch_id)

    with ledger_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            if o.get("sim_model") != REQUIRED_SIM_MODEL:
                continue
            if o.get("sim_model_version") != REQUIRED_SIM_MODEL_VERSION:
                continue
            s = str(o.get("strategy") or "")
            if s not in by_strat:
                continue
            ts = _parse_ts(o)
            if epoch_start is not None and ts is not None and ts < epoch_start:
                # Exclude pre-epoch liability from Cum Δ
                pass
            else:
                cum_by[s].append(o)
            if hour_start and hour_end and ts is not None:
                if hour_start <= ts < hour_end:
                    by_strat[s].append(o)
            elif hour_start is None:
                by_strat[s].append(o)

    def _filter_since_b(
        a_rows: List[Dict[str, Any]],
        b_rows: List[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        if not b_rows:
            return [], []
        t0 = None
        for r in b_rows:
            ts = _parse_ts(r)
            if ts is None:
                continue
            if t0 is None or ts < t0:
                t0 = ts
        if t0 is None:
            return a_rows, b_rows
        a2 = [r for r in a_rows if (_parse_ts(r) or t0) >= t0]
        return a2, b_rows

    def _pair_delta(source: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
        delta = 0.0
        d_med = 0.0
        d_l3 = 0.0
        d_pf = 0.0
        d_dd = 0.0
        n_a = 0
        n_b = 0
        bad = 0
        paired_n = 0
        per: Dict[str, Any] = {}
        for a, b in PAIRS:
            a_rows, b_rows = _filter_since_b(source.get(a) or [], source.get(b) or [])
            ra, _ = _rets_and_bad(a_rows)
            rb, bad_b = _rets_and_bad(b_rows)
            ca = _scorecard(ra)
            cb = _scorecard(rb)
            if cb["n"] <= 0:
                d = 0.0
                dm = dl3 = dpf = ddd = 0.0
            else:
                d = cb["sum_bp"] - ca["sum_bp"]
                dm = cb["median_bp"] - ca["median_bp"]
                dl3 = cb["leave_top3_net_bp"] - ca["leave_top3_net_bp"]
                dpf = cb["PF"] - ca["PF"]
                ddd = cb["maxDD"] - ca["maxDD"]
                paired_n += 1
            delta += d
            d_med += dm
            d_l3 += dl3
            d_pf += dpf
            d_dd += ddd
            n_a += ca["n"]
            n_b += cb["n"]
            bad += bad_b
            per[f"{a}_vs_{b}"] = {
                "lane_a": ca,
                "lane_b": cb,
                "delta_bp": round(d, 4),
                "delta_median_bp": round(dm, 4),
                "delta_leave_top3_net_bp": round(dl3, 4),
                "delta_PF": round(dpf, 4),
                "delta_maxDD": round(ddd, 4),
                "n_a": ca["n"],
                "n_b": cb["n"],
                "paired": bool(cb["n"] > 0),
            }
        n = max(n_a, n_b)
        bad_skip_pct = (100.0 * bad / n_b) if n_b > 0 else 0.0
        return {
            "delta_bp": round(delta, 4),
            "delta_median_bp": round(d_med, 4),
            "delta_leave_top3_net_bp": round(d_l3, 4),
            "delta_PF": round(d_pf, 4),
            "delta_maxDD": round(d_dd, 4),
            "n": n,
            "n_a": n_a,
            "n_b": n_b,
            "paired_n": paired_n,
            "bad_skip_pct": round(bad_skip_pct, 2),
            "pairs": per,
            "sim_model_filter": REQUIRED_SIM_MODEL,
            "sim_model_version_filter": REQUIRED_SIM_MODEL_VERSION,
        }

    h1 = _pair_delta(by_strat)
    cum = _pair_delta(cum_by)
    return {
        "governance_lock": {
            "LIVE": "OFF",
            "WIRE": "NO",
            "ENFORCE": 0,
            "AUTO_APPLY_LIVE": False,
        },
        "ab_epoch": epoch_id,
        "epoch_started_at_jst": epoch_start.isoformat() if epoch_start else None,
        "window_start_jst": hour_start.isoformat() if hour_start else None,
        "window_end_jst": hour_end.isoformat() if hour_end else None,
        "h1": h1,
        "cum": cum,
        "line": (
            f"UNIFIED A/B (LaneB_ML vs LaneA_Base): "
            f"1h Δsum={h1['delta_bp']:+.2f} medΔ={h1['delta_median_bp']:+.2f} "
            f"L3Δ={h1['delta_leave_top3_net_bp']:+.2f} PFΔ={h1['delta_PF']:+.2f} "
            f"DDΔ={h1['delta_maxDD']:+.2f} | "
            f"Cum Δsum={cum['delta_bp']:+.2f} "
            f"(N={h1['n']}, BadSkip={h1['bad_skip_pct']:.1f}%, "
            f"ab_epoch={epoch_id}, ver={REQUIRED_SIM_MODEL_VERSION}, LIVE=OFF)"
        ),
    }


def _empty_result(*, epoch_id: str = AB_EPOCH_ID) -> Dict[str, Any]:
    z = {
        "delta_bp": 0.0,
        "delta_median_bp": 0.0,
        "delta_leave_top3_net_bp": 0.0,
        "delta_PF": 0.0,
        "delta_maxDD": 0.0,
        "n": 0,
        "n_a": 0,
        "n_b": 0,
        "paired_n": 0,
        "bad_skip_pct": 0.0,
        "pairs": {},
        "sim_model_filter": REQUIRED_SIM_MODEL,
        "sim_model_version_filter": REQUIRED_SIM_MODEL_VERSION,
    }
    return {
        "governance_lock": {
            "LIVE": "OFF",
            "WIRE": "NO",
            "ENFORCE": 0,
            "AUTO_APPLY_LIVE": False,
        },
        "ab_epoch": epoch_id,
        "window_start_jst": None,
        "window_end_jst": None,
        "h1": z,
        "cum": z,
        "line": (
            "UNIFIED A/B (LaneB_ML vs LaneA_Base): "
            "1h Δsum=+0.00 medΔ=+0.00 L3Δ=+0.00 PFΔ=+0.00 DDΔ=+0.00 | "
            f"Cum Δsum=+0.00 (N=0, BadSkip=0.0%, ab_epoch={epoch_id}, "
            f"ver={REQUIRED_SIM_MODEL_VERSION}, LIVE=OFF)"
        ),
    }


def hour_aligned_ab(ledger_path: Path = DEFAULT_LEDGER) -> Dict[str, Any]:
    now = datetime.now(JST)
    hour_end = now.replace(minute=0, second=0, microsecond=0)
    hour_start = hour_end - timedelta(hours=1)
    return compute_ab_delta(ledger_path, hour_start, hour_end)
