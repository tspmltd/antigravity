# -*- coding: utf-8 -*-
"""Prints flow features: signed qty / count / imbalance over 1s/3s/10s."""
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

# 200ms ticks
WINS = {"1s": 5, "3s": 15, "10s": 50}


@register_feature("flow_prints")
def compute_flow_prints(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    buy_q = chunk.print_buy_qty
    sell_q = chunk.print_sell_qty
    buy_n = chunk.print_buy_n
    sell_n = chunk.print_sell_n
    signed_q = buy_q - sell_q
    signed_n = buy_n - sell_n
    out: Dict[str, np.ndarray] = {}
    for tag, w in WINS.items():
        sq = rolling_sum(signed_q, w)
        sn = rolling_sum(signed_n, w)
        # print_imbalance_* retired: Stage1 OOS-identical duplicate of print_signed_qty_*
        out[f"print_signed_qty_{tag}"] = sq
        out[f"print_signed_cnt_{tag}"] = sn
    return out
