#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified A/B Δbp metrics: LaneA (frozen PROT) vs LaneB (*_PROT_MLB).

Governance: LIVE=OFF / WIRE=NO / ENFORCE=0 / AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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

PAIRS = (
    ("WOBIMM4x2_PROT", "WOBIMM4x2_PROT_MLB"),
    ("MS1x2_PROT", "MS1x2_PROT_MLB"),
)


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


def _sum_ret(rows: List[Dict[str, Any]]) -> Tuple[float, int, int]:
    """Return (sum_ret_bp, n, bad_skip_proxy_n)."""
    s = 0.0
    n = 0
    bad = 0
    for r in rows:
        try:
            ret = float(r.get("ret_bp") or 0.0)
        except Exception:
            continue
        s += ret
        n += 1
        # BadSkip proxy for B: exit tagged hazard while ret>0 (skipped profit)
        tag = str(r.get("exit_tag") or "")
        if "ML_INVENTORY_HAZARD" in tag and ret > 0:
            bad += 1
    return s, n, bad


def compute_ab_delta(
    ledger_path: Path = DEFAULT_LEDGER,
    hour_start: Optional[datetime] = None,
    hour_end: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Compute 1h and cumulative Δbp = LaneB - LaneA across PROT pairs."""
    assert LIVE == "OFF" and AUTO_APPLY_LIVE is False
    by_strat: Dict[str, List[Dict[str, Any]]] = {a: [] for a, b in PAIRS}
    by_strat.update({b: [] for a, b in PAIRS})
    cum_by: Dict[str, List[Dict[str, Any]]] = {k: [] for k in by_strat}

    if not ledger_path.exists():
        return _empty_result()

    with ledger_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            s = str(o.get("strategy") or "")
            if s not in by_strat:
                continue
            cum_by[s].append(o)
            ts = _parse_ts(o)
            if hour_start and hour_end and ts is not None:
                if hour_start <= ts < hour_end:
                    by_strat[s].append(o)
            elif hour_start is None:
                by_strat[s].append(o)

    def _filter_since_b(
        a_rows: List[Dict[str, Any]],
        b_rows: List[Dict[str, Any]],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Align A to B start time so Δ is not A-history vs empty/new B."""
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
        n_a = 0
        n_b = 0
        bad = 0
        per: Dict[str, Any] = {}
        for a, b in PAIRS:
            a_rows, b_rows = _filter_since_b(source.get(a) or [], source.get(b) or [])
            sa, na, _ = _sum_ret(a_rows)
            sb, nb, bad_b = _sum_ret(b_rows)
            if nb <= 0:
                d = 0.0
            else:
                d = sb - sa
            delta += d
            n_a += na
            n_b += nb
            bad += bad_b
            per[f"{a}_vs_{b}"] = {
                "lane_a_bp": round(sa, 4),
                "lane_b_bp": round(sb, 4),
                "delta_bp": round(d, 4),
                "n_a": na,
                "n_b": nb,
                "paired": bool(nb > 0),
            }
        n = max(n_a, n_b)
        bad_skip_pct = (100.0 * bad / n_b) if n_b > 0 else 0.0
        return {
            "delta_bp": round(delta, 4),
            "n": n,
            "n_a": n_a,
            "n_b": n_b,
            "bad_skip_pct": round(bad_skip_pct, 2),
            "pairs": per,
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
        "window_start_jst": hour_start.isoformat() if hour_start else None,
        "window_end_jst": hour_end.isoformat() if hour_end else None,
        "h1": h1,
        "cum": cum,
        "line": (
            f"UNIFIED A/B (LaneB_ML vs LaneA_Base): "
            f"1h Δ={h1['delta_bp']:+.2f}bp | Cum Δ={cum['delta_bp']:+.2f}bp "
            f"(N={h1['n']}, BadSkip={h1['bad_skip_pct']:.1f}%, LIVE=OFF)"
        ),
    }


def _empty_result() -> Dict[str, Any]:
    z = {"delta_bp": 0.0, "n": 0, "n_a": 0, "n_b": 0, "bad_skip_pct": 0.0, "pairs": {}}
    return {
        "governance_lock": {
            "LIVE": "OFF",
            "WIRE": "NO",
            "ENFORCE": 0,
            "AUTO_APPLY_LIVE": False,
        },
        "window_start_jst": None,
        "window_end_jst": None,
        "h1": z,
        "cum": z,
        "line": (
            "UNIFIED A/B (LaneB_ML vs LaneA_Base): "
            "1h Δ=+0.00bp | Cum Δ=+0.00bp (N=0, BadSkip=0.0%, LIVE=OFF)"
        ),
    }


def hour_aligned_ab(ledger_path: Path = DEFAULT_LEDGER) -> Dict[str, Any]:
    now = datetime.now(JST)
    hour_end = now.replace(minute=0, second=0, microsecond=0)
    hour_start = hour_end - timedelta(hours=1)
    return compute_ab_delta(ledger_path, hour_start, hour_end)
