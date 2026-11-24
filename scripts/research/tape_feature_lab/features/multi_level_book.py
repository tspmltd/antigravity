# -*- coding: utf-8 -*-
"""Multi-level book change / wall vanish / replenish proxy from top5 depth."""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False


from typing import Dict

import numpy as np

from scripts.research.tape_feature_lab.features import register_feature
from scripts.research.tape_feature_lab.features._util import rolling_sum
from scripts.research.tape_feature_lab.loaders import TapeChunk


@register_feature("multi_level_book")
def compute_multi_level_book(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    bid = chunk.bid_depth5
    ask = chunk.ask_depth5
    n = chunk.n
    d_bid = np.full(n, np.nan, dtype=np.float64)
    d_ask = np.full(n, np.nan, dtype=np.float64)
    if n > 1:
        d_bid[1:] = bid[1:] - bid[:-1]
        d_ask[1:] = ask[1:] - ask[:-1]

    # 3s windows (~15 ticks)
    w = 15
    bid_chg = rolling_sum(np.nan_to_num(d_bid, nan=0.0), w)
    ask_chg = rolling_sum(np.nan_to_num(d_ask, nan=0.0), w)
    # wall vanish: large negative depth change relative to level
    vanish_bid = np.where(bid > 1e-9, -np.minimum(d_bid, 0.0) / bid, 0.0)
    vanish_ask = np.where(ask > 1e-9, -np.minimum(d_ask, 0.0) / ask, 0.0)
    vanish = rolling_sum(np.nan_to_num(vanish_bid + vanish_ask, nan=0.0), w)
    # replenish proxy: positive refill vs traded (use abs negative as traded proxy)
    refill = np.maximum(d_bid, 0.0) + np.maximum(d_ask, 0.0)
    traded = (-np.minimum(d_bid, 0.0)) + (-np.minimum(d_ask, 0.0))
    refill_s = rolling_sum(refill, w)
    traded_s = rolling_sum(traded, w)
    replenish = np.divide(
        refill_s, traded_s, out=np.zeros_like(refill_s), where=traded_s > 1e-12
    )
    imbalance_depth = np.where(
        (bid + ask) > 1e-12, (bid - ask) / (bid + ask), 0.0
    )
    return {
        "book_bid_depth5_chg_3s": bid_chg,
        "book_ask_depth5_chg_3s": ask_chg,
        "book_wall_vanish_3s": vanish,
        "book_replenish_proxy_3s": replenish,
        "book_depth_imbalance": imbalance_depth,
    }
