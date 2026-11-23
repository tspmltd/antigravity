# -*- coding: utf-8 -*-
"""ToxicFillBias — shift or refuse maker fills under adverse tape/mom.

Layer on top of honest_paper_fill queue logic. Does not place venue orders.
WIRE=NO.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass(frozen=True)
class ToxicFillDecision:
    allow: bool
    fill_px_shift_bp: float
    reason: str


class ToxicFillBias:
    """Refuse or adverse-shift fills when signed mom / tape signals toxicity."""

    def __init__(
        self,
        adverse_mom_1s_max_bp: float = 0.2,
        adverse_tape_max: float = 0.008,
        toxic_shift_bp: float = 0.8,
        refuse_below_mom_bp: float = -1.0,
    ) -> None:
        self.adverse_mom_1s_max_bp = float(adverse_mom_1s_max_bp)
        self.adverse_tape_max = float(adverse_tape_max)
        self.toxic_shift_bp = float(toxic_shift_bp)
        self.refuse_below_mom_bp = float(refuse_below_mom_bp)

    def signed_mom_1s(self, side: str, mid_mom_1s_bp: float) -> float:
        side_u = (side or "").upper()
        m = float(mid_mom_1s_bp or 0.0)
        return m if side_u == "BUY" else -m

    def decide(
        self,
        side: str,
        mid_mom_1s_bp: float,
        adverse_tape: float = 0.0,
        queue_depleted: bool = True,
    ) -> ToxicFillDecision:
        """Return fill allowance and adverse price shift in bp.

        signed_mom = mid_mom for BUY, -mid_mom for SELL (positive = favorable).
        When queue is depleted under adverse flow, either refuse or shift fill
        against the position (BUY fill higher / SELL fill lower → negative PnL).
        """
        if not queue_depleted:
            return ToxicFillDecision(True, 0.0, "QUEUE_NOT_DEPLETED")

        signed = self.signed_mom_1s(side, mid_mom_1s_bp)
        tape = float(adverse_tape or 0.0)

        if signed <= self.refuse_below_mom_bp:
            return ToxicFillDecision(
                False, 0.0, f"REFUSE_TOXIC_MOM signed_1s={signed:.3f}"
            )
        if tape >= self.adverse_tape_max and signed < 0.0:
            return ToxicFillDecision(
                False,
                0.0,
                f"REFUSE_ADVERSE_TAPE tape={tape:.4f} signed_1s={signed:.3f}",
            )
        if signed < -self.adverse_mom_1s_max_bp:
            # Adverse to position: shift fill price against us.
            return ToxicFillDecision(
                True,
                -abs(self.toxic_shift_bp),
                f"SHIFT_ADVERSE_MOM signed_1s={signed:.3f}",
            )
        return ToxicFillDecision(True, 0.0, "CLEAN")

    def apply_px_shift(
        self, side: str, fill_px: float, shift_bp: float
    ) -> Tuple[float, Optional[str]]:
        """Apply bp shift to fill price. Negative shift_bp = worse for position."""
        if abs(shift_bp) < 1e-12 or fill_px <= 0.0:
            return float(fill_px), None
        side_u = (side or "").upper()
        # BUY filled higher is worse; SELL filled lower is worse.
        mult = 1.0 + (abs(shift_bp) / 10000.0)
        if shift_bp < 0:
            if side_u == "BUY":
                return float(fill_px) * mult, "ADVERSE_UP"
            return float(fill_px) / mult, "ADVERSE_DOWN"
        if side_u == "BUY":
            return float(fill_px) / mult, "FAVOR_DOWN"
        return float(fill_px) * mult, "FAVOR_UP"
