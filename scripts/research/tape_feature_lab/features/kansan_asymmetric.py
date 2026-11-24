# -*- coding: utf-8 -*-
"""閑散ショート抑制 + taker_trend long/short asymmetric splits.

quiet_drift_long retired (72h threshold sweep 0/48 user_gate; Stage1 no fire).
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
    rolling_mean,
    rolling_std,
    rolling_sum,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk

# 200ms ticks
W_5S = 25
W_10S = 50
W_5M = 1500
W_15M = 4500
BASE_60M = 18000  # retained for tests / quiet-regime diagnostics
COOLDOWN_S = 60.0
TREND_VR = 2.0
TREND_IMB = 0.85
SHORT_VR = 4.0


@register_feature("kansan_asymmetric")
def compute_kansan_asymmetric(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    n = chunk.n
    buy_q = chunk.print_buy_qty
    sell_q = chunk.print_sell_qty
    tot = buy_q + sell_q
    mid = chunk.mid
    wall = chunk.wall_ms

    base_15 = rolling_mean(tot, W_15M)
    b10 = rolling_sum(buy_q, W_10S)
    s10 = rolling_sum(sell_q, W_10S)
    v10 = b10 + s10

    # realized vol for short permission
    mid_ret1 = np.zeros(n, dtype=np.float64)
    mid_ret1[1:] = np.where(
        mid[:-1] > 0, (mid[1:] - mid[:-1]) / mid[:-1] * 1e4, 0.0
    )
    vol5 = rolling_std(mid_ret1, W_5M)
    vol15 = rolling_std(mid_ret1, W_15M)

    # ---- kansan_no_short_trend / long-short splits ----
    expected10 = base_15 * float(W_10S)
    vr10 = np.zeros(n, dtype=np.float64)
    ready15 = np.isfinite(base_15) & (base_15 > 1e-12) & (expected10 > 1e-12)
    np.divide(v10, expected10, out=vr10, where=ready15)
    imb10 = np.zeros(n, dtype=np.float64)
    np.divide(np.abs(b10 - s10), v10, out=imb10, where=v10 > 1e-12)
    signed10 = np.sign(b10 - s10)
    base_hit = (
        ready15
        & (vr10 >= TREND_VR)
        & (imb10 >= TREND_IMB)
        & (signed10 != 0)
        & (v10 > 0)
    )
    base_hit[: W_10S - 1] = False
    base_hit[: W_15M - 1] = False

    high_vol = (
        np.isfinite(vol5)
        & np.isfinite(vol15)
        & (vol15 > 1e-12)
        & (vol5 >= vol15)
    )
    short_ok = (vr10 >= SHORT_VR) | high_vol

    raw_kns = np.zeros(n, dtype=np.float64)
    long_hit = base_hit & (signed10 > 0)
    short_hit = base_hit & (signed10 < 0) & short_ok
    raw_kns[long_hit] = 1.0
    raw_kns[short_hit] = -1.0
    kansan_no_short_trend = apply_event_cooldown(raw_kns, wall, COOLDOWN_S)

    # ---- vr20/imb85 long & short splits ----
    hit_vr20 = (
        ready15
        & (vr10 >= 2.0)
        & (imb10 >= 0.85)
        & (signed10 != 0)
        & (v10 > 0)
    )
    hit_vr20[: W_10S - 1] = False
    hit_vr20[: W_15M - 1] = False

    raw_long = np.zeros(n, dtype=np.float64)
    raw_short = np.zeros(n, dtype=np.float64)
    raw_long[hit_vr20 & (signed10 > 0)] = 1.0
    raw_short[hit_vr20 & (signed10 < 0)] = -1.0
    taker_trend_10s_vr20_imb85_long = apply_event_cooldown(raw_long, wall, COOLDOWN_S)
    taker_trend_10s_vr20_imb85_short = apply_event_cooldown(raw_short, wall, COOLDOWN_S)

    return {
        "kansan_no_short_trend": kansan_no_short_trend,
        "taker_trend_10s_vr20_imb85_long": taker_trend_10s_vr20_imb85_long,
        "taker_trend_10s_vr20_imb85_short": taker_trend_10s_vr20_imb85_short,
    }
