# -*- coding: utf-8 -*-
"""TF dryrun strategy registry — independent logics, no CH_* clones.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False


@dataclass(frozen=True)
class TfStrategySpec:
    strategy_id: str
    feature: str
    horizon_s: int
    profile: str
    tp_bp: float
    sl_bp: float
    quote_hold_s: float = 60.0
    ev_mode: bool = False


# Stage2 parity map (maker entry + maker TP; SL/horizon FORCE_CROSS -1.5)
# wide×3 use exit-only P_fill<0.50 re-peg (BT-stable); BB@1200 stays maker_patient.
TF_STRATEGIES: Tuple[TfStrategySpec, ...] = (
    TfStrategySpec(
        strategy_id="TF_BB_REENTRY_900",
        feature="bollinger_band_reentry",
        horizon_s=900,
        profile="maker_exit_pfill_repeg_wide",
        tp_bp=15.0,
        sl_bp=-35.0,
    ),
    TfStrategySpec(
        strategy_id="TF_BB_REENTRY_1200",
        feature="bollinger_band_reentry",
        horizon_s=1200,
        profile="maker_patient",
        tp_bp=8.0,
        sl_bp=-20.0,
    ),
    TfStrategySpec(
        strategy_id="TF_OVERHEAT_STALL_900",
        feature="overheat_stall_rev",
        horizon_s=900,
        profile="maker_exit_pfill_repeg_wide",
        tp_bp=15.0,
        sl_bp=-35.0,
    ),
    TfStrategySpec(
        strategy_id="TF_REGIME_FLOW_600",
        feature="regime_flow_1s",
        horizon_s=600,
        profile="maker_exit_pfill_repeg_wide",
        tp_bp=15.0,
        sl_bp=-35.0,
    ),
    TfStrategySpec(
        strategy_id="TF_REGIME_FLOW_900",
        feature="regime_flow_1s",
        horizon_s=900,
        profile="maker_exit_pfill_repeg_wide",
        tp_bp=15.0,
        sl_bp=-35.0,
    ),
    TfStrategySpec(
        strategy_id="TF_RSI_STALL_1200",
        feature="rsi_extreme_stall",
        horizon_s=1200,
        profile="maker_exit_pfill_repeg_wide",
        tp_bp=15.0,
        sl_bp=-35.0,
    ),
    TfStrategySpec(
        strategy_id="TF_BREAKOUT_FLOW_900",
        feature="breakout_flow_900s",
        horizon_s=900,
        profile="maker_exit_pfill_repeg_wide",
        tp_bp=100.0,
        sl_bp=-90.0,
    ),
    TfStrategySpec(
        strategy_id="TF_BREAKOUT_FLOW_EV_900",
        feature="breakout_flow_900s",
        horizon_s=900,
        profile="maker_exit_pfill_repeg_wide",
        tp_bp=100.0,
        sl_bp=-90.0,
        ev_mode=True,
    ),
    # AGENT Stage2 PASS (2026-11-28) — do not alter prior 8 specs above
    TfStrategySpec(
        strategy_id="TF_TAKER_TREND_VR20_IMB85_120",
        feature="taker_trend_10s_vr20_imb85_long",
        horizon_s=120,
        profile="maker_patient",
        tp_bp=8.0,
        sl_bp=-20.0,
        quote_hold_s=120.0,
    ),
    # AGENT Stage2 PASS (2026-11-24) — maker_patient variant (distinct from TF_REGIME_FLOW_600)
    TfStrategySpec(
        strategy_id="TF_REGIME_FLOW_1S_600",
        feature="regime_flow_1s",
        horizon_s=600,
        profile="maker_patient",
        tp_bp=8.0,
        sl_bp=-20.0,
        quote_hold_s=60.0,
    ),
)

TF_DRYRUN_ALLOWLIST: Tuple[str, ...] = tuple(s.strategy_id for s in TF_STRATEGIES)
FEATURE_NAMES: Tuple[str, ...] = tuple(sorted({s.feature for s in TF_STRATEGIES}))


def specs_by_id() -> Dict[str, TfStrategySpec]:
    return {s.strategy_id: s for s in TF_STRATEGIES}
