#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Load/apply distilled_policy_lut.json (InventoryHazard + ReservationSkew).

Hot-path lookup only. LIVE stays OFF; AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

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

DEFAULT_LUT_PATH = (
    Path(__file__).resolve().parents[2] / "data" / "config" / "distilled_policy_lut.json"
)


def _bucket(val: float, edges: list) -> int:
    for i, e in enumerate(edges):
        if val <= e:
            return i
    return len(edges)


class DistilledPolicyLUT:
    """0.1ms-class JSON LUT for skew offset + inventory hazard exit."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else DEFAULT_LUT_PATH
        self.doc: Dict[str, Any] = {}
        self._mtime = 0.0
        self.reload(force=True)

    def reload(self, force: bool = False) -> None:
        if not self.path.exists():
            self.doc = {
                "governance_lock": {
                    "WIRE": "NO",
                    "ENFORCE": 0,
                    "LIVE": "OFF",
                    "AUTO_APPLY_LIVE": False,
                },
                "reservation_skew": {
                    "default_offset_adjust_bp": 0.0,
                    "mu_edges": [-1.0, 0.0, 1.0],
                    "madv_edges": [0.5, 1.5, 3.0],
                    "table": {},
                },
                "inventory_hazard": {
                    "default_p_hardstop": 0.0,
                    "exit_p_threshold": 0.65,
                    "hold_edges": [10.0, 20.0, 30.0],
                    "dd_edges": [1.0, 2.0, 3.5],
                    "mfe_rec_edges": [0.5, 1.0, 2.0],
                    "table": {},
                },
            }
            return
        mtime = self.path.stat().st_mtime
        if not force and mtime == self._mtime:
            return
        with self.path.open("r", encoding="utf-8") as f:
            self.doc = json.load(f)
        self._mtime = mtime
        gl = self.doc.get("governance_lock") or {}
        assert gl.get("LIVE") == "OFF"
        assert gl.get("WIRE") == "NO"
        assert int(gl.get("ENFORCE", 1)) == 0
        assert gl.get("AUTO_APPLY_LIVE") is False

    def offset_adjust_bp(self, mu_bp: float, m_adv_bp: float) -> float:
        self.reload()
        sk = self.doc.get("reservation_skew") or {}
        default = float(sk.get("default_offset_adjust_bp") or 0.0)
        mu_i = _bucket(float(mu_bp), list(sk.get("mu_edges") or [-1, 0, 1]))
        mad_i = _bucket(float(m_adv_bp), list(sk.get("madv_edges") or [0.5, 1.5, 3.0]))
        key = f"{mu_i}:{mad_i}"
        table = sk.get("table") or {}
        cell = table.get(key)
        if cell is None:
            return default
        return float(cell.get("offset_adjust_bp", default))

    def inventory_hazard_p(
        self,
        hold_sec: float,
        drawdown_bp: float,
        mfe_recovery_bp: float,
    ) -> float:
        self.reload()
        hz = self.doc.get("inventory_hazard") or {}
        default = float(hz.get("default_p_hardstop") or 0.0)
        h_i = _bucket(float(hold_sec), list(hz.get("hold_edges") or [10, 20, 30]))
        d_i = _bucket(float(drawdown_bp), list(hz.get("dd_edges") or [1, 2, 3.5]))
        m_i = _bucket(float(mfe_recovery_bp), list(hz.get("mfe_rec_edges") or [0.5, 1, 2]))
        key = f"{h_i}:{d_i}:{m_i}"
        table = hz.get("table") or {}
        cell = table.get(key)
        if cell is None:
            return default
        return float(cell.get("p_hardstop", default))

    def should_hazard_exit(
        self,
        hold_sec: float,
        drawdown_bp: float,
        mfe_recovery_bp: float,
    ) -> Tuple[bool, float]:
        hz = self.doc.get("inventory_hazard") or {}
        thr = float(hz.get("exit_p_threshold") or 0.65)
        # Only active in hold ladder L2/L3 (10–30s)
        if hold_sec < 10.0 or hold_sec > 30.0:
            return False, 0.0
        if drawdown_bp < 0:
            drawdown_bp = abs(drawdown_bp)
        p = self.inventory_hazard_p(hold_sec, drawdown_bp, mfe_recovery_bp)
        return (p >= thr), p


_GLOBAL_LUT: Optional[DistilledPolicyLUT] = None


def get_policy_lut(path: Optional[Path] = None) -> DistilledPolicyLUT:
    global _GLOBAL_LUT
    if _GLOBAL_LUT is None or (path and Path(path) != _GLOBAL_LUT.path):
        _GLOBAL_LUT = DistilledPolicyLUT(path)
    return _GLOBAL_LUT


def apply_entry_skew(
    side: str,
    px: float,
    bb: float,
    ba: float,
    mid: float,
    offset_adjust_bp: float,
) -> float:
    """Shift maker quote deeper/shallower by offset_adjust_bp (continuous, not veto)."""
    if mid <= 0 or px <= 0:
        return px
    # Positive offset_adjust_bp => more aggressive (closer to mid); negative => deeper
    adj = float(offset_adjust_bp) * mid / 1e4
    if side == "BUY":
        new_px = px + adj
        # Keep maker: must stay <= bb
        return min(bb, max(bb - abs(adj) * 2, new_px)) if adj < 0 else min(bb, new_px)
    new_px = px - adj
    return max(ba, min(ba + abs(adj) * 2, new_px)) if adj < 0 else max(ba, new_px)
