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

# CF-aligned friction / tail constants (bp)
DEFAULT_TAIL_LOSS_BP = 3.5  # |VIRTUAL_EXIT=-2.0| + |FORCE_CROSS=-1.5|
DEFAULT_EXIT_FRICTION_BP = 1.5


def _bucket(val: float, edges: list) -> int:
    for i, e in enumerate(edges):
        if val <= e:
            return i
    return len(edges)


def continuation_ev_bp(
    p_hardstop: float,
    expected_recovery_bp: float,
    expected_tail_loss_bp: float = DEFAULT_TAIL_LOSS_BP,
    exit_friction_bp: float = DEFAULT_EXIT_FRICTION_BP,
) -> float:
    """Continuation EV (liveparity-aligned).

    ContEV = (1-p)*E_recover - p*E_tail
    where E_tail defaults to |VIRTUAL_EXIT=-2.0| + |FORCE_CROSS=-1.5| = 3.5bp
    (liveparity_v1 forced-cross friction). Soft Maker exits compare ContEV < 0
    without applying FORCE_CROSS again. ``exit_friction_bp`` reserved for
    callers that threshold vs -friction; Phase B/C uses ContEV < 0.
    """
    _ = exit_friction_bp  # API stable; soft path uses ContEV<0 directly
    p = max(0.0, min(1.0, float(p_hardstop)))
    rec = max(0.0, float(expected_recovery_bp))
    tail = abs(float(expected_tail_loss_bp))
    if not math.isfinite(p) or not math.isfinite(rec) or not math.isfinite(tail):
        return float("nan")
    return (1.0 - p) * rec - p * tail


# Entry-Aware Exit thresholds (entry never vetoed; exit sensitivity only)
ENTRY_AWARE_THRESHOLDS: Dict[str, Dict[str, Any]] = {
    "FAVORABLE": {
        "min_hold_sec": 15.0,
        "exit_p_threshold": 0.72,
        "contev_maker_lt": None,  # disable soft ContEV maker cut
    },
    "NEUTRAL": {
        "min_hold_sec": 10.0,
        "exit_p_threshold": 0.65,
        "contev_maker_lt": 0.0,
    },
    "TOXIC_INLET": {
        "min_hold_sec": 5.0,
        "exit_p_threshold": 0.55,
        "contev_maker_lt": 0.3,  # MAKER if ContEV < +0.3bp
    },
}


def thresholds_for_entry_regime(entry_regime_tag: Optional[str]) -> Dict[str, Any]:
    tag = str(entry_regime_tag or "NEUTRAL").upper()
    if tag not in ENTRY_AWARE_THRESHOLDS:
        tag = "NEUTRAL"
    return dict(ENTRY_AWARE_THRESHOLDS[tag])


def decide_ih_exit_mode(
    hold_sec: float,
    drawdown_bp: float,
    mfe_recovery_bp: float,
    *,
    lut: Optional["DistilledPolicyLUT"] = None,
    exit_p_threshold: float = 0.65,
    min_hold_sec: float = 10.0,
    contev_maker_lt: Optional[float] = 0.0,
    prefer_lut_p_threshold: bool = True,
) -> Tuple[Optional[str], float, float]:
    """Phase B/C exit mode for LaneB.

    Returns (mode, p_hardstop, continuation_ev_bp) where mode is:
      - ``CROSS`` if hold>=min_hold and p>=threshold (emergency cross LIMIT)
      - ``MAKER`` if hold>=min_hold and p<threshold and ContEV < contev_maker_lt
      - ``None`` otherwise

    ``contev_maker_lt=None`` disables soft MAKER exits (FAVORABLE path).
    """
    policy = lut or get_policy_lut()
    ev = policy.evaluate_inventory_hazard(hold_sec, drawdown_bp, mfe_recovery_bp)
    if not ev.get("hazard_valid"):
        return "CROSS", 1.0, float("nan")  # Fail-Closed
    min_h = float(min_hold_sec)
    if float(hold_sec) < min_h:
        return None, float(ev["p_hardstop"] or 0.0), 0.0
    p = float(ev["p_hardstop"])
    if prefer_lut_p_threshold and ev.get("exit_p_threshold") is not None:
        thr = float(ev["exit_p_threshold"])
    else:
        thr = float(exit_p_threshold)
    cev = continuation_ev_bp(p, max(0.0, float(mfe_recovery_bp)))
    if not math.isfinite(cev):
        return "CROSS", p, cev
    if p >= thr:
        return "CROSS", p, cev
    if contev_maker_lt is not None and cev < float(contev_maker_lt):
        return "MAKER", p, cev
    return None, p, cev


def decide_ih_exit_mode_for_regime(
    hold_sec: float,
    drawdown_bp: float,
    mfe_recovery_bp: float,
    entry_regime_tag: Optional[str] = "NEUTRAL",
    *,
    lut: Optional["DistilledPolicyLUT"] = None,
) -> Tuple[Optional[str], float, float]:
    """Entry-Aware Exit: thresholds keyed by POST-frozen entry_regime_tag."""
    th = thresholds_for_entry_regime(entry_regime_tag)
    return decide_ih_exit_mode(
        hold_sec,
        drawdown_bp,
        mfe_recovery_bp,
        lut=lut,
        exit_p_threshold=float(th["exit_p_threshold"]),
        min_hold_sec=float(th["min_hold_sec"]),
        contev_maker_lt=th["contev_maker_lt"],
        prefer_lut_p_threshold=False,
    )


class DistilledPolicyLUT:
    """0.1ms-class JSON LUT for skew offset + inventory hazard exit."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else DEFAULT_LUT_PATH
        self.doc: Dict[str, Any] = {}
        self._mtime = 0.0
        self.hazard_valid: bool = False
        self._load_error: str = ""
        self.reload(force=True)

    def reload(self, force: bool = False) -> bool:
        """Reload LUT. On missing/corrupt/gov-fail sets hazard_valid=False (Fail-Closed)."""
        if not self.path.exists():
            self.doc = {}
            self.hazard_valid = False
            self._load_error = "LUT_MISSING"
            self._mtime = 0.0
            return False
        try:
            mtime = self.path.stat().st_mtime
            if not force and mtime == self._mtime and self.hazard_valid:
                return True
            with self.path.open("r", encoding="utf-8") as f:
                doc = json.load(f)
            gl = doc.get("governance_lock") or {}
            if gl.get("LIVE") != "OFF":
                raise AssertionError("GOVERNANCE_VIOLATION LIVE")
            if gl.get("WIRE") != "NO":
                raise AssertionError("GOVERNANCE_VIOLATION WIRE")
            if int(gl.get("ENFORCE", 1)) != 0:
                raise AssertionError("GOVERNANCE_VIOLATION ENFORCE")
            if gl.get("AUTO_APPLY_LIVE") is not False:
                raise AssertionError("GOVERNANCE_VIOLATION AUTO_APPLY_LIVE")
            hz = doc.get("inventory_hazard")
            if not isinstance(hz, dict):
                raise ValueError("inventory_hazard missing")
            if "exit_p_threshold" not in hz:
                raise ValueError("exit_p_threshold missing")
            table = hz.get("table")
            table_n = int(hz.get("table_n") or (len(table) if isinstance(table, dict) else 0))
            if not isinstance(table, dict) or table_n <= 0:
                raise ValueError("table_n missing_or_empty")
            hz = dict(hz)
            hz["table_n"] = table_n
            doc = dict(doc)
            doc["inventory_hazard"] = hz
            self.doc = doc
            self._mtime = mtime
            self.hazard_valid = True
            self._load_error = ""
            return True
        except Exception as exc:
            self.doc = {}
            self.hazard_valid = False
            self._load_error = f"LUT_INVALID:{type(exc).__name__}:{exc}"
            return False

    def offset_adjust_bp(self, mu_bp: float, m_adv_bp: float) -> float:
        self.reload()
        if not self.hazard_valid:
            return 0.0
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
        """Legacy numeric API. Returns 0.0 when invalid — prefer evaluate_inventory_hazard."""
        ev = self.evaluate_inventory_hazard(hold_sec, drawdown_bp, mfe_recovery_bp)
        if not ev["hazard_valid"]:
            return 0.0
        return float(ev["p_hardstop"])

    def evaluate_inventory_hazard(
        self,
        hold_sec: float,
        drawdown_bp: float,
        mfe_recovery_bp: float,
    ) -> Dict[str, Any]:
        self.reload()
        if not self.hazard_valid:
            return {
                "hazard_valid": False,
                "p_hardstop": None,
                "exit_p_threshold": None,
                "error": self._load_error or "LUT_INVALID",
            }
        hz = self.doc.get("inventory_hazard") or {}
        default = float(hz.get("default_p_hardstop") or 0.0)
        thr = float(hz.get("exit_p_threshold") or 0.65)
        dd = abs(float(drawdown_bp)) if float(drawdown_bp) < 0 else float(drawdown_bp)
        h_i = _bucket(float(hold_sec), list(hz.get("hold_edges") or [10, 20, 30]))
        d_i = _bucket(dd, list(hz.get("dd_edges") or [1, 2, 3.5]))
        m_i = _bucket(float(mfe_recovery_bp), list(hz.get("mfe_rec_edges") or [0.5, 1, 2]))
        key = f"{h_i}:{d_i}:{m_i}"
        table = hz.get("table") or {}
        cell = table.get(key)
        if cell is None:
            p = default
        else:
            p = float(cell.get("p_hardstop", default))
        p = max(0.0, min(1.0, p))
        return {
            "hazard_valid": True,
            "p_hardstop": p,
            "exit_p_threshold": thr,
            "lut_key": key,
            "error": "",
        }

    def should_hazard_exit(
        self,
        hold_sec: float,
        drawdown_bp: float,
        mfe_recovery_bp: float,
    ) -> Tuple[bool, float]:
        """Legacy p-only gate (CROSS). Prefer decide_ih_exit_mode for Phase B/C."""
        mode, p, _cev = decide_ih_exit_mode(
            hold_sec, drawdown_bp, mfe_recovery_bp, lut=self
        )
        return (mode == "CROSS"), float(p)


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
    adj = float(offset_adjust_bp) * mid / 1e4
    if side == "BUY":
        new_px = px + adj
        return min(bb, max(bb - abs(adj) * 2, new_px)) if adj < 0 else min(bb, new_px)
    new_px = px - adj
    return max(ba, min(ba + abs(adj) * 2, new_px)) if adj < 0 else max(ba, new_px)
