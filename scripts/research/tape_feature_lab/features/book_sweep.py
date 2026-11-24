# -*- coding: utf-8 -*-
"""Book-sweep / touch-pierce momentum (event-fired).

Detects one-sided print bursts that move mid through the prior touch while
micro_skew and opposing depth fail to refill immediately.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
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
    flow_imbalance,
    rolling_mean,
    rolling_sum,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk

FLOW_W = 15  # 3s
QTY_BURST_MULT = 3.0  # vs 60s mean qty
BASE_QTY = 300  # 60s
MID_LAG = 5  # 1s mid move
SKEW_TH = 0.15  # bp same-direction micro_skew
DEPTH_DROP_FRAC = 0.15
COOLDOWN_S = 45.0


@register_feature("book_sweep")
def compute_book_sweep(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    n = chunk.n
    mid = chunk.mid
    buy_q3 = rolling_sum(chunk.print_buy_qty, FLOW_W)
    sell_q3 = rolling_sum(chunk.print_sell_qty, FLOW_W)
    tot3 = buy_q3 + sell_q3
    imb = flow_imbalance(chunk.print_buy_qty, chunk.print_sell_qty, FLOW_W)
    mu_qty = rolling_mean(chunk.print_buy_qty + chunk.print_sell_qty, BASE_QTY)
    expected = mu_qty * float(FLOW_W)

    mid_ret = np.zeros(n, dtype=np.float64)
    if n > MID_LAG:
        mid_ret[MID_LAG:] = (
            (mid[MID_LAG:] - mid[:-MID_LAG]) / np.maximum(mid[:-MID_LAG], 1e-12) * 1e4
        )

    # prior touch (previous tick)
    prev_bb = np.roll(chunk.bb, 1)
    prev_ba = np.roll(chunk.ba, 1)
    prev_bb[0] = np.nan
    prev_ba[0] = np.nan
    # pierce: mid crosses prior ask on buy aggression / prior bid on sell
    pierce_up = np.isfinite(prev_ba) & (mid > prev_ba) & (buy_q3 > sell_q3)
    pierce_dn = np.isfinite(prev_bb) & (mid < prev_bb) & (sell_q3 > buy_q3)

    # opposing depth not refilling: ask depth down on up-sweep / bid depth down on dn
    prev_ask_d = np.roll(chunk.ask_depth5, 1)
    prev_bid_d = np.roll(chunk.bid_depth5, 1)
    prev_ask_d[0] = np.nan
    prev_bid_d[0] = np.nan
    ask_drop = np.isfinite(prev_ask_d) & (prev_ask_d > 1e-9) & (
        (prev_ask_d - chunk.ask_depth5) / prev_ask_d >= DEPTH_DROP_FRAC
    )
    bid_drop = np.isfinite(prev_bid_d) & (prev_bid_d > 1e-9) & (
        (prev_bid_d - chunk.bid_depth5) / prev_bid_d >= DEPTH_DROP_FRAC
    )

    skew = chunk.micro_skew_bp
    burst = np.isfinite(expected) & (expected > 1e-12) & (tot3 >= QTY_BURST_MULT * expected)

    raw = np.zeros(n, dtype=np.float64)
    up = (
        pierce_up
        & burst
        & (mid_ret > 0)
        & (imb >= 0.5)
        & (skew >= SKEW_TH)
        & ask_drop
    )
    dn = (
        pierce_dn
        & burst
        & (mid_ret < 0)
        & (imb <= -0.5)
        & (skew <= -SKEW_TH)
        & bid_drop
    )
    raw[up] = np.abs(imb[up]) * np.maximum(mid_ret[up], 0.0)
    raw[dn] = -np.abs(imb[dn]) * np.maximum(-mid_ret[dn], 0.0)

    fired = apply_event_cooldown(raw, chunk.wall_ms, COOLDOWN_S)
    return {
        "book_sweep_3s": fired,
    }
