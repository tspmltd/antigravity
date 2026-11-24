# -*- coding: utf-8 -*-
"""Flow burst momentum — rare one-sided print surges (event-fired).

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
Causal only; idle ticks = 0.0; cooldown suppresses repeats.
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

# 200ms ticks
BASE_5M = 1500  # 5 minutes
SHORT = {"3s": 15, "10s": 50}
COOLDOWN_S = {"3s": 30.0, "10s": 60.0}
Z_TH = 2.5
IMB_TH = 0.75


@register_feature("flow_burst")
def compute_flow_burst(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    n = chunk.n
    cnt = chunk.print_buy_n + chunk.print_sell_n
    qty = chunk.print_buy_qty + chunk.print_sell_qty
    mu_c = rolling_mean(cnt, BASE_5M)
    sd_c = rolling_std(cnt, BASE_5M)
    mu_q = rolling_mean(qty, BASE_5M)
    sd_q = rolling_std(qty, BASE_5M)

    out: Dict[str, np.ndarray] = {}
    for tag, w in SHORT.items():
        # short-window mean rate vs 5m baseline → z
        short_c = rolling_mean(cnt, w)
        short_q = rolling_mean(qty, w)
        z_c = np.zeros(n, dtype=np.float64)
        z_q = np.zeros(n, dtype=np.float64)
        np.divide(
            short_c - mu_c,
            sd_c,
            out=z_c,
            where=np.isfinite(sd_c) & (sd_c > 1e-12) & np.isfinite(mu_c),
        )
        np.divide(
            short_q - mu_q,
            sd_q,
            out=z_q,
            where=np.isfinite(sd_q) & (sd_q > 1e-12) & np.isfinite(mu_q),
        )
        z = np.maximum(z_c, z_q)
        imb = flow_imbalance(chunk.print_buy_qty, chunk.print_sell_qty, w)
        # also allow count imbalance
        imb_n = flow_imbalance(chunk.print_buy_n, chunk.print_sell_n, w)
        imb_use = np.where(np.abs(imb) >= np.abs(imb_n), imb, imb_n)

        raw = np.zeros(n, dtype=np.float64)
        hit = (z > Z_TH) & (np.abs(imb_use) >= IMB_TH) & np.isfinite(z)
        # signed intensity = sign(imb) * z
        raw[hit] = np.sign(imb_use[hit]) * z[hit]
        out[f"flow_burst_{tag}"] = apply_event_cooldown(
            raw, chunk.wall_ms, COOLDOWN_S[tag]
        )
        # qty-focused alias for design inspect (same gate, z_q only)
        raw_q = np.zeros(n, dtype=np.float64)
        hit_q = (z_q > Z_TH) & (np.abs(imb) >= IMB_TH) & np.isfinite(z_q)
        raw_q[hit_q] = np.sign(imb[hit_q]) * z_q[hit_q]
        out[f"flow_burst_qty_{tag}"] = apply_event_cooldown(
            raw_q, chunk.wall_ms, COOLDOWN_S[tag]
        )
    return out
