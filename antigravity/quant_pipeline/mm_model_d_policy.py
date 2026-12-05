# -*- coding: utf-8 -*-
"""MS1x2_PROT_MODEL_D realtime policy — Causal Quote Skew + InventoryHazard exit.

Parameters locked to scripts/research/backtest_mm_revival_oos.py /
data/audit/mm_revival_oos_report.json (Model D OOS PASS).

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
Does not mutate MS1x2_PROT baseline or pinned IH PIN rules.
"""
from __future__ import annotations

from collections import deque
from typing import Deque, Dict, List, Optional, Tuple

import numpy as np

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

MODEL_D_NAME = "MS1x2_PROT_MODEL_D"
BASE_STRATEGY = "MS1x2_PROT"

# Locked from mm_revival_oos_report.json / backtest_mm_revival_oos.py
ROLLING_WINDOW = 100
QUANTILE = 0.75
SKEW_BP = 1.5
# BT used fill_rate only as CF miss proxy; realtime always posts skewed quote (no veto)
SKEW_FILL_RATE_BT = 0.65
CROSS_FRICTION_BP = 1.0
IH_MIN_HOLD_SEC = 10.0
IH_MIN_DD_BP = 2.0
IH_P_CROSS = 0.65
IH_MAE_GATE_BP = 2.0  # CF path gate; live uses live drawdown
MIN_HISTORY_FOR_SKEW = 20


def model_d_params() -> Dict[str, float]:
    return {
        "rolling_window": float(ROLLING_WINDOW),
        "quantile": float(QUANTILE),
        "skew_bp": float(SKEW_BP),
        "skew_fill_rate_bt": float(SKEW_FILL_RATE_BT),
        "cross_friction_bp": float(CROSS_FRICTION_BP),
        "ih_min_hold_sec": float(IH_MIN_HOLD_SEC),
        "ih_min_dd_bp": float(IH_MIN_DD_BP),
        "ih_p_cross": float(IH_P_CROSS),
        "ih_mae_gate_bp": float(IH_MAE_GATE_BP),
        "min_history_for_skew": float(MIN_HISTORY_FOR_SKEW),
    }


def danger_metric(flow: Dict, micro_skew_bp: float = 0.0) -> float:
    """Entry-time danger proxy (POST features only; no path labels)."""
    c = abs(float(flow.get("cancel_spread") or 0.0))
    td = abs(float(flow.get("td_2s") or 0.0))
    # scale cancel_spread (often <<1) with micro adverse magnitude
    adv = abs(float(micro_skew_bp))
    return float(c * 1000.0 + td * 10.0 + adv)


def skew_price_safer(
    side: str,
    px: float,
    bb: float,
    ba: float,
    mid: float,
    skew_bp: float = SKEW_BP,
) -> float:
    """Move quote deeper: BUY lower, SELL higher (never toward toxic touch)."""
    if mid <= 0 or px <= 0:
        return float(px)
    # negative offset_adjust_bp → safer for both sides in apply_entry_skew
    from antigravity.quant_pipeline.distilled_policy import apply_entry_skew

    return float(apply_entry_skew(side, float(px), bb, ba, mid, -abs(float(skew_bp))))


class ModelDPolicy:
    """Causal rolling-quantile Quote Skew + IH exit helper (per-platform instance)."""

    def __init__(
        self,
        window: int = ROLLING_WINDOW,
        quantile: float = QUANTILE,
        skew_bp: float = SKEW_BP,
    ) -> None:
        self.window = int(window)
        self.quantile = float(quantile)
        self.skew_bp = float(skew_bp)
        self._hist: Deque[float] = deque(maxlen=self.window)
        self.last_thr: float = float("nan")
        self.skew_events: int = 0
        self.ih_exit_events: int = 0

    def threshold_from_past(self) -> float:
        """Quantile of STRICTLY past observations only."""
        if len(self._hist) < MIN_HISTORY_FOR_SKEW:
            return float("inf")
        arr = np.asarray(list(self._hist), dtype=np.float64)
        return float(np.quantile(arr, self.quantile))

    def decide_entry_skew(
        self,
        *,
        side: Optional[str],
        px: Optional[float],
        bb: float,
        ba: float,
        mid: float,
        flow: Dict,
        micro_skew_bp: float,
    ) -> Tuple[Optional[str], Optional[float], str, bool]:
        """Return (side, px, reason_suffix, skewed).

        Appends danger to history AFTER threshold read (no future leak).
        """
        danger = danger_metric(flow, micro_skew_bp)
        thr = self.threshold_from_past()
        self.last_thr = thr
        # append current observation after thr (causal)
        self._hist.append(float(danger))
        if side is None or px is None:
            return side, px, "", False
        if not (danger >= thr and thr < float("inf")):
            return side, px, "", False
        new_px = skew_price_safer(side, float(px), bb, ba, mid, self.skew_bp)
        self.skew_events += 1
        return side, new_px, f"|MODEL_D_SKEW({-abs(self.skew_bp):+.3f}bp thr={thr:.4f})", True

    def decide_ih_exit(
        self,
        *,
        hold_sec: float,
        drawdown_bp: float,
        mfe_recovery_bp: float,
        mae_bp: float,
    ) -> Tuple[Optional[str], float, float]:
        """InventoryHazard exit for Model D (read-only distilled LUT).

        Returns (mode, p_hardstop, continuation_ev) with mode in {CROSS, MAKER, None}.
        """
        if float(hold_sec) < IH_MIN_HOLD_SEC:
            return None, 0.0, 0.0
        if float(mae_bp) < IH_MAE_GATE_BP and float(drawdown_bp) < IH_MIN_DD_BP:
            return None, 0.0, 0.0
        try:
            from antigravity.quant_pipeline.distilled_policy import (
                decide_ih_exit_mode,
                get_policy_lut,
            )

            mode, p_h, cev = decide_ih_exit_mode(
                float(hold_sec),
                float(drawdown_bp),
                float(mfe_recovery_bp),
                lut=get_policy_lut(),
            )
        except Exception:
            return None, 0.0, 0.0
        if mode == "CROSS" and float(p_h) >= IH_P_CROSS and float(drawdown_bp) >= IH_MIN_DD_BP:
            self.ih_exit_events += 1
            return "CROSS", float(p_h), float(cev) if cev == cev else float("nan")
        if mode == "MAKER":
            self.ih_exit_events += 1
            return "MAKER", float(p_h), float(cev) if cev == cev else float("nan")
        return None, float(p_h), float(cev) if cev == cev else 0.0

    def history_snapshot(self) -> List[float]:
        return list(self._hist)
