#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Primary microstructure feature helpers for Feature Lake (inferred cancels).

Governance:
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY_LIVE = False
"""
from __future__ import annotations

from typing import Deque, Dict, Iterable, List, Optional, Sequence, Tuple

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


def safe_div(num: float, den: float, default: float = 0.0) -> float:
    """Division with zero/NaN guard."""
    if den is None or den == 0.0:
        return float(default)
    try:
        v = float(num) / float(den)
    except Exception:
        return float(default)
    if v != v:  # NaN
        return float(default)
    return float(v)


def tip_band_prices(tip: float, side: str, band_bp: float = 5.0) -> Tuple[float, float]:
    """Return [lo, hi] price band near tip within band_bp."""
    if tip <= 0:
        return (0.0, 0.0)
    width = tip * band_bp / 1e4
    if side == "BID":
        return (tip - width, tip)
    return (tip, tip + width)


def depth_in_band(book: Dict[float, float], lo: float, hi: float) -> float:
    total = 0.0
    for px, sz in book.items():
        if lo <= px <= hi and sz > 0:
            total += float(sz)
    return total


def infer_cancel_and_refill(
    prev: Dict[float, float],
    curr: Dict[float, float],
    exec_size_same_side: float,
) -> Tuple[float, float, float]:
    """Infer cancel_qty, refill_qty, traded_depletion from book delta vs executions.

    cancel_qty ≈ max(0, size_decrease - matched_exec)
    refill_qty = size_increase across levels
    """
    cancel_raw = 0.0
    refill = 0.0
    all_px = set(prev) | set(curr)
    for px in all_px:
        p0 = float(prev.get(px, 0.0) or 0.0)
        p1 = float(curr.get(px, 0.0) or 0.0)
        if p1 < p0:
            cancel_raw += p0 - p1
        elif p1 > p0:
            refill += p1 - p0
    traded = max(0.0, float(exec_size_same_side or 0.0))
    cancel_qty = max(0.0, cancel_raw - traded)
    return cancel_qty, refill, traded


def window_sum(events: Sequence[Tuple[float, float]], now: float, horizon_s: float) -> float:
    """Sum sizes of (t, size) events within [now-horizon, now]."""
    total = 0.0
    lo = now - horizon_s
    for t, sz in events:
        if t >= lo and t <= now:
            total += float(sz)
    return total


def window_count(events: Sequence[Tuple[float, float]], now: float, horizon_s: float) -> int:
    lo = now - horizon_s
    return sum(1 for t, _ in events if t >= lo and t <= now)


def compute_cancel_velocity_features(
    cancel_events: Sequence[Tuple[float, float]],
    taker_events: Sequence[Tuple[float, float]],
    now: float,
) -> Dict[str, float]:
    """cancel_velocity over 1s/3s/10s + cancel_spike_no_taker."""
    out: Dict[str, float] = {}
    for h in (1.0, 3.0, 10.0):
        tag = str(int(h)) if h >= 1 else str(h)
        c_qty = window_sum(cancel_events, now, h)
        c_n = window_count(cancel_events, now, h)
        out[f"cancel_velocity_qty_{tag}s"] = safe_div(c_qty, h, 0.0)
        out[f"cancel_velocity_cnt_{tag}s"] = safe_div(float(c_n), h, 0.0)
    c1 = window_sum(cancel_events, now, 1.0)
    t1 = window_sum(taker_events, now, 1.0)
    out["cancel_spike_no_taker"] = safe_div(c1, c1 + t1 + 1e-12, 0.0) if c1 > 0 else 0.0
    return out


def compute_book_replenish_ratio(
    refill_qty: float,
    traded_qty: float,
    cancel_qty: float,
) -> Dict[str, float]:
    """Board replenish / absorb ratios (zero-safe)."""
    absorb = traded_qty + cancel_qty
    return {
        "book_replenish_ratio": safe_div(refill_qty, traded_qty, 0.0),
        "book_regen_vs_evaporate": safe_div(refill_qty, absorb, 0.0),
        "liquidity_evaporate_tail": safe_div(cancel_qty, absorb, 0.0),
    }


def compute_queue_depletion_rate(
    tip_bid_prev: float,
    tip_bid_curr: float,
    tip_ask_prev: float,
    tip_ask_curr: float,
    dt_s: float,
    micro_dev_prev: float,
    micro_dev_curr: float,
) -> Dict[str, float]:
    """tip size depletion speed + micro_dev change rate."""
    dt = max(float(dt_s), 1e-6)
    return {
        "queue_depletion_rate_bid": safe_div(tip_bid_prev - tip_bid_curr, dt, 0.0),
        "queue_depletion_rate_ask": safe_div(tip_ask_prev - tip_ask_curr, dt, 0.0),
        "micro_dev_delta_rate": safe_div(micro_dev_curr - micro_dev_prev, dt, 0.0),
    }


def dwell_mfe_mae(entry_mid: float, side: str, path_mids: Iterable[float]) -> Dict[str, float]:
    """Path MFE/MAE in bp from entry mid (dwell trajectory)."""
    mfe = 0.0
    mae = 0.0
    for mid in path_mids:
        if entry_mid <= 0 or mid <= 0:
            continue
        if side == "BUY":
            ret = (mid - entry_mid) / entry_mid * 1e4
        else:
            ret = (entry_mid - mid) / entry_mid * 1e4
        if ret > mfe:
            mfe = ret
        if ret < mae:
            mae = ret
    recovery = mfe + mae  # mae <= 0; recovery of peak after drawdown proxy
    return {
        "dwell_mfe_bp": float(mfe),
        "dwell_mae_bp": float(mae),
        "mfe_recovery_bp": float(max(0.0, recovery)),
    }


def compute_l2_structure_features(
    bids: Dict[float, float],
    asks: Dict[float, float],
    *,
    tick_jpy: float = 1.0,
    band_ticks: int = 40,
) -> Dict[str, float]:
    """L2 wall / vacuum / depth-slope / queue-ahead from resting book.

    Used by ALPHA-RD-REWIRE-001 P2 → feature_lake columns (observe-only).
    """
    tick = max(float(tick_jpy), 1e-9)
    band = max(int(band_ticks), 2)
    out: Dict[str, float] = {
        "l2_wall_bid_sz": 0.0,
        "l2_wall_ask_sz": 0.0,
        "l2_wall_bid_ticks_off": 0.0,
        "l2_wall_ask_ticks_off": 0.0,
        "l2_vacuum_bid": 0.0,
        "l2_vacuum_ask": 0.0,
        "l2_depth_slope_bid": 0.0,
        "l2_depth_slope_ask": 0.0,
        "l2_queue_ahead_bid": 0.0,
        "l2_queue_ahead_ask": 0.0,
        "l2_front_of_wall_bid_px": 0.0,
        "l2_front_of_wall_ask_px": 0.0,
    }
    if not bids or not asks:
        return out
    bb = max(bids)
    ba = min(asks)
    if bb <= 0 or ba <= bb:
        return out
    out["l2_queue_ahead_bid"] = float(bids.get(bb, 0.0) or 0.0)
    out["l2_queue_ahead_ask"] = float(asks.get(ba, 0.0) or 0.0)

    def _side(
        book: Dict[float, float], tip: float, *, bid_side: bool
    ) -> Tuple[float, float, float, float, float]:
        wall_sz = 0.0
        wall_off = 0.0
        filled = 0
        sizes: List[float] = []
        for i in range(band):
            px = tip - i * tick if bid_side else tip + i * tick
            sz = float(book.get(px, 0.0) or 0.0)
            sizes.append(sz)
            if sz > 0:
                filled += 1
            if sz > wall_sz:
                wall_sz = sz
                wall_off = float(i)
        vacuum = 1.0 - safe_div(float(filled), float(band), 0.0)
        # depth slope: tip-heavy → positive; deeper wall → negative
        tip_sz = sizes[0] if sizes else 0.0
        deep = sum(sizes[1:]) / max(band - 1, 1)
        slope = safe_div(tip_sz - deep, tip_sz + deep + 1e-12, 0.0)
        fow_px = (tip - tick) if bid_side else (tip + tick)
        if wall_off >= 1.0:
            # 1 tick in front of the thick wall (toward the spread)
            wall_px = tip - wall_off * tick if bid_side else tip + wall_off * tick
            fow_px = wall_px + tick if bid_side else wall_px - tick
        return wall_sz, wall_off, vacuum, slope, float(fow_px)

    wb, wo, vb, sb, fb = _side(bids, bb, bid_side=True)
    wa, wo_a, va, sa, fa = _side(asks, ba, bid_side=False)
    out.update(
        {
            "l2_wall_bid_sz": round(wb, 6),
            "l2_wall_ask_sz": round(wa, 6),
            "l2_wall_bid_ticks_off": wo,
            "l2_wall_ask_ticks_off": wo_a,
            "l2_vacuum_bid": round(vb, 6),
            "l2_vacuum_ask": round(va, 6),
            "l2_depth_slope_bid": round(sb, 6),
            "l2_depth_slope_ask": round(sa, 6),
            "l2_front_of_wall_bid_px": fb,
            "l2_front_of_wall_ask_px": fa,
        }
    )
    return out
