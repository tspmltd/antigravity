# -*- coding: utf-8 -*-
"""Micro-alpha v6: Bollinger reentry, RSI stall, VWAP overheat combo, spread break long.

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
    rolling_max,
    rolling_mean,
    rolling_min,
    rolling_std,
    rolling_sum,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk

# 200ms ticks
W_10S = 50
W_15S = 75
W_30S = 150
W_60S = 300
W_1M = 300
W_15M = 4500
BAR_1M = W_1M
COOLDOWN_S = 60.0

BB_N = 20
BB_K = 2.5
BB_FLOW = 0.60

RSI_N = 6
RSI_HI = 85.0
RSI_LO = 15.0
RSI_FLOW = 0.65

VWAP_DEV_BP = 15.0
VWAP_FLOW = 0.65
VWAP_VOL_DRY = 0.70

SPREAD_MAX_BP = 0.8
SPREAD_BUY_R = 0.80
SPREAD_VR = 1.5


def _opt(chunk: TapeChunk, name: str) -> np.ndarray:
    v = getattr(chunk, name, None)
    if v is None:
        return np.zeros(chunk.n, dtype=np.float64)
    return np.asarray(v, dtype=np.float64)


def _causal_1m_close(mid: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Forward-filled last completed 1m close + bar-end boolean mask."""
    n = len(mid)
    close = np.full(n, np.nan, dtype=np.float64)
    bar_end = np.zeros(n, dtype=bool)
    if n < BAR_1M:
        return close, bar_end
    ends = np.arange(BAR_1M - 1, n, BAR_1M, dtype=np.int64)
    bar_end[ends] = True
    for j, e in enumerate(ends):
        nxt = int(ends[j + 1]) if j + 1 < len(ends) else n
        close[e:nxt] = mid[e]
    return close, bar_end


def _bar_series_to_ticks(bar_vals: np.ndarray, n_ticks: int) -> np.ndarray:
    """Map completed-bar series onto tick timeline (forward-fill after each bar end)."""
    out = np.full(n_ticks, np.nan, dtype=np.float64)
    n_bars = len(bar_vals)
    if n_bars == 0:
        return out
    for j in range(n_bars):
        e = (j + 1) * BAR_1M - 1
        if e >= n_ticks:
            break
        nxt = min((j + 2) * BAR_1M - 1, n_ticks) if j + 1 < n_bars else n_ticks
        # fill from this bar end inclusive until next bar end exclusive
        end_excl = (j + 2) * BAR_1M - 1 if j + 1 < n_bars else n_ticks
        end_excl = min(end_excl, n_ticks)
        if np.isfinite(bar_vals[j]):
            out[e:end_excl] = bar_vals[j]
    return out


def _buy_ratio(chunk: TapeChunk, win: int) -> np.ndarray:
    n = chunk.n
    b = rolling_sum(chunk.print_buy_qty, win)
    s = rolling_sum(chunk.print_sell_qty, win)
    tot = b + s
    out = np.zeros(n, dtype=np.float64)
    np.divide(b, tot, out=out, where=tot > 1e-12)
    return out


def _bollinger_band_reentry(chunk: TapeChunk) -> np.ndarray:
    n = chunk.n
    raw = np.zeros(n, dtype=np.float64)
    warm = BAR_1M * BB_N + W_15S
    if n < warm:
        return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)

    ends = np.arange(BAR_1M - 1, n, BAR_1M, dtype=np.int64)
    bar_close = chunk.mid[ends]
    ma_b = rolling_mean(bar_close, BB_N)
    std_b = rolling_std(bar_close, BB_N)
    ma = _bar_series_to_ticks(ma_b, n)
    std = _bar_series_to_ticks(std_b, n)
    upper = ma + BB_K * std
    lower = ma - BB_K * std

    finite = (
        np.isfinite(ma)
        & np.isfinite(std)
        & (std > 1e-12)
        & np.isfinite(chunk.mid)
        & np.isfinite(upper)
        & np.isfinite(lower)
    )
    # 直前足 close outside bands OR mid pierce within last 60s
    close_ff, _ = _causal_1m_close(chunk.mid)
    prev_close = np.full(n, np.nan, dtype=np.float64)
    prev_close[BAR_1M:] = close_ff[:-BAR_1M]
    prev_out = (
        np.isfinite(prev_close)
        & finite
        & ((prev_close >= upper) | (prev_close <= lower))
    )
    hi60 = rolling_max(chunk.mid, W_60S)
    lo60 = rolling_min(chunk.mid, W_60S)
    pierced = finite & ((hi60 >= upper) | (lo60 <= lower))
    was_out = prev_out | pierced

    inside = finite & (chunk.mid < upper) & (chunk.mid > lower)
    broke_up = finite & (
        (hi60 >= upper) | (np.isfinite(prev_close) & (prev_close >= upper))
    )
    broke_dn = finite & (
        (lo60 <= lower) | (np.isfinite(prev_close) & (prev_close <= lower))
    )

    buy_r = _buy_ratio(chunk, W_15S)
    flow_dn = buy_r <= (1.0 - BB_FLOW)
    flow_up = buy_r >= BB_FLOW

    short_hit = was_out & inside & broke_up & flow_dn
    long_hit = was_out & inside & broke_dn & flow_up
    short_hit[:warm] = False
    long_hit[:warm] = False
    raw[long_hit] = 1.0
    raw[short_hit] = -1.0
    return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)


def _rsi_extreme_stall(chunk: TapeChunk) -> np.ndarray:
    n = chunk.n
    raw = np.zeros(n, dtype=np.float64)
    warm = BAR_1M * (RSI_N + 2) + W_30S
    if n < warm:
        return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)

    ends = np.arange(BAR_1M - 1, n, BAR_1M, dtype=np.int64)
    bar_close = chunk.mid[ends]
    delta = np.zeros(len(bar_close), dtype=np.float64)
    delta[1:] = bar_close[1:] - bar_close[:-1]
    gain = np.maximum(delta, 0.0)
    loss = np.maximum(-delta, 0.0)
    avg_g = rolling_mean(gain, RSI_N)
    avg_l = rolling_mean(loss, RSI_N)
    rsi_b = np.full(len(bar_close), np.nan, dtype=np.float64)
    ok = np.isfinite(avg_g) & np.isfinite(avg_l)
    # loss~0 → RSI 100; gain~0 → 0
    both = ok & (avg_l > 1e-12)
    rsi_b[both] = 100.0 - 100.0 / (1.0 + avg_g[both] / avg_l[both])
    rsi_b[ok & (avg_l <= 1e-12) & (avg_g > 1e-12)] = 100.0
    rsi_b[ok & (avg_l <= 1e-12) & (avg_g <= 1e-12)] = 50.0
    rsi = _bar_series_to_ticks(rsi_b, n)

    overbought = np.isfinite(rsi) & (rsi >= RSI_HI)
    oversold = np.isfinite(rsi) & (rsi <= RSI_LO)

    # 高値/安値更新ストップ: 直近10s extremum が 30s extremum に届かない
    stall_hi = (
        np.isfinite(rolling_max(chunk.mid, W_10S))
        & np.isfinite(rolling_max(chunk.mid, W_30S))
        & (rolling_max(chunk.mid, W_10S) < rolling_max(chunk.mid, W_30S))
    )
    stall_lo = (
        np.isfinite(rolling_min(chunk.mid, W_10S))
        & np.isfinite(rolling_min(chunk.mid, W_30S))
        & (rolling_min(chunk.mid, W_10S) > rolling_min(chunk.mid, W_30S))
    )

    buy_r = _buy_ratio(chunk, W_30S)
    short_hit = overbought & stall_hi & (buy_r <= (1.0 - RSI_FLOW))
    long_hit = oversold & stall_lo & (buy_r >= RSI_FLOW)
    short_hit[:warm] = False
    long_hit[:warm] = False
    raw[long_hit] = 1.0
    raw[short_hit] = -1.0
    return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)


def _vwap_overheat_combo(chunk: TapeChunk) -> np.ndarray:
    n = chunk.n
    raw = np.zeros(n, dtype=np.float64)
    warm = W_15M + W_30S
    if n < warm:
        return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)

    tot = chunk.print_buy_qty + chunk.print_sell_qty
    notional = _opt(chunk, "print_notional")
    if float(np.nansum(notional)) <= 0:
        notional = chunk.mid * tot

    sum_n = rolling_sum(notional, W_15M)
    sum_q = rolling_sum(tot, W_15M)
    vwap = np.full(n, np.nan, dtype=np.float64)
    ok = np.isfinite(sum_n) & np.isfinite(sum_q) & (sum_q > 1e-12)
    np.divide(sum_n, sum_q, out=vwap, where=ok)
    vwap[: W_15M - 1] = np.nan

    dev_bp = np.zeros(n, dtype=np.float64)
    ok_d = np.isfinite(vwap) & (vwap > 0) & np.isfinite(chunk.mid)
    dev_bp[ok_d] = (chunk.mid[ok_d] - vwap[ok_d]) / vwap[ok_d] * 1e4
    high = ok_d & (dev_bp >= VWAP_DEV_BP)
    low = ok_d & (dev_bp <= -VWAP_DEV_BP)

    # 乖離方向の価格更新ストップ
    stall_hi = (
        np.isfinite(rolling_max(chunk.mid, W_10S))
        & np.isfinite(rolling_max(chunk.mid, W_30S))
        & (rolling_max(chunk.mid, W_10S) < rolling_max(chunk.mid, W_30S))
    )
    stall_lo = (
        np.isfinite(rolling_min(chunk.mid, W_10S))
        & np.isfinite(rolling_min(chunk.mid, W_30S))
        & (rolling_min(chunk.mid, W_10S) > rolling_min(chunk.mid, W_30S))
    )

    v30 = rolling_sum(tot, W_30S)
    v30_lag = np.full(n, np.nan, dtype=np.float64)
    v30_lag[W_30S:] = v30[:-W_30S]
    vol_dry = (
        np.isfinite(v30)
        & np.isfinite(v30_lag)
        & (v30_lag > 1e-12)
        & (v30 <= VWAP_VOL_DRY * v30_lag)
    )

    buy_r = _buy_ratio(chunk, W_30S)
    flow_dn = buy_r <= (1.0 - VWAP_FLOW)
    flow_up = buy_r >= VWAP_FLOW

    short_hit = high & stall_hi & (vol_dry | flow_dn)
    long_hit = low & stall_lo & (vol_dry | flow_up)
    short_hit[:warm] = False
    long_hit[:warm] = False
    raw[long_hit] = 1.0
    raw[short_hit] = -1.0
    return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)


def _spread_compression_break_long(chunk: TapeChunk) -> np.ndarray:
    n = chunk.n
    raw = np.zeros(n, dtype=np.float64)
    warm = W_15M + W_10S
    if n < warm:
        return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)

    tot = chunk.print_buy_qty + chunk.print_sell_qty
    b10 = rolling_sum(chunk.print_buy_qty, W_10S)
    v10 = rolling_sum(tot, W_10S)
    buy_r = np.zeros(n, dtype=np.float64)
    np.divide(b10, v10, out=buy_r, where=v10 > 1e-12)

    base = rolling_mean(tot, W_15M)
    expected = base * float(W_10S)
    vr = np.zeros(n, dtype=np.float64)
    ready = np.isfinite(base) & (base > 1e-12) & (expected > 1e-12)
    np.divide(v10, expected, out=vr, where=ready)

    narrow = np.isfinite(chunk.spread_bp) & (chunk.spread_bp <= SPREAD_MAX_BP)
    hit = narrow & ready & (buy_r >= SPREAD_BUY_R) & (vr >= SPREAD_VR) & (v10 > 1e-12)
    hit[:warm] = False
    raw[hit] = 1.0  # long only
    return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)


@register_feature("micro_alpha_v6")
def compute_micro_alpha_v6(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    return {
        "bollinger_band_reentry": _bollinger_band_reentry(chunk),
        "rsi_extreme_stall": _rsi_extreme_stall(chunk),
        "vwap_overheat_combo": _vwap_overheat_combo(chunk),
        "spread_compression_break_long": _spread_compression_break_long(chunk),
    }


__all__ = [
    "compute_micro_alpha_v6",
    "COOLDOWN_S",
    "W_10S",
    "W_15S",
    "W_15M",
    "W_1M",
    "W_30S",
    "W_60S",
    "BAR_1M",
    "BB_N",
    "RSI_N",
]
