# -*- coding: utf-8 -*-
"""TF LIVE (maker_exit_pfill_repeg_wide) — separate from agy-tf-dryrun paper path.

Default: WIRE=NO / LIVE=OFF until GO_TF_LIVE.flag status=ACTIVE + explicit confirm.
Does not restart or touch agy-tf-dryrun / agy-unified-dryrun / agy-market-feeder.
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
SIZE_BTC = 0.001
PRODUCT = "FX_BTC_JPY"
PFILL_THETA = 0.50
REPEG_COOLDOWN_S = 2.5
