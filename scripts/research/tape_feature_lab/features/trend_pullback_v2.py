# -*- coding: utf-8 -*-
"""Trend / pullback / accel / spread-heal features (v2) for maker_patient volume.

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
    rolling_max,
    rolling_sum,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk

TICK_S = 0.2
W_3S = 15
W_5S = 25
W_10S = 50
W_15S = 75
W_20S = 100
W_30S = 150
BASE_15M = 4500
COOLDOWN_S = 60.0


def _taker_windows(
    buy_q: np.ndarray,
    sell_q: np.ndarray,
    tot: np.ndarray,
    base: np.ndarray,
    win: int,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return vr, imb, signed, buy_sum, sell_sum for window `win` ticks."""
    n = len(buy_q)
    b = rolling_sum(buy_q, win)
    s = rolling_sum(sell_q, win)
    v = b + s
    imb = np.zeros(n, dtype=np.float64)
    np.divide(np.abs(b - s), v, out=imb, where=v > 1e-12)
    signed = np.sign(b - s)
    expected = base * float(win)
    vr = np.zeros(n, dtype=np.float64)
    ready = np.isfinite(base) & (base > 1e-12) & np.isfinite(expected) & (expected > 1e-12)
    np.divide(v, expected, out=vr, where=ready)
    vr[: win - 1] = 0.0
    imb[: win - 1] = 0.0
    signed[: win - 1] = 0.0
    return vr, imb, signed, b, s


def _hit_mask(
    vr: np.ndarray,
    imb: np.ndarray,
    signed: np.ndarray,
    *,
    vr_th: float,
    imb_th: float,
    win: int,
) -> np.ndarray:
    hit = (vr >= vr_th) & (imb >= imb_th) & (signed != 0)
    hit[: win - 1] = False
    return hit


@register_feature("trend_pullback_v2")
def compute_trend_pullback_v2(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    n = chunk.n
    buy_q = chunk.print_buy_qty
    sell_q = chunk.print_sell_qty
    tot = buy_q + sell_q
    mid = chunk.mid
    spread = chunk.spread_bp
    base = rolling_mean(tot, BASE_15M)

    # ---- volume-relaxed taker trends ----
    vr10, imb10, s10, b10, sell10 = _taker_windows(buy_q, sell_q, tot, base, W_10S)
    vr15, imb15, s15, b15, sell15 = _taker_windows(buy_q, sell_q, tot, base, W_15S)

    raw_a = np.zeros(n, dtype=np.float64)
    hit_a = _hit_mask(vr10, imb10, s10, vr_th=2.5, imb_th=0.80, win=W_10S)
    raw_a[hit_a] = s10[hit_a]
    taker_trend_10s_vr25_imb80 = apply_event_cooldown(raw_a, chunk.wall_ms, COOLDOWN_S)

    raw_b = np.zeros(n, dtype=np.float64)
    hit_b = _hit_mask(vr15, imb15, s15, vr_th=2.5, imb_th=0.80, win=W_15S)
    raw_b[hit_b] = s15[hit_b]
    taker_trend_15s_vr25_imb80 = apply_event_cooldown(raw_b, chunk.wall_ms, COOLDOWN_S)

    raw_c = np.zeros(n, dtype=np.float64)
    hit_c = _hit_mask(vr10, imb10, s10, vr_th=2.0, imb_th=0.85, win=W_10S)
    raw_c[hit_c] = s10[hit_c]
    taker_trend_10s_vr20_imb85 = apply_event_cooldown(raw_c, chunk.wall_ms, COOLDOWN_S)

    # ---- surge_pullback_10s / 20s ----
    # Strong trend in past 15–30s (exclude very recent), then shallow mid pullback.
    vr30, imb30, s30, b30, sell30 = _taker_windows(buy_q, sell_q, tot, base, W_30S)
    hit_surge15 = _hit_mask(vr15, imb15, s15, vr_th=2.5, imb_th=0.80, win=W_15S)
    hit_surge30 = _hit_mask(vr30, imb30, s30, vr_th=2.5, imb_th=0.80, win=W_30S)
    surge_signed = np.zeros(n, dtype=np.float64)
    surge_signed[hit_surge15] = s15[hit_surge15]
    # prefer 30s if both
    surge_signed[hit_surge30] = s30[hit_surge30]
    surge_vol = np.zeros(n, dtype=np.float64)
    surge_vol[hit_surge15] = (b15 + sell15)[hit_surge15]
    surge_vol[hit_surge30] = (b30 + sell30)[hit_surge30]

    # Carry last surge forward (one O(n) pass), then index at t-exclude
    carry_s = np.zeros(n, dtype=np.float64)
    carry_v = np.zeros(n, dtype=np.float64)
    carry_i = np.full(n, -1, dtype=np.int64)
    cur_s = 0.0
    cur_v = 0.0
    cur_i = -1
    for i in range(n):
        if surge_signed[i] != 0.0:
            cur_s = float(surge_signed[i])
            cur_v = float(surge_vol[i])
            cur_i = i
        carry_s[i] = cur_s
        carry_v[i] = cur_v
        carry_i[i] = cur_i

    def _prior_surge(exclude_ticks: int) -> Tuple[np.ndarray, np.ndarray]:
        prior_s = np.zeros(n, dtype=np.float64)
        prior_v = np.zeros(n, dtype=np.float64)
        if exclude_ticks <= 0:
            return carry_s.copy(), carry_v.copy()
        idx = np.arange(n)
        j = idx - exclude_ticks
        valid = j >= 0
        jj = np.clip(j, 0, n - 1)
        age_ok = (jj - carry_i[jj] <= W_30S) & (carry_i[jj] >= 0) & (carry_i[jj] <= jj)
        ok = valid & age_ok
        prior_s[ok] = carry_s[jj[ok]]
        prior_v[ok] = carry_v[jj[ok]]
        return prior_s, prior_v

    # mid change over pullback windows
    mid_ret_3s = np.zeros(n, dtype=np.float64)
    mid_ret_10s = np.zeros(n, dtype=np.float64)
    valid3 = mid[W_3S:] > 0
    mid_ret_3s[W_3S:] = np.where(
        valid3, (mid[W_3S:] - mid[:-W_3S]) / mid[:-W_3S] * 1e4, 0.0
    )
    valid10 = mid[W_10S:] > 0
    mid_ret_10s[W_10S:] = np.where(
        valid10, (mid[W_10S:] - mid[:-W_10S]) / mid[:-W_10S] * 1e4, 0.0
    )

    # reverse flow in last 5s
    b5 = rolling_sum(buy_q, W_5S)
    s5 = rolling_sum(sell_q, W_5S)

    def _pullback_raw(exclude_ticks: int, ret_arr: np.ndarray) -> np.ndarray:
        prior_s, prior_v = _prior_surge(exclude_ticks)
        raw = np.zeros(n, dtype=np.float64)
        against = -prior_s * ret_arr  # >0 ⇒ mid moved against trend
        pull_ok = (against >= 1.0) & (against <= 4.0) & (prior_s != 0.0)
        rev = np.where(prior_s > 0, s5, b5)
        vol_ok = (prior_v > 1e-12) & (rev <= prior_v * 0.85 + 1e-12)
        fire = pull_ok & vol_ok
        fire[: max(W_30S, exclude_ticks) + 1] = False
        raw[fire] = prior_s[fire]
        return raw

    raw_pb10 = _pullback_raw(W_10S, mid_ret_10s)
    raw_pb10_b = _pullback_raw(W_3S, mid_ret_3s)
    raw_pb10 = np.where(raw_pb10 != 0, raw_pb10, raw_pb10_b)
    surge_pullback_10s = apply_event_cooldown(raw_pb10, chunk.wall_ms, COOLDOWN_S)

    raw_pb20 = _pullback_raw(W_20S, mid_ret_10s)
    surge_pullback_20s = apply_event_cooldown(raw_pb20, chunk.wall_ms, COOLDOWN_S)

    # ---- flow_accel_10s ----
    # v10 >= 2.5x 15m avg AND v10 >= 1.5x prior 10s (t-20..t-10) AND imb>=0.80
    v10 = b10 + sell10
    v_prior = np.zeros(n, dtype=np.float64)
    v_prior[W_10S:] = v10[:-W_10S]  # window ending 10s ago
    expected10 = base * float(W_10S)
    ready = np.isfinite(base) & (base > 1e-12)
    vr_now = np.zeros(n, dtype=np.float64)
    np.divide(v10, expected10, out=vr_now, where=ready & (expected10 > 1e-12))
    accel = np.zeros(n, dtype=np.float64)
    np.divide(v10, v_prior, out=accel, where=v_prior > 1e-12)
    raw_fa = np.zeros(n, dtype=np.float64)
    hit_fa = (
        ready
        & (vr_now >= 2.5)
        & (accel >= 1.5)
        & (imb10 >= 0.80)
        & (s10 != 0)
        & (v10 > 0)
    )
    hit_fa[: W_10S * 2 - 1] = False
    raw_fa[hit_fa] = s10[hit_fa]
    flow_accel_10s = apply_event_cooldown(raw_fa, chunk.wall_ms, COOLDOWN_S)

    # ---- spread_heal_flow_10s ----
    # spread > 2.5 in last 10s, now <= 2.0, 5s imb >= 0.80
    wide = np.isfinite(spread) & (spread > 2.5)
    # any wide in past 10s (causal): rolling max of wide.astype
    wide_f = wide.astype(np.float64)
    wide_recent = rolling_max(wide_f, W_10S) > 0.5
    now_ok = np.isfinite(spread) & (spread <= 2.0)
    v5 = b5 + s5
    imb5 = np.zeros(n, dtype=np.float64)
    np.divide(np.abs(b5 - s5), v5, out=imb5, where=v5 > 1e-12)
    signed5 = np.sign(b5 - s5)
    raw_sh = np.zeros(n, dtype=np.float64)
    hit_sh = wide_recent & now_ok & (imb5 >= 0.80) & (signed5 != 0) & (v5 > 0)
    hit_sh[: W_10S - 1] = False
    raw_sh[hit_sh] = signed5[hit_sh]
    spread_heal_flow_10s = apply_event_cooldown(raw_sh, chunk.wall_ms, COOLDOWN_S)

    return {
        "taker_trend_10s_vr25_imb80": taker_trend_10s_vr25_imb80,
        "taker_trend_15s_vr25_imb80": taker_trend_15s_vr25_imb80,
        "taker_trend_10s_vr20_imb85": taker_trend_10s_vr20_imb85,
        "surge_pullback_10s": surge_pullback_10s,
        "surge_pullback_20s": surge_pullback_20s,
        "flow_accel_10s": flow_accel_10s,
        "spread_heal_flow_10s": spread_heal_flow_10s,
    }
