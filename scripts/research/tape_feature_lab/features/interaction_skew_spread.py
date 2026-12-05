# -*- coding: utf-8 -*-
"""micro_skew_bp × spread_bp interaction features."""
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


@register_feature("interaction_skew_spread")
def compute_interaction_skew_spread(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    # skew_x_spread / skew_over_spread retired: Stage1 OOS-identical to micro_skew_bp
    skew = chunk.micro_skew_bp
    sp = chunk.spread_bp
    return {
        "micro_skew_bp": skew.copy(),
        "spread_bp": sp.copy(),
    }
