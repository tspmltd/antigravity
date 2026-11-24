# -*- coding: utf-8 -*-
"""Experience-rule setups: taker trend + 1m pullback/breakdown/dryup bounce.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
All signals causal (past windows only). Idle = 0.0. Cooldown >= 60s.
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
    rolling_sum,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk

# 200ms ticks
TICK_S = 0.2
W_10S = 50
W_30S = 150
BASE_15M = 4500  # 15 min
BAR_1M = 300  # 1 minute
COOLDOWN_S = 60.0
VR_TH = 3.0
IMB_TH = 0.85
SPREAD_MAX = 2.0
TREND_CUM_BP = 8.0
DROP_BP = 10.0
DRYUP_FRAC = 0.30


def _build_1m_bars(
    mid: np.ndarray,
    buy_q: np.ndarray,
    sell_q: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Causal 1m OHLC + volumes. Arrays length = n_bars; end_idx[k] = last tick of bar k."""
    n = len(mid)
    n_bars = n // BAR_1M
    if n_bars <= 0:
        z = np.zeros(0, dtype=np.float64)
        return z, z, z, z, z, z, np.zeros(0, dtype=np.int64)
    o = np.empty(n_bars, dtype=np.float64)
    h = np.empty(n_bars, dtype=np.float64)
    l = np.empty(n_bars, dtype=np.float64)
    c = np.empty(n_bars, dtype=np.float64)
    bv = np.empty(n_bars, dtype=np.float64)
    sv = np.empty(n_bars, dtype=np.float64)
    end = np.empty(n_bars, dtype=np.int64)
    for k in range(n_bars):
        a = k * BAR_1M
        b = a + BAR_1M
        seg = mid[a:b]
        o[k] = seg[0]
        h[k] = float(np.max(seg))
        l[k] = float(np.min(seg))
        c[k] = seg[-1]
        bv[k] = float(np.sum(buy_q[a:b]))
        sv[k] = float(np.sum(sell_q[a:b]))
        end[k] = b - 1
    return o, h, l, c, bv, sv, end


@register_feature("experience_setups")
def compute_experience_setups(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    n = chunk.n
    mid = chunk.mid
    buy_q = chunk.print_buy_qty
    sell_q = chunk.print_sell_qty
    tot = buy_q + sell_q

    # ---- taker_trend_10s (+ sp2) ----
    b10 = rolling_sum(buy_q, W_10S)
    s10 = rolling_sum(sell_q, W_10S)
    v10 = b10 + s10
    imb10 = np.zeros(n, dtype=np.float64)
    np.divide(np.abs(b10 - s10), v10, out=imb10, where=v10 > 1e-12)
    signed10 = np.sign(b10 - s10)
    base = rolling_mean(tot, BASE_15M)
    expected = base * float(W_10S)
    vr = np.zeros(n, dtype=np.float64)
    ready = np.isfinite(base) & (base > 1e-12)
    np.divide(v10, expected, out=vr, where=ready & (expected > 1e-12))

    raw_tt = np.zeros(n, dtype=np.float64)
    hit = ready & (vr >= VR_TH) & (imb10 >= IMB_TH) & (signed10 != 0) & (v10 > 0)
    hit[: W_10S - 1] = False
    raw_tt[hit] = signed10[hit]
    taker_trend_10s = apply_event_cooldown(raw_tt, chunk.wall_ms, COOLDOWN_S)

    raw_sp = np.zeros(n, dtype=np.float64)
    hit_sp = hit & (chunk.spread_bp <= SPREAD_MAX) & np.isfinite(chunk.spread_bp)
    raw_sp[hit_sp] = signed10[hit_sp]
    taker_trend_10s_sp2 = apply_event_cooldown(raw_sp, chunk.wall_ms, COOLDOWN_S)

    # ---- 1m bar setups ----
    o, h, l, c, bv, sv, end = _build_1m_bars(mid, buy_q, sell_q)
    n_bars = len(c)
    raw_pb = np.zeros(n, dtype=np.float64)
    raw_bd = np.zeros(n, dtype=np.float64)
    raw_du = np.zeros(n, dtype=np.float64)

    # short-window taker for breakdown confirmation
    v10_tot = v10
    v30_mean = rolling_mean(tot, W_30S * 10)  # ~5 min baseline for short surge
    buy10 = b10
    sell10 = s10

    if n_bars >= 6:
        ret_bp = np.zeros(n_bars, dtype=np.float64)
        np.divide(c - o, o, out=ret_bp, where=o > 0)
        ret_bp *= 1e4
        bar_vol = bv + sv

        for k in range(5, n_bars):
            i_end = int(end[k])
            # --- first_pullback_1m ---
            # prior 3 bars trend (k-4..k-2), pullback bar k-1, resume on bar k
            for trend_sign in (1.0, -1.0):
                ok_trend = True
                cum = 0.0
                for j in range(k - 4, k - 1):  # 3 bars; j-1 >= k-5 >= 0
                    cum += ret_bp[j]
                    if trend_sign > 0:
                        if not (h[j] >= h[j - 1] - 1e-9 and l[j] >= l[j - 1] - 1e-9):
                            ok_trend = False
                            break
                    else:
                        if not (h[j] <= h[j - 1] + 1e-9 and l[j] <= l[j - 1] + 1e-9):
                            ok_trend = False
                            break
                if not ok_trend or abs(cum) < TREND_CUM_BP:
                    continue
                if np.sign(cum) != trend_sign:
                    continue
                pb = ret_bp[k - 1]
                if trend_sign > 0 and not (
                    pb < 0 and bar_vol[k - 1] <= bar_vol[k - 2] * 0.85 + 1e-12
                ):
                    continue
                if trend_sign < 0 and not (
                    pb > 0 and bar_vol[k - 1] <= bar_vol[k - 2] * 0.85 + 1e-12
                ):
                    continue
                if trend_sign > 0 and ret_bp[k] > 0 and c[k] > c[k - 1]:
                    raw_pb[i_end] = trend_sign * max(abs(cum) / 10.0, 1.0)
                elif trend_sign < 0 and ret_bp[k] < 0 and c[k] < c[k - 1]:
                    raw_pb[i_end] = trend_sign * max(abs(cum) / 10.0, 1.0)

            # --- bar_breakdown_1m ---
            down3 = (
                h[k - 1] < h[k - 2] < h[k - 3]
                and l[k - 1] < l[k - 2] < l[k - 3]
            )
            up3 = (
                h[k - 1] > h[k - 2] > h[k - 3]
                and l[k - 1] > l[k - 2] > l[k - 3]
            )
            surge = False
            if np.isfinite(v30_mean[i_end]) and v30_mean[i_end] > 1e-12:
                surge = v10_tot[i_end] >= 2.0 * v30_mean[i_end] * float(W_10S)
            if down3 and surge and c[k] < l[k - 1] and sell10[i_end] > buy10[i_end]:
                raw_bd[i_end] = -1.0 * max(abs(ret_bp[k]), 1.0)
            if up3 and surge and c[k] > h[k - 1] and buy10[i_end] > sell10[i_end]:
                raw_bd[i_end] = 1.0 * max(abs(ret_bp[k]), 1.0)

            # --- volume_dryup_bounce ---
            for look in (1, 2, 3):
                if k - look < 0:
                    continue
                move = (
                    (c[k - 1] - c[k - look]) / c[k - look] * 1e4
                    if c[k - look] > 0
                    else 0.0
                )
                if abs(move) < DROP_BP:
                    continue
                if move < 0:
                    peak_adv = float(np.max(sv[k - look : k]))
                    recent_adv = float(sv[k - 1])
                    reverse_ok = (ret_bp[k] > 0) and (buy10[i_end] > sell10[i_end])
                    side = 1.0
                else:
                    peak_adv = float(np.max(bv[k - look : k]))
                    recent_adv = float(bv[k - 1])
                    reverse_ok = (ret_bp[k] < 0) and (sell10[i_end] > buy10[i_end])
                    side = -1.0
                if peak_adv <= 1e-12:
                    continue
                if recent_adv > DRYUP_FRAC * peak_adv:
                    continue
                if reverse_ok:
                    raw_du[i_end] = side * max(abs(move) / 10.0, 1.0)
                    break

    first_pullback_1m = apply_event_cooldown(raw_pb, chunk.wall_ms, COOLDOWN_S)
    bar_breakdown_1m = apply_event_cooldown(raw_bd, chunk.wall_ms, COOLDOWN_S)
    volume_dryup_bounce = apply_event_cooldown(raw_du, chunk.wall_ms, COOLDOWN_S)

    return {
        "taker_trend_10s": taker_trend_10s,
        "taker_trend_10s_sp2": taker_trend_10s_sp2,
        "first_pullback_1m": first_pullback_1m,
        "bar_breakdown_1m": bar_breakdown_1m,
        "volume_dryup_bounce": volume_dryup_bounce,
    }
