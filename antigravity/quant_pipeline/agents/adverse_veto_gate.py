#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CSR-539 Adverse Risk Veto / Lot Multiplier gate (SHADOW only).

Direction-neutral: never sets BUY/SELL. Entry toxicity block + size only.
SCALP: entry veto (>=60) + HARD_STOP role only — WARN does not cut lot.
"""
from __future__ import annotations

import math
from typing import Any, Dict, Optional, Union

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

# CSR-539 calibration (csr539_health_report.json)
SAFE_LT = 45.0
WARN_LT = 60.0
VETO_GE = 60.0
DEFAULT_UNCOMPUTED_SCORE = 30.0

AGENT_ID = "adverse_csr539"


class AdverseVetoGate:
    """Risk Veto / Lot Multiplier. Not a direction predictor."""

    def __init__(
        self,
        *,
        safe_lt: float = SAFE_LT,
        warn_lt: float = WARN_LT,
        veto_ge: float = VETO_GE,
        default_uncomputed: float = DEFAULT_UNCOMPUTED_SCORE,
    ) -> None:
        assert (
            WIRE == "NO"
            and ENFORCE == 0
            and LIVE == "OFF"
            and AUTO_APPLY_LIVE is False
        ), "GOVERNANCE_VIOLATION"
        self.safe_lt = float(safe_lt)
        self.warn_lt = float(warn_lt)
        self.veto_ge = float(veto_ge)
        self.default_uncomputed = float(default_uncomputed)

    def evaluate(
        self,
        adverse_score: Optional[Union[float, int]],
        *,
        profile: str = "INVENTORY_MM",
        side: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return audit payload. `side` is accepted but never modified."""
        assert (
            WIRE == "NO"
            and ENFORCE == 0
            and LIVE == "OFF"
            and AUTO_APPLY_LIVE is False
        ), "GOVERNANCE_VIOLATION"

        # Preserve caller side untouched (direction-neutral contract)
        _side_passthrough = side

        score_out: Optional[float]
        if adverse_score is None:
            return self._payload("ADVERSE_UNKNOWN", False, 1.0, None, _side_passthrough)

        try:
            score = float(adverse_score)
        except (TypeError, ValueError):
            return self._payload("ADVERSE_UNKNOWN", False, 1.0, None, _side_passthrough)

        if math.isnan(score):
            return self._payload("ADVERSE_UNKNOWN", False, 1.0, None, _side_passthrough)

        # Default fill / uncomputed flag (exact 30.0)
        if score == self.default_uncomputed:
            return self._payload("ADVERSE_UNKNOWN", False, 1.0, score, _side_passthrough)

        prof = str(profile or "INVENTORY_MM").upper()
        if score < self.safe_lt:
            return self._payload("ADVERSE_SAFE", False, 1.0, score, _side_passthrough)
        if score < self.veto_ge:
            # WARN: INVENTORY_MM halves lot; SCALP keeps 1.0 (no mid-path toxic cut)
            mult = 1.0 if prof == "SCALP" else 0.5
            return self._payload("ADVERSE_WARN", False, mult, score, _side_passthrough)
        return self._payload("ADVERSE_VETO", True, 0.0, score, _side_passthrough)

    @staticmethod
    def _payload(
        level: str,
        veto: bool,
        mult: float,
        score: Optional[float],
        side: Optional[str],
    ) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "agent": AGENT_ID,
            "level": level,
            "veto": bool(veto),
            "lot_multiplier": float(mult),
            "score": score,
            "wire": WIRE,
            "enforce": ENFORCE,
        }
        # Explicit: direction fields unchanged / not predicted
        out["side_passthrough"] = side
        out["direction_modified"] = False
        return out
