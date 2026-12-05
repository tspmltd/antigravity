# -*- coding: utf-8 -*-
"""Micro-alpha v5: whale flow, VWAP deviation reverse, vacuum snapback, PV divergence.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
Causal past windows only. Idle = 0.0. Cooldown >= 60s.
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

from typing import Dict

import numpy as np

from scripts.research.tape_feature_lab.features import register_feature
from scripts.research.tape_feature_lab.features._util import (
    apply_event_cooldown,
    rolling_max,
    rolling_mean,
    rolling_sum,
)
from scripts.research.tape_feature_lab.loaders import WHALE_SIZE_BTC, TapeChunk

# 200ms ticks
W_2S = 10
W_3S = 15
W_5S = 25
W_10S = 50
W_20S = 100
W_30S = 150
W_1M = 300
W_15M = 4500
W_30M = 9000
COOLDOWN_S = 60.0

WHALE_MIN_N = 2
WHALE_IMB = 0.80
WHALE_AVG_MULT = 3.0  # dyn thresh = max(0.25, 3x 30m mean avg-trade-size)

VWAP_DEV_BP = 12.0
VWAP_FLOW = 0.65

VACUUM_SPREAD = 3.0
VACUUM_MOVE_BP = 5.0
VACUUM_FLOW = 0.55

PV_BARS = 4
PV_MOVE_BP = 10.0
PV_VOL_RATIO = 0.70
PV_FLOW = 0.65
BAR_1M = W_1M


def _opt(chunk: TapeChunk, name: str) -> np.ndarray:
    v = getattr(chunk, name, None)
    if v is None:
        return np.zeros(chunk.n, dtype=np.float64)
    return np.asarray(v, dtype=np.float64)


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


def _whale_flow(chunk: TapeChunk) -> np.ndarray:
    n = chunk.n
    raw = np.zeros(n, dtype=np.float64)
    if n < W_30M + W_10S:
        return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)

    wb = _opt(chunk, "whale_buy_qty")
    ws = _opt(chunk, "whale_sell_qty")
    wbn = _opt(chunk, "whale_buy_n")
    wsn = _opt(chunk, "whale_sell_n")

    # Soft percentile proxy: dyn_th = max(0.25, 3x 30m mean avg trade size)
    buy_n = np.maximum(chunk.print_buy_n, 0.0)
    sell_n = np.maximum(chunk.print_sell_n, 0.0)
    avg = np.zeros(n, dtype=np.float64)
    tot_n = buy_n + sell_n
    tot_q = chunk.print_buy_qty + chunk.print_sell_qty
    np.divide(tot_q, tot_n, out=avg, where=tot_n > 0)
    mu_avg = rolling_mean(avg, W_30M)
    dyn_th = np.maximum(
        float(WHALE_SIZE_BTC),
        WHALE_AVG_MULT * np.nan_to_num(mu_avg, nan=0.0),
    )
    # augment when loader abs-threshold empty but bucket avg >= dyn_th
    aug_b = (wb == 0) & (buy_n > 0) & (
        chunk.print_buy_qty / np.maximum(buy_n, 1.0) >= dyn_th
    )
    aug_s = (ws == 0) & (sell_n > 0) & (
        chunk.print_sell_qty / np.maximum(sell_n, 1.0) >= dyn_th
    )
    wb = wb.copy()
    ws = ws.copy()
    wbn = wbn.copy()
    wsn = wsn.copy()
    wb[aug_b] = chunk.print_buy_qty[aug_b]
    ws[aug_s] = chunk.print_sell_qty[aug_s]
    wbn[aug_b] = np.maximum(buy_n[aug_b], 1.0)
    wsn[aug_s] = np.maximum(sell_n[aug_s], 1.0)

    b10 = rolling_sum(wb, W_10S)
    s10 = rolling_sum(ws, W_10S)
    bn10 = rolling_sum(wbn, W_10S)
    sn10 = rolling_sum(wsn, W_10S)
    tot = b10 + s10
    cnt = bn10 + sn10
    imb = np.zeros(n, dtype=np.float64)
    np.divide(b10 - s10, tot, out=imb, where=tot > 1e-12)
    hit = (cnt >= WHALE_MIN_N) & (tot > 1e-12) & (np.abs(imb) >= WHALE_IMB)
    hit[: W_30M + W_10S - 1] = False
    raw[hit & (imb > 0)] = 1.0
    raw[hit & (imb < 0)] = -1.0
    return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)


def _vwap_dev_rev(chunk: TapeChunk) -> np.ndarray:
    n = chunk.n
    raw = np.zeros(n, dtype=np.float64)
    if n < W_15M + W_20S:
        return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)

    tot = chunk.print_buy_qty + chunk.print_sell_qty
    notional = _opt(chunk, "print_notional")
    # fallback: mid * qty when notional missing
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

    b10 = rolling_sum(chunk.print_buy_qty, W_10S)
    s10 = rolling_sum(chunk.print_sell_qty, W_10S)
    b20 = rolling_sum(chunk.print_buy_qty, W_20S)
    s20 = rolling_sum(chunk.print_sell_qty, W_20S)
    v10 = b10 + s10
    v20 = b20 + s20
    buy_r10 = np.zeros(n, dtype=np.float64)
    buy_r20 = np.zeros(n, dtype=np.float64)
    np.divide(b10, v10, out=buy_r10, where=v10 > 1e-12)
    np.divide(b20, v20, out=buy_r20, where=v20 > 1e-12)
    sell_r10 = 1.0 - buy_r10
    sell_r20 = 1.0 - buy_r20

    # mid above VWAP → expect sell flow for reversion (short)
    high = ok_d & (dev_bp >= VWAP_DEV_BP)
    low = ok_d & (dev_bp <= -VWAP_DEV_BP)
    flow_dn = ((buy_r10 <= (1.0 - VWAP_FLOW)) | (buy_r20 <= (1.0 - VWAP_FLOW))) & (
        (sell_r10 >= VWAP_FLOW) | (sell_r20 >= VWAP_FLOW)
    )
    flow_up = ((buy_r10 >= VWAP_FLOW) | (buy_r20 >= VWAP_FLOW))
    short_hit = high & flow_dn
    long_hit = low & flow_up
    short_hit[: W_15M + W_20S - 1] = False
    long_hit[: W_15M + W_20S - 1] = False
    raw[long_hit] = 1.0
    raw[short_hit] = -1.0
    return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)


def _vacuum_snapback(chunk: TapeChunk) -> np.ndarray:
    n = chunk.n
    raw = np.zeros(n, dtype=np.float64)
    if n < W_30S + W_5S:
        return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)

    spread = chunk.spread_bp
    wide_recent = rolling_max(spread, W_5S) >= VACUUM_SPREAD
    ret3 = _ret_bp(chunk.mid, W_3S)
    shock = np.abs(ret3) >= VACUUM_MOVE_BP
    # spread shrinking now vs 1s ago (~5 ticks)
    spr_lag = np.full(n, np.nan, dtype=np.float64)
    spr_lag[5:] = spread[:-5]
    shrinking = np.isfinite(spread) & np.isfinite(spr_lag) & (spread < spr_lag)

    tot = chunk.print_buy_qty + chunk.print_sell_qty
    v2 = rolling_sum(tot, W_2S)
    v2_lag = np.full(n, np.nan, dtype=np.float64)
    v2_lag[W_2S:] = v2[:-W_2S]
    vol_dry = np.isfinite(v2) & np.isfinite(v2_lag) & (v2_lag > 1e-12) & (v2 <= 0.7 * v2_lag)

    b2 = rolling_sum(chunk.print_buy_qty, W_2S)
    s2 = rolling_sum(chunk.print_sell_qty, W_2S)
    v2t = b2 + s2
    buy_r = np.zeros(n, dtype=np.float64)
    np.divide(b2, v2t, out=buy_r, where=v2t > 1e-12)
    # snapback opposite to shock: up-shock → short fill-in; down-shock → long
    up_shock = wide_recent & shock & (ret3 > 0)
    dn_shock = wide_recent & shock & (ret3 < 0)
    short_hit = up_shock & shrinking & vol_dry & (buy_r <= (1.0 - VACUUM_FLOW))
    long_hit = dn_shock & shrinking & vol_dry & (buy_r >= VACUUM_FLOW)
    short_hit[: W_30S] = False
    long_hit[: W_30S] = False
    raw[long_hit] = 1.0
    raw[short_hit] = -1.0
    return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)


def _causal_1m_bars(mid: np.ndarray, qty: np.ndarray) -> tuple:
    """Build causal 1m OHLC-like close/volume series aligned to tick index.

    At each tick i, bar k completes when i+1 is multiple of BAR_1M.
    Returns close_1m[i], vol_1m[i] for the most recently completed bar (NaN until 1st).
    Also returns ring of last PV_BARS completed closes/vols via arrays.
    """
    n = len(mid)
    close = np.full(n, np.nan, dtype=np.float64)
    vol = np.full(n, np.nan, dtype=np.float64)
    if n < BAR_1M:
        return close, vol

    # completed bar end indices: BAR_1M-1, 2*BAR_1M-1, ...
    ends = np.arange(BAR_1M - 1, n, BAR_1M, dtype=np.int64)
    bar_close = mid[ends]
    # volume of each bar via cumsum
    c = np.cumsum(np.nan_to_num(qty, nan=0.0))
    bar_vol = np.empty(len(ends), dtype=np.float64)
    prev = 0.0
    for j, e in enumerate(ends):
        bar_vol[j] = c[e] - prev
        prev = c[e]
        # forward-fill completed bar onto subsequent ticks until next bar completes
        nxt = int(ends[j + 1]) if j + 1 < len(ends) else n
        close[e:nxt] = bar_close[j]
        vol[e:nxt] = bar_vol[j]
    return close, vol


def _pv_divergence_1m(chunk: TapeChunk) -> np.ndarray:
    n = chunk.n
    raw = np.zeros(n, dtype=np.float64)
    if n < BAR_1M * (PV_BARS + 1) + W_10S:
        return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)

    tot = chunk.print_buy_qty + chunk.print_sell_qty
    close, vol = _causal_1m_bars(chunk.mid, tot)

    # At each tick, look at last 4 completed bar closes/vols by sampling lagged bar ends
    # Use values at t, t-1m, t-2m, t-3m (already forward-filled completed bars)
    c0 = close
    c1 = np.full(n, np.nan)
    c2 = np.full(n, np.nan)
    c3 = np.full(n, np.nan)
    v0 = vol
    v1 = np.full(n, np.nan)
    v2 = np.full(n, np.nan)
    v3 = np.full(n, np.nan)
    c1[BAR_1M:] = close[:-BAR_1M]
    c2[2 * BAR_1M :] = close[: -2 * BAR_1M]
    c3[3 * BAR_1M :] = close[: -3 * BAR_1M]
    v1[BAR_1M:] = vol[:-BAR_1M]
    v2[2 * BAR_1M :] = vol[: -2 * BAR_1M]
    v3[3 * BAR_1M :] = vol[: -3 * BAR_1M]

    finite = (
        np.isfinite(c0)
        & np.isfinite(c1)
        & np.isfinite(c2)
        & np.isfinite(c3)
        & np.isfinite(v0)
        & np.isfinite(v1)
        & np.isfinite(v2)
        & np.isfinite(v3)
    )
    up4 = finite & (c0 > c1) & (c1 > c2) & (c2 > c3)
    dn4 = finite & (c0 < c1) & (c1 < c2) & (c2 < c3)
    move_up = np.zeros(n, dtype=np.float64)
    move_dn = np.zeros(n, dtype=np.float64)
    ok_m = finite & (c3 > 0)
    move_up[ok_m] = (c0[ok_m] - c3[ok_m]) / c3[ok_m] * 1e4
    move_dn[ok_m] = (c3[ok_m] - c0[ok_m]) / c3[ok_m] * 1e4
    # recent 2 bars vol vs prior 2
    vol_recent = v0 + v1
    vol_prior = v2 + v3
    dry = finite & (vol_prior > 1e-12) & (vol_recent <= PV_VOL_RATIO * vol_prior)

    b10 = rolling_sum(chunk.print_buy_qty, W_10S)
    s10 = rolling_sum(chunk.print_sell_qty, W_10S)
    v10 = b10 + s10
    buy_r = np.zeros(n, dtype=np.float64)
    np.divide(b10, v10, out=buy_r, where=v10 > 1e-12)

    # uptrend exhaustion → short on sell flow; downtrend → long on buy flow
    short_hit = up4 & (move_up >= PV_MOVE_BP) & dry & (buy_r <= (1.0 - PV_FLOW))
    long_hit = dn4 & (move_dn >= PV_MOVE_BP) & dry & (buy_r >= PV_FLOW)
    warm = BAR_1M * PV_BARS + W_10S
    short_hit[:warm] = False
    long_hit[:warm] = False
    # fire only on bar completion ticks to avoid spam before cooldown
    bar_end = (np.arange(n) % BAR_1M) == (BAR_1M - 1)
    short_hit &= bar_end
    long_hit &= bar_end
    raw[long_hit] = 1.0
    raw[short_hit] = -1.0
    return apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)


@register_feature("micro_alpha_v5")
def compute_micro_alpha_v5(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    # vwap_dev_rev retired from auto-reg: Stage1-pass but Stage2-weak duplicate of
    # vwap_overheat_combo; frees max_hyps=6 slots for stronger candidates.
    return {
        "whale_flow_10s": _whale_flow(chunk),
        "vacuum_snapback": _vacuum_snapback(chunk),
        "pv_divergence_1m": _pv_divergence_1m(chunk),
    }


__all__ = [
    "compute_micro_alpha_v5",
    "COOLDOWN_S",
    "W_10S",
    "W_15M",
    "W_1M",
    "W_30M",
    "WHALE_SIZE_BTC",
]
