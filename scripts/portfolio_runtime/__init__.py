# -*- coding: utf-8 -*-
"""Shared portfolio runtime core (Brain + Router) for DRYRUN/SHADOW/LIVE.

Decision parity lives here. Account risk / BitFlyer stay in LIVE shell (shadow.py).
WIRE=NO LIVE=OFF AUTO_APPLY_LIVE=False by default.
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

ORDER_SIZE_BTC = 0.001
MAX_GROSS_EXPOSURE_BTC = 0.002
DAILY_LOSS_CAP_JPY = -500.0
FEED_STALE_S = 10.0

TF_M2_STRATEGIES = (
    "TF_OVERHEAT_STALL_900",
    "TF_BREAKOUT_FLOW_EV_900",
    "TF_TAKER_TREND_VR20_IMB85_120",
)
MM_STRATEGIES = (
    "MS1x2_PROT_MODEL_D",
    "VR1_PROT",
)

from scripts.portfolio_runtime.contracts import (  # noqa: E402
    ExecutionResidualState,
    OrderIntentMeta,
    ShadowGateReport,
    TargetPositionIntent,
    evaluate_shadow_gates,
)

__all__ = [
    "WIRE",
    "LIVE",
    "AUTO_APPLY_LIVE",
    "ORDER_SIZE_BTC",
    "MAX_GROSS_EXPOSURE_BTC",
    "TF_M2_STRATEGIES",
    "MM_STRATEGIES",
    "OrderIntentMeta",
    "TargetPositionIntent",
    "ExecutionResidualState",
    "ShadowGateReport",
    "evaluate_shadow_gates",
]
