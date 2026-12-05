# -*- coding: utf-8 -*-
"""TF_BREAKOUT_FLOW_EV_900 LIVE — never MARKET, venue-truth, OID ledger, kill-switch.

Default governance until GO_TF_EV_LIVE.flag ACTIVE + explicit --confirm-go:
WIRE=NO / LIVE=OFF / AUTO_APPLY_LIVE=false.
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

SIZE_BTC = 0.001
PRODUCT = "FX_BTC_JPY"
FLAT_EPS = 0.0005  # dust → treat as flat
STRATEGY_ID = "TF_BREAKOUT_FLOW_EV_900"
QUOTE_HOLD_S = 60.0
HORIZON_S = 900.0
TP_BP = 100.0
SL_BP = -90.0
STAG_HOLD_S = 180.0
STAG_MFE_BP = 8.0
SURGE_BTC = 0.5
SURGE_MOM_BP = 3.0
SURGE_UNREAL_BP = -45.0
P_HARDSTOP = 0.65
CROSS_TICKS = 3
MIN_COLLATERAL_START_JPY = 3000.0
MIN_COLLATERAL_REFUSE_JPY = 2000.0
DAILY_LOSS_JPY = -300.0
DAILY_LOSS_BP = -80.0
MAX_CONSEC_LOSSES = 8
MAX_API_ERRORS = 8
COOLDOWN_S = 2.0
