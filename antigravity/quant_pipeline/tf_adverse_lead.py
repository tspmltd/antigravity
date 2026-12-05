#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TF Adverse Lead — hard-stop 先回り計測 (WIRE=NO).

Past locks:
  - adverse_score≥55 entry veto: NOT predictive (MS2 de-repair / TF ledger)
  - blanket path_toxic on trend: OFF by design (matrix Phase3)
  - CSR-521: early toxicity / composite only; ENFORCE=0 until CF

This module is the TF-specific leading instrument:
  1) Entry lead — vacuum_score (CF Δ≈+91bp on TF1A fills; score55 rejected)
  2) Path lead  — ae_1s toxic while still underwater & before +5 peak
                 (TF1A CF: ae_1s≤−1 ∧ mfe<5 → ~74–98% HS precision, +Δbp)

Streak-based ab_v1 remains OBSERVE only (ENTER v3 rejected it as a hard gate).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Sequence


# Defaults from TF1A paired_ledger CF (2026-11-08).
LEAD_VACUUM_VETO = 0.5
LEAD_AE1S_CUT_BP = -1.0
LEAD_PATH_PEAK_MAX_BP = 5.0  # do not lead-cut after target path armed
LEAD_PATH_UNREAL_MAX_BP = 0.0  # still flat/underwater


@dataclass
class LeadEntryDecision:
    veto: bool
    reason: str = ""
    vacuum_score: Optional[float] = None
    weak_streak_obs: bool = False
    ofi_streak: int = 0
    wobi_streak: int = 0
    score55_obs: bool = False  # legacy observe; never drives veto here
    adverse_score: Optional[float] = None

    def fields(self) -> Dict[str, Any]:
        return {
            "lead_entry_veto": bool(self.veto),
            "lead_entry_reason": self.reason or None,
            "lead_vacuum_score": self.vacuum_score,
            "lead_weak_streak_obs": bool(self.weak_streak_obs),
            "lead_ofi_streak": int(self.ofi_streak),
            "lead_wobi_streak": int(self.wobi_streak),
            "lead_score55_obs": bool(self.score55_obs),
            "lead_adverse_score": self.adverse_score,
        }


@dataclass
class LeadPathDecision:
    cut: bool
    reason: str = ""
    ae_1s: Optional[float] = None
    peak_pnl_bp: float = 0.0
    unrealized_bp: float = 0.0

    def fields(self) -> Dict[str, Any]:
        return {
            "lead_path_cut": bool(self.cut),
            "lead_path_reason": self.reason or None,
            "lead_ae_1s": self.ae_1s,
        }


@dataclass
class CutQuality:
    """Good Cut / Bad Cut bookkeeping for Phase4 metrics."""
    n_cuts: int = 0
    good_cuts: int = 0  # would-have-HS / mae4 path
    bad_cuts: int = 0  # cut a path that later had mfe≥target (CF offline)
    reasons: Dict[str, int] = field(default_factory=dict)

    def note(self, *, good: bool, reason: str) -> None:
        self.n_cuts += 1
        if good:
            self.good_cuts += 1
        else:
            self.bad_cuts += 1
        self.reasons[reason] = int(self.reasons.get(reason, 0)) + 1

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


class TfAdverseLead:
    def __init__(
        self,
        *,
        vacuum_veto: float = LEAD_VACUUM_VETO,
        ae1s_cut_bp: float = LEAD_AE1S_CUT_BP,
        path_peak_max_bp: float = LEAD_PATH_PEAK_MAX_BP,
        path_unreal_max_bp: float = LEAD_PATH_UNREAL_MAX_BP,
        entry_enabled: bool = True,
        path_enabled: bool = True,
        weak_streak_max: int = 2,
    ) -> None:
        self.vacuum_veto = float(vacuum_veto)
        self.ae1s_cut_bp = float(ae1s_cut_bp)
        self.path_peak_max_bp = float(path_peak_max_bp)
        self.path_unreal_max_bp = float(path_unreal_max_bp)
        self.entry_enabled = bool(entry_enabled)
        self.path_enabled = bool(path_enabled)
        self.weak_streak_max = int(weak_streak_max)
        self.entry_vetoes = 0
        self.path_cuts = 0
        self.quality = CutQuality()

    def evaluate_entry(
        self,
        *,
        vacuum_score: Optional[float] = None,
        ofi_streak: int = 0,
        wobi_streak: int = 0,
        adverse_score: Optional[float] = None,
    ) -> LeadEntryDecision:
        vac = None if vacuum_score is None else float(vacuum_score)
        adv = None if adverse_score is None else float(adverse_score)
        weak = int(ofi_streak) <= self.weak_streak_max or int(wobi_streak) <= self.weak_streak_max
        score55 = adv is not None and adv >= 55.0
        veto = False
        reason = ""
        if self.entry_enabled and vac is not None and vac >= self.vacuum_veto:
            veto = True
            reason = f"LEAD_ENTRY_VACUUM (vacuum={vac:.2f}>={self.vacuum_veto})"
        return LeadEntryDecision(
            veto=veto,
            reason=reason,
            vacuum_score=vac,
            weak_streak_obs=bool(weak),
            ofi_streak=int(ofi_streak),
            wobi_streak=int(wobi_streak),
            score55_obs=bool(score55),
            adverse_score=adv,
        )

    def evaluate_path(
        self,
        *,
        ae_1s: Optional[float],
        unrealized_bp: float,
        peak_pnl_bp: float,
        hard_stop_bp: float = -4.0,
    ) -> LeadPathDecision:
        """Fire before HARD_STOP when 1s adverse already toxic and path not green."""
        ae = None if ae_1s is None else float(ae_1s)
        unreal = float(unrealized_bp)
        peak = float(peak_pnl_bp)
        if not self.path_enabled or ae is None:
            return LeadPathDecision(False, ae_1s=ae, peak_pnl_bp=peak, unrealized_bp=unreal)
        # Already at fatal line — leave to HARD_STOP.
        if unreal <= float(hard_stop_bp):
            return LeadPathDecision(False, ae_1s=ae, peak_pnl_bp=peak, unrealized_bp=unreal)
        if peak >= self.path_peak_max_bp:
            return LeadPathDecision(False, ae_1s=ae, peak_pnl_bp=peak, unrealized_bp=unreal)
        if unreal > self.path_unreal_max_bp:
            return LeadPathDecision(False, ae_1s=ae, peak_pnl_bp=peak, unrealized_bp=unreal)
        if ae > self.ae1s_cut_bp:
            return LeadPathDecision(False, ae_1s=ae, peak_pnl_bp=peak, unrealized_bp=unreal)
        why = (
            f"lead_ae1s ({ae:+.2f}bp <= {self.ae1s_cut_bp} "
            f"unreal={unreal:+.2f} peak={peak:+.2f})"
        )
        return LeadPathDecision(True, reason=why, ae_1s=ae, peak_pnl_bp=peak, unrealized_bp=unreal)

    def note_entry_veto(self) -> None:
        self.entry_vetoes += 1

    def note_path_cut(self, *, good: bool = True, reason: str = "ae1s_path") -> None:
        self.path_cuts += 1
        self.quality.note(good=good, reason=reason)

    def metrics(self) -> Dict[str, Any]:
        return {
            "lead_entry_enabled": bool(self.entry_enabled),
            "lead_path_enabled": bool(self.path_enabled),
            "lead_vacuum_veto": self.vacuum_veto,
            "lead_ae1s_cut_bp": self.ae1s_cut_bp,
            "lead_entry_vetoes": int(self.entry_vetoes),
            "lead_path_cuts": int(self.path_cuts),
            "lead_cut_quality": self.quality.as_dict(),
        }


def cf_path_cut_rows(
    rows: Sequence[Dict[str, Any]],
    *,
    ae1s_cut_bp: float = LEAD_AE1S_CUT_BP,
    peak_max_bp: float = LEAD_PATH_PEAK_MAX_BP,
) -> Dict[str, Any]:
    """Offline CF on TF paired_ledger rows (no lookahead beyond ae_1s + final mfe)."""
    cut: List[Dict[str, Any]] = []
    keep_pnl = 0.0
    actual_all = 0.0
    for r in rows:
        pnl = float(r.get("pnl_bp") or 0.0)
        actual_all += pnl
        ae = r.get("ae_1s")
        mfe = float(r.get("mfe_bp") or 0.0)
        if ae is None:
            keep_pnl += pnl
            continue
        ae_f = float(ae)
        if ae_f <= ae1s_cut_bp and mfe < peak_max_bp:
            er = str(r.get("exit_reason") or "")
            hit = str(r.get("hit_order") or "")
            hs = ("HARD_STOP" in er) or ("stop_loss" in er) or (hit == "mae4_first")
            cf_pnl = max(ae_f, -3.0)
            cut.append({"actual": pnl, "cf": cf_pnl, "hs": hs, "mfe": mfe})
        else:
            keep_pnl += pnl
    if not cut:
        return {"n_cut": 0, "delta_bp": 0.0, "precision_hs": None}
    cf_all = keep_pnl + sum(c["cf"] for c in cut)
    hs_n = sum(1 for c in cut if c["hs"])
    return {
        "n_cut": len(cut),
        "hs_in_cut": hs_n,
        "precision_hs": round(hs_n / len(cut), 4),
        "actual_sum_bp": round(actual_all, 3),
        "cf_sum_bp": round(cf_all, 3),
        "delta_bp": round(cf_all - actual_all, 3),
        "ae1s_cut_bp": ae1s_cut_bp,
        "peak_max_bp": peak_max_bp,
    }


def cf_entry_vacuum_rows(
    rows: Sequence[Dict[str, Any]],
    *,
    vacuum_veto: float = LEAD_VACUUM_VETO,
) -> Dict[str, Any]:
    base = [r for r in rows if r.get("entry_vacuum_score") is not None]
    if not base:
        return {"n_base": 0, "delta_bp": 0.0}
    actual = sum(float(r.get("pnl_bp") or 0.0) for r in base)
    take = [r for r in base if float(r.get("entry_vacuum_score") or 0.0) < vacuum_veto]
    veto = [r for r in base if float(r.get("entry_vacuum_score") or 0.0) >= vacuum_veto]
    cf = sum(float(r.get("pnl_bp") or 0.0) for r in take)
    return {
        "n_base": len(base),
        "n_veto": len(veto),
        "n_take": len(take),
        "actual_sum_bp": round(actual, 3),
        "cf_sum_bp": round(cf, 3),
        "delta_bp": round(cf - actual, 3),
        "vacuum_veto": vacuum_veto,
        "veto_mean_pnl": round(
            sum(float(r.get("pnl_bp") or 0.0) for r in veto) / len(veto), 3
        )
        if veto
        else None,
        "take_mean_pnl": round(
            sum(float(r.get("pnl_bp") or 0.0) for r in take) / len(take), 3
        )
        if take
        else None,
    }
