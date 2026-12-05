# -*- coding: utf-8 -*-
"""Proverb v4: overheat variants + book absorb / session surge / multi-TF agree.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
Causal past windows only. Idle = 0.0. Cooldown >= 60s.
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

from typing import Dict, Tuple

import numpy as np

from scripts.research.tape_feature_lab.features import register_feature
from scripts.research.tape_feature_lab.features._util import (
    apply_event_cooldown,
    rolling_mean,
    rolling_std,
    rolling_sum,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk

# 200ms ticks
W_10S = 50
W_30S = 150
W_60S = 300
W_1M = 300
W_5M = 1500
W_10M = 3000
W_30M = 9000
COOLDOWN_S = 60.0

STALL_FRAC = 0.25
OPP_FLOW = 0.65
SPREAD_MAX = 2.0

# book absorb
DEPTH_GROW_FRAC = 0.35  # side depth +35% over 30s
ATTACK_VR = 1.5  # attack prints vs 5m baseline rate
HOLD_BP = 2.0  # mid held within 2bp against attack over 30s

# session surge
VOL_SURGE = 2.0
SURGE_IMB = 0.80

# multi-TF
MTF_IMB = 0.75


def _ret_bp(mid: np.ndarray, win: int) -> np.ndarray:
    n = len(mid)
    out = np.zeros(n, dtype=np.float64)
    if n <= win:
        return out
    out[win:] = np.where(
        mid[:-win] > 0,
        (mid[win:] - mid[:-win]) / mid[:-win] * 1e4,
        0.0,
    )
    return out


def _overheat_stall_series(
    mid: np.ndarray,
    buy_q: np.ndarray,
    sell_q: np.ndarray,
    wall: np.ndarray,
    *,
    overheat_bp: float,
    windows: Tuple[int, ...],
) -> np.ndarray:
    """Symmetric overheat→stall→opposite-flow reverse; idle=0."""
    n = len(mid)
    raw = np.zeros(n, dtype=np.float64)
    if n < max(windows) + W_30S + W_10S + 2:
        return apply_event_cooldown(raw, wall, COOLDOWN_S)

    rets = [_ret_bp(mid, w) for w in windows]
    move_mag = np.zeros(n, dtype=np.float64)
    for r in rets:
        move_mag = np.maximum(move_mag, np.abs(r))

    hot_up = np.zeros(n, dtype=bool)
    hot_dn = np.zeros(n, dtype=bool)
    for r in rets:
        hot_up |= r >= overheat_bp
        hot_dn |= r <= -overheat_bp

    ret30 = _ret_bp(mid, W_30S)
    stalled = (
        np.isfinite(ret30)
        & (move_mag >= overheat_bp)
        & (np.abs(ret30) <= STALL_FRAC * move_mag)
    )

    tot = buy_q + sell_q
    b10 = rolling_sum(buy_q, W_10S)
    s10 = rolling_sum(sell_q, W_10S)
    v10 = b10 + s10
    buy_ratio10 = np.zeros(n, dtype=np.float64)
    sell_ratio10 = np.zeros(n, dtype=np.float64)
    np.divide(b10, v10, out=buy_ratio10, where=v10 > 1e-12)
    np.divide(s10, v10, out=sell_ratio10, where=v10 > 1e-12)
    signed10 = np.sign(b10 - s10)

    v5m = rolling_sum(tot, W_5M)
    expected_from_5m = v5m * (float(W_10S) / float(W_5M))
    dry = np.zeros(n, dtype=bool)
    dry_ok = np.isfinite(expected_from_5m) & (expected_from_5m > 1e-12)
    dry[dry_ok] = v10[dry_ok] <= 0.5 * expected_from_5m[dry_ok]

    rev_short = hot_up & stalled & dry & (sell_ratio10 >= OPP_FLOW) & (signed10 < 0)
    rev_long = hot_dn & stalled & dry & (buy_ratio10 >= OPP_FLOW) & (signed10 > 0)
    warm = max(max(windows), W_5M, W_30S) - 1
    rev_short[:warm] = False
    rev_long[:warm] = False
    raw[rev_long] = 1.0
    raw[rev_short] = -1.0
    return apply_event_cooldown(raw, wall, COOLDOWN_S)


def _book_absorb_rev(chunk: TapeChunk) -> np.ndarray:
    """One-sided book thickens while opposite prints fail to push mid → reverse."""
    n = chunk.n
    raw = np.zeros(n, dtype=np.float64)
    if n < W_5M + W_30S + 2:
        return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)

    mid = chunk.mid
    bid = chunk.bid_depth5
    ask = chunk.ask_depth5
    buy_q = chunk.print_buy_qty
    sell_q = chunk.print_sell_qty
    tot = buy_q + sell_q

    bid_lag = np.full(n, np.nan, dtype=np.float64)
    ask_lag = np.full(n, np.nan, dtype=np.float64)
    mid_lag = np.full(n, np.nan, dtype=np.float64)
    bid_lag[W_30S:] = bid[:-W_30S]
    ask_lag[W_30S:] = ask[:-W_30S]
    mid_lag[W_30S:] = mid[:-W_30S]

    bid_grow = np.zeros(n, dtype=bool)
    ask_grow = np.zeros(n, dtype=bool)
    ok_b = np.isfinite(bid) & np.isfinite(bid_lag) & (bid_lag > 1e-12)
    ok_a = np.isfinite(ask) & np.isfinite(ask_lag) & (ask_lag > 1e-12)
    bid_grow[ok_b] = bid[ok_b] >= (1.0 + DEPTH_GROW_FRAC) * bid_lag[ok_b]
    ask_grow[ok_a] = ask[ok_a] >= (1.0 + DEPTH_GROW_FRAC) * ask_lag[ok_a]

    s30 = rolling_sum(sell_q, W_30S)
    b30 = rolling_sum(buy_q, W_30S)
    v5m = rolling_sum(tot, W_5M)
    expect30 = v5m * (float(W_30S) / float(W_5M))
    sell_attack = np.zeros(n, dtype=bool)
    buy_attack = np.zeros(n, dtype=bool)
    ok_e = np.isfinite(expect30) & (expect30 > 1e-12)
    sell_attack[ok_e] = s30[ok_e] >= ATTACK_VR * expect30[ok_e]
    buy_attack[ok_e] = b30[ok_e] >= ATTACK_VR * expect30[ok_e]

    # mid change vs attack: sell attack but mid held/up → absorb → long
    # buy attack but mid held/down → absorb → short
    mid_chg_bp = np.zeros(n, dtype=np.float64)
    ok_m = np.isfinite(mid) & np.isfinite(mid_lag) & (mid_lag > 0)
    mid_chg_bp[ok_m] = (mid[ok_m] - mid_lag[ok_m]) / mid_lag[ok_m] * 1e4

    absorb_long = bid_grow & sell_attack & (mid_chg_bp >= -HOLD_BP)
    absorb_short = ask_grow & buy_attack & (mid_chg_bp <= HOLD_BP)
    absorb_long[: W_5M + W_30S - 1] = False
    absorb_short[: W_5M + W_30S - 1] = False
    # exclusive when both fire
    both = absorb_long & absorb_short
    absorb_long[both] = False
    absorb_short[both] = False
    raw[absorb_long] = 1.0
    raw[absorb_short] = -1.0
    return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)


def _session_surge_flow(chunk: TapeChunk) -> np.ndarray:
    """Vol surge vs 30m + tight spread + one-way 10s taker flow."""
    n = chunk.n
    raw = np.zeros(n, dtype=np.float64)
    if n < W_30M + W_60S + 2:
        return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)

    mid = chunk.mid
    r = np.zeros(n, dtype=np.float64)
    if n > 1:
        r[1:] = np.diff(mid) / np.maximum(mid[:-1], 1e-12) * 1e4
    vol60 = rolling_std(r, W_60S)
    vol_base = rolling_mean(np.nan_to_num(vol60, nan=0.0), W_30M)
    surge = np.zeros(n, dtype=bool)
    ok = np.isfinite(vol60) & np.isfinite(vol_base) & (vol_base > 1e-12)
    surge[ok] = vol60[ok] >= VOL_SURGE * vol_base[ok]
    surge[: W_30M + W_60S - 1] = False

    spread_ok = np.isfinite(chunk.spread_bp) & (chunk.spread_bp <= SPREAD_MAX)
    b10 = rolling_sum(chunk.print_buy_qty, W_10S)
    s10 = rolling_sum(chunk.print_sell_qty, W_10S)
    v10 = b10 + s10
    imb = np.zeros(n, dtype=np.float64)
    np.divide(b10 - s10, v10, out=imb, where=v10 > 1e-12)
    flow_ok = v10 > 1e-12
    long_hit = surge & spread_ok & flow_ok & (imb >= SURGE_IMB)
    short_hit = surge & spread_ok & flow_ok & (imb <= -SURGE_IMB)
    raw[long_hit] = 1.0
    raw[short_hit] = -1.0
    return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)


def _multi_tf_trend_agree(chunk: TapeChunk) -> np.ndarray:
    """1m + 5m return agree with 10s taker imbalance."""
    n = chunk.n
    raw = np.zeros(n, dtype=np.float64)
    if n < W_5M + W_10S + 2:
        return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)

    ret1 = _ret_bp(chunk.mid, W_1M)
    ret5 = _ret_bp(chunk.mid, W_5M)
    agree_up = (ret1 > 0) & (ret5 > 0)
    agree_dn = (ret1 < 0) & (ret5 < 0)

    b10 = rolling_sum(chunk.print_buy_qty, W_10S)
    s10 = rolling_sum(chunk.print_sell_qty, W_10S)
    v10 = b10 + s10
    imb = np.zeros(n, dtype=np.float64)
    np.divide(b10 - s10, v10, out=imb, where=v10 > 1e-12)
    flow_ok = v10 > 1e-12
    long_hit = agree_up & flow_ok & (imb >= MTF_IMB)
    short_hit = agree_dn & flow_ok & (imb <= -MTF_IMB)
    long_hit[: W_5M - 1] = False
    short_hit[: W_5M - 1] = False
    raw[long_hit] = 1.0
    raw[short_hit] = -1.0
    return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)


@register_feature("proverb_v4")
def compute_proverb_v4(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    mid = chunk.mid
    buy_q = chunk.print_buy_qty
    sell_q = chunk.print_sell_qty
    wall = chunk.wall_ms

    # overheat_stall_rev_15bp / _25bp retired: Stage1 duplicate of overheat_stall_rev
    # that crowded max_hyps=6 Stage2 slots.
    overheat_stall_rev_10m = _overheat_stall_series(
        mid, buy_q, sell_q, wall, overheat_bp=20.0, windows=(W_10M,)
    )

    # session_surge_flow retired: Stage1 sparse misfire (N<20 on 72h)
    return {
        "overheat_stall_rev_10m": overheat_stall_rev_10m,
        "book_absorb_rev": _book_absorb_rev(chunk),
        "multi_tf_trend_agree": _multi_tf_trend_agree(chunk),
    }


__all__ = [
    "compute_proverb_v4",
    "COOLDOWN_S",
    "W_10S",
    "W_30S",
    "W_60S",
    "W_1M",
    "W_5M",
    "W_10M",
    "W_30M",
]
