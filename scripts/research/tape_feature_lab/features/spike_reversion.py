# -*- coding: utf-8 -*-
"""Spike mean-reversion vs continuation after mid jumps."""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False


from typing import Dict

import numpy as np

from scripts.research.tape_feature_lab.features import register_feature
from scripts.research.tape_feature_lab.loaders import TapeChunk


@register_feature("spike_reversion")
def compute_spike_reversion(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    mid = chunk.mid
    n = chunk.n
    # 1s (~5 ticks) mid return in bp
    lag = 5
    ret_1s = np.full(n, np.nan, dtype=np.float64)
    if n > lag:
        ret_1s[lag:] = (mid[lag:] - mid[:-lag]) / mid[:-lag] * 1e4

    # Spike magnitude
    abs_spike = np.abs(ret_1s)
    # Forward continuation proxy measured from past spike (causal feature):
    # sign(ret_1s) * subsequent 1s return (uses only past+current for ret_1s;
    # subsequent path is NOT included — we use accel of last 1s vs prior 1s)
    lag2 = 10
    ret_prior = np.full(n, np.nan, dtype=np.float64)
    if n > lag2:
        ret_prior[lag2:] = (mid[lag2 - lag : n - lag] - mid[: n - lag2]) / mid[: n - lag2] * 1e4
    # continuation score: same-sign acceleration of recent returns
    cont = ret_1s * np.sign(ret_prior)
    # reversion score: opposite of continuation
    rev = -cont

    # Spike flag intensity (bp)
    spike_bp = abs_spike
    return {
        "mid_ret_1s_bp": ret_1s,
        "spike_abs_1s_bp": spike_bp,
        "spike_continuation_score": cont,
        "spike_reversion_score": rev,
    }
