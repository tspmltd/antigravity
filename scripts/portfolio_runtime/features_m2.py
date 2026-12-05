# -*- coding: utf-8 -*-
"""M2-only feature subset (import feature fns; does not edit tape_feature_lab)."""
from __future__ import annotations

from typing import Dict

import numpy as np

from scripts.research.tape_feature_lab.features.breakout_flow import compute_breakout_flow
from scripts.research.tape_feature_lab.features.proverb_setups import compute_proverb_setups
from scripts.research.tape_feature_lab.features.kansan_asymmetric import compute_kansan_asymmetric
from scripts.research.tape_feature_lab.loaders import TapeChunk

# Features required by TF M2 three strategies only
M2_FEATURE_NAMES = (
    "overheat_stall_rev",
    "breakout_flow_900s",
    "taker_trend_10s_vr20_imb85_long",
)


def compute_m2_features(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    out: Dict[str, np.ndarray] = {}
    if "overheat_stall_rev" in M2_FEATURE_NAMES:
        prov = compute_proverb_setups(chunk)
        out["overheat_stall_rev"] = prov["overheat_stall_rev"]
    if "breakout_flow_900s" in M2_FEATURE_NAMES:
        bo = compute_breakout_flow(chunk)
        out["breakout_flow_900s"] = bo["breakout_flow_900s"]
    if "taker_trend_10s_vr20_imb85_long" in M2_FEATURE_NAMES:
        kansan = compute_kansan_asymmetric(chunk)
        out["taker_trend_10s_vr20_imb85_long"] = kansan["taker_trend_10s_vr20_imb85_long"]
    return out
