# -*- coding: utf-8 -*-
"""Multi-horizon mid realized volatility (2s / 10s / 60s)."""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False


from typing import Dict

import numpy as np

from scripts.research.tape_feature_lab.features import register_feature
from scripts.research.tape_feature_lab.features._util import rolling_std
from scripts.research.tape_feature_lab.loaders import TapeChunk

# 200ms ticks
WINS = {"2s": 10, "10s": 50, "60s": 300}


@register_feature("multi_horizon_vol")
def compute_multi_horizon_vol(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    mid = chunk.mid
    n = chunk.n
    r = np.full(n, np.nan, dtype=np.float64)
    if n > 1:
        r[1:] = np.diff(mid) / mid[:-1] * 1e4  # bp tick returns
    out: Dict[str, np.ndarray] = {}
    for tag, w in WINS.items():
        out[f"mid_realized_vol_{tag}"] = rolling_std(np.nan_to_num(r, nan=0.0), w)
    return out
