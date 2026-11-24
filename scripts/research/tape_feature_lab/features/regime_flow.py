# -*- coding: utf-8 -*-
"""High-vol + tight-spread regime gate on print imbalance (event-fired).

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
Quiet / wide-spread regimes stay 0.0.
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
    rolling_std,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk

SPREAD_MAX_BP = 2.0
VOL_WIN = 300  # 60s realized vol window (ticks)
REGIME_BASE = 9000  # ~30 min baseline for vol z
IMB_WINS = {"1s": 5, "3s": 15, "10s": 50}
IMB_TH = {"1s": 0.70, "3s": 0.65, "10s": 0.60}
COOLDOWN_S = {"1s": 20.0, "3s": 30.0, "10s": 45.0}
VOL_Z_TH = 1.0


@register_feature("regime_flow")
def compute_regime_flow(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    n = chunk.n
    mid = chunk.mid
    r = np.zeros(n, dtype=np.float64)
    if n > 1:
        r[1:] = np.diff(mid) / np.maximum(mid[:-1], 1e-12) * 1e4
    vol60 = rolling_std(r, VOL_WIN)
    mu_v = rolling_mean(np.nan_to_num(vol60, nan=0.0), REGIME_BASE)
    sd_v = rolling_std(np.nan_to_num(vol60, nan=0.0), REGIME_BASE)
    vol_z = np.zeros(n, dtype=np.float64)
    np.divide(
        vol60 - mu_v,
        sd_v,
        out=vol_z,
        where=np.isfinite(sd_v) & (sd_v > 1e-12) & np.isfinite(vol60) & np.isfinite(mu_v),
    )
    regime_ok = (
        (chunk.spread_bp <= SPREAD_MAX_BP)
        & (vol_z >= VOL_Z_TH)
        & np.isfinite(vol_z)
        & np.isfinite(chunk.spread_bp)
    )

    out: Dict[str, np.ndarray] = {}
    for tag, w in IMB_WINS.items():
        imb = flow_imbalance(chunk.print_buy_qty, chunk.print_sell_qty, w)
        raw = np.zeros(n, dtype=np.float64)
        hit = regime_ok & (np.abs(imb) >= IMB_TH[tag])
        raw[hit] = imb[hit]
        out[f"regime_flow_{tag}"] = apply_event_cooldown(
            raw, chunk.wall_ms, COOLDOWN_S[tag]
        )
    return out
