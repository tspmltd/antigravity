# -*- coding: utf-8 -*-
"""Range breakout confirmed by same-direction print flow (event-fired).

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
    prior_window_max,
    prior_window_min,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk

# 200ms ticks
RANGE_WINS = {"60s": 300, "300s": 1500, "900s": 4500}
FLOW_W = 50  # 10s confirmation window
FLOW_W_FAST = 15  # 3s
IMB_TH = 0.55
COOLDOWN_S = {"60s": 60.0, "300s": 120.0, "900s": 180.0}


@register_feature("breakout_flow")
def compute_breakout_flow(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    n = chunk.n
    mid = chunk.mid
    imb10 = flow_imbalance(chunk.print_buy_qty, chunk.print_sell_qty, FLOW_W)
    imb3 = flow_imbalance(chunk.print_buy_qty, chunk.print_sell_qty, FLOW_W_FAST)
    # require both short windows agree in sign when both meaningful
    flow_sign = np.sign(imb10)
    agree = (np.sign(imb3) == flow_sign) | (np.abs(imb3) < 1e-12)
    flow_ok_up = (imb10 >= IMB_TH) & agree
    flow_ok_dn = (imb10 <= -IMB_TH) & agree

    out: Dict[str, np.ndarray] = {}
    for tag, w in RANGE_WINS.items():
        hi = prior_window_max(mid, w)
        lo = prior_window_min(mid, w)
        raw = np.zeros(n, dtype=np.float64)
        brk_up = np.isfinite(hi) & (mid > hi) & flow_ok_up
        brk_dn = np.isfinite(lo) & (mid < lo) & flow_ok_dn
        # intensity: break distance in bp * |imb|
        dist_up = np.zeros(n, dtype=np.float64)
        dist_dn = np.zeros(n, dtype=np.float64)
        np.divide(mid - hi, hi, out=dist_up, where=np.isfinite(hi) & (hi > 0))
        np.divide(lo - mid, lo, out=dist_dn, where=np.isfinite(lo) & (lo > 0))
        raw[brk_up] = dist_up[brk_up] * 1e4 * np.maximum(np.abs(imb10[brk_up]), IMB_TH)
        raw[brk_dn] = -dist_dn[brk_dn] * 1e4 * np.maximum(np.abs(imb10[brk_dn]), IMB_TH)
        out[f"breakout_flow_{tag}"] = apply_event_cooldown(
            raw, chunk.wall_ms, COOLDOWN_S[tag]
        )
    return out
