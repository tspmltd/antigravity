# -*- coding: utf-8 -*-
"""CrossExitSlip — apply LIVE-calibrated overshoot on forced cross exits.

Calibrated on wobimm4x2-prot trades_telemetry N=282 (2026-11-19).
WIRE=NO.
"""
from __future__ import annotations

from typing import Dict, Optional

# Mean trigger_to_fill_slip_bp by exit family (negative = adverse).
EXIT_SLIP_LIVE282: Dict[str, float] = {
    "EARLY_CUT": -1.5804,
    "IH_HAZARD_EXIT": -1.2877,
    "TRAIL": -0.0024,
    "SL": -1.40,  # blended SL/hard proxy when slip field sparse
    "hard_stop": -1.40,
    "PROT": -1.50,  # unified with DEFAULT_CROSS (liveparity forced-cross floor)
    "RESTING_EXIT": 0.0,
    "DEFAULT_CROSS": -1.50,
}


class CrossExitSlip:
    """Map exit reason → additional slip bp on top of touch cross."""

    def __init__(
        self,
        slip_table: Optional[Dict[str, float]] = None,
        version: str = "live282_v1",
        calibration_n: int = 282,
    ) -> None:
        self.slip_table = dict(slip_table or EXIT_SLIP_LIVE282)
        self.version = version
        self.calibration_n = int(calibration_n)

    def family(self, exit_reason: str) -> str:
        er = (exit_reason or "").upper()
        if "EARLY_CUT" in er:
            return "EARLY_CUT"
        if "IH_HAZARD" in er or er.startswith("IH"):
            return "IH_HAZARD_EXIT"
        if "TRAIL" in er:
            return "TRAIL"
        if er.startswith("SL") or "HARD_STOP" in er:
            return "SL" if er.startswith("SL") else "hard_stop"
        if "PROT" in er:
            return "PROT"
        if "RESTING" in er:
            return "RESTING_EXIT"
        if any(k in er for k in ("CROSS", "MARKET", "EMERGENCY")):
            return "DEFAULT_CROSS"
        return "DEFAULT_CROSS"

    def slip_bp(self, exit_reason: str) -> float:
        fam = self.family(exit_reason)
        return float(self.slip_table.get(fam, self.slip_table["DEFAULT_CROSS"]))

    def adjust_exit_pnl_bp(self, exit_reason: str, virt_pnl_bp: float) -> float:
        """virt touch PnL + calibrated slip."""
        return float(virt_pnl_bp) + self.slip_bp(exit_reason)

    def metadata(self) -> Dict[str, object]:
        return {
            "version": self.version,
            "calibration_n": self.calibration_n,
            "slip_table": dict(self.slip_table),
        }
