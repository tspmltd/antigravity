#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LIVE ML overlay — DistilledAxe + SEVA actually gate new risk.

Used by every LIVE runner (TF2B_WOBI3, WOBIMM). Unwind / flatten is never blocked.
Fail-open if models are missing. Axe threshold matches WOBI3 EDGE_PULL (−0.5 bp).
Quote EV vetoes only when ev_quote_bp ≤ −0.5 (thin cells stay null).
SEVA vetoes calibrated EV ≤ −0.5 bp. Raw SEVA sits in the body around −0.3/−1.0;
without the intercept table the SEVA veto is skipped (fail-open).
"""
from __future__ import annotations

import importlib.util
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

AG = Path("/home/azureuser/antigravity")
AXE_PY = AG / "data" / "ml_spine" / "distilled_axe.py"
AXE_LUT = AG / "data" / "ml_spine" / "distilled_axe_lut.json"

AXE_ADVERSE_BP = 0.5
SEVA_VETO_EV_BP = -0.5
STRONG_ASK_WOBI = -0.35
STRONG_BID_WOBI = 0.30


def _load_distilled_axe():
    if not AXE_PY.exists() or not AXE_LUT.exists():
        return None
    try:
        spec = importlib.util.spec_from_file_location("distilled_axe_overlay", str(AXE_PY))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cls = getattr(mod, "DistilledAxe", None)
        if cls is None:
            return None
        return cls(str(AXE_LUT))
    except Exception:
        return None


def _sum_size(levels: Optional[List[Dict[str, Any]]], n: int = 5) -> float:
    total = 0.0
    for lvl in (levels or [])[:n]:
        total += float(lvl.get("size") or 0.0)
    return total


def book_features(
    m: Optional[Dict[str, Any]] = None,
    snap: Any = None,
    bids: Optional[List[Dict[str, Any]]] = None,
    asks: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, float]:
    """Map LIVE tick metrics onto DistilledAxe + SEVA columns."""
    src = dict(m or {})

    def _f(*keys: str, default: float = 0.0) -> float:
        for key in keys:
            if key in src and src[key] is not None:
                try:
                    return float(src[key] or 0.0)
                except (TypeError, ValueError):
                    continue
            if snap is not None:
                val = getattr(snap, key, None)
                if val is not None:
                    try:
                        return float(val or 0.0)
                    except (TypeError, ValueError):
                        continue
        return float(default)

    bid1 = float((bids or [{}])[0].get("size") or 0.0) if bids else 0.0
    ask1 = float((asks or [{}])[0].get("size") or 0.0) if asks else 0.0
    tb = _sum_size(bids)
    ta = _sum_size(asks)
    wobi = _f("wobi", "imbalance")
    return {
        "wobi": wobi,
        "spread_bp": _f("spread_bp"),
        "cancel_rate": _f("cancel_rate", "cancel_ask"),
        "micro_dev": _f("micro_dev", "norm_disloc", "micro_dev_bp"),
        "imbalance": _f("imbalance", "wobi"),
        "depth_ratio": tb / max(ta, 1e-9),
        "bid_depth_1": bid1,
        "ask_depth_1": ask1,
        "total_bid_depth": tb,
        "total_ask_depth": ta,
        "taker_volume_bid": _f("taker_volume_bid"),
        "taker_volume_ask": _f("taker_volume_ask"),
        "taker_aggressiveness": _f("taker_aggressiveness"),
        "pressure_score": wobi,
        "micro_accel": _f("d_mdev_dt"),
        "refill_rate": _f("refill_rate"),
        "vacuum_score": _f("vacuum_score"),
        "latency_ms": _f("latency_ms", default=15.0),
        "toxic_score": _f("toxic_score"),
        "adverse_score": _f("adverse_score"),
        "news_impact_score": 0.0,
        "news_risk_level": 0.0,
        "news_alpha_flag": 0.0,
    }


def axe_against_quote(side: str, mu_1s_bp: Optional[float]) -> bool:
    if mu_1s_bp is None:
        return False
    side_u = (side or "").upper()
    if side_u == "BUY":
        return mu_1s_bp <= -AXE_ADVERSE_BP
    if side_u == "SELL":
        return mu_1s_bp >= AXE_ADVERSE_BP
    return False


def axe_ev_against(ev_quote_bp: Optional[float]) -> bool:
    return ev_quote_bp is not None and ev_quote_bp <= -AXE_ADVERSE_BP


def axe_board_against_quote(
    side: str,
    wobi: Optional[float],
    lut_key: str = "",
) -> bool:
    """BUY into STRONG_ASK / SELL into STRONG_BID. LIVE fill markouts 67% adverse."""
    side_u = (side or "").upper()
    key = str(lut_key or "")
    w = None if wobi is None else float(wobi)
    if side_u == "BUY":
        if w is not None and w <= STRONG_ASK_WOBI:
            return True
        return key.startswith("STRONG_ASK")
    if side_u == "SELL":
        if w is not None and w >= STRONG_BID_WOBI:
            return True
        return key.startswith("STRONG_BID")
    return False


@dataclass
class LiveMlVerdict:
    allow: bool
    reason: str
    side: str
    axe_mu_1s_bp: Optional[float] = None
    axe_p_fill: Optional[float] = None
    axe_m_adv_1s_bp: Optional[float] = None
    axe_ev_quote_bp: Optional[float] = None
    seva_ev_raw_bp: Optional[float] = None
    seva_ev_bp: Optional[float] = None
    seva_strategy: str = ""
    lut_key: str = ""
    axe_loaded: bool = False
    seva_loaded: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class LiveMlOverlay:
    """Score a BUY/SELL quote. Unwind paths must pass unwind=True."""

    def __init__(self, axe: Any = None, seva: Any = None, seva_calibrator: Any = None) -> None:
        self.axe = axe if axe is not None else _load_distilled_axe()
        if seva is not None:
            self.seva = seva
        else:
            try:
                from antigravity.quant_pipeline.strategy_expected_value_agent import (
                    StrategyExpectedValueAgent,
                )

                self.seva = StrategyExpectedValueAgent()
            except Exception:
                self.seva = None
        if seva_calibrator is not None:
            self.seva_calibrator = seva_calibrator
        else:
            try:
                from antigravity.quant_pipeline.seva_ev_calibrator import SevaEvCalibrator

                self.seva_calibrator = SevaEvCalibrator()
            except Exception:
                self.seva_calibrator = None

    @property
    def ready(self) -> bool:
        seva_ok = bool(self.seva and getattr(self.seva, "models", None))
        return self.axe is not None or seva_ok

    def decide(
        self,
        *,
        side: str,
        features: Dict[str, float],
        mid: float,
        seva_strategy: str,
        unwind: bool = False,
    ) -> LiveMlVerdict:
        side_u = (side or "").upper()
        if unwind:
            return LiveMlVerdict(
                allow=True,
                reason="unwind_exempt",
                side=side_u,
                axe_loaded=self.axe is not None,
                seva_loaded=bool(self.seva and getattr(self.seva, "models", None)),
            )

        mu: Optional[float] = None
        p_fill: Optional[float] = None
        m_adv: Optional[float] = None
        axe_ev: Optional[float] = None
        lut_key = ""
        if self.axe is not None:
            try:
                spread_bp = float(features.get("spread_bp") or 0.0)
                axe_res = self.axe.evaluate(
                    float(features.get("wobi") or 0.0),
                    spread_bp,
                    float(features.get("cancel_rate") or 0.0),
                    float(features.get("micro_dev") or 0.0),
                    mid=float(mid or 0.0),
                    capture_bp=(spread_bp / 2.0) if spread_bp else None,
                    side=side_u,
                )
                mu = axe_res.get("mu_1s_bp")
                p_fill = axe_res.get("p_fill")
                m_adv = axe_res.get("m_adv_1s_bp")
                axe_ev = axe_res.get("ev_quote_bp")
                lut_key = str(axe_res.get("lut_key") or "")
            except Exception:
                mu = None

        seva_raw: Optional[float] = None
        seva_ev: Optional[float] = None
        seva_loaded = bool(self.seva and getattr(self.seva, "models", None))
        if seva_loaded and seva_strategy:
            try:
                vec, feat = self.seva.extract_features(features)
                est = self.seva.predict_strategy_ev(seva_strategy, vec, feat)
                seva_raw = float(est.ev_bp)
                cal = getattr(self, "seva_calibrator", None)
                if cal is not None:
                    seva_ev = cal.calibrate(seva_strategy, seva_raw)
                else:
                    seva_ev = None
            except Exception:
                seva_raw = None
                seva_ev = None

        reasons: List[str] = []
        allow = True
        if axe_against_quote(side_u, mu):
            allow = False
            reasons.append(f"axe_mu_against ({mu:+.3f}bp)")
        if axe_ev_against(axe_ev):
            allow = False
            reasons.append(f"axe_ev_against ({axe_ev:+.3f}bp)")
        wobi_feat = features.get("wobi")
        if axe_board_against_quote(side_u, wobi_feat, lut_key):
            allow = False
            reasons.append(f"axe_board_against ({lut_key or wobi_feat})")
        if seva_ev is not None and seva_ev <= SEVA_VETO_EV_BP:
            allow = False
            reasons.append(f"seva_{seva_strategy}_ev ({seva_ev:+.2f}bp)")
        if not reasons:
            reasons.append("ml_pass")
        return LiveMlVerdict(
            allow=allow,
            reason="; ".join(reasons),
            side=side_u,
            axe_mu_1s_bp=None if mu is None else round(float(mu), 4),
            axe_p_fill=None if p_fill is None else round(float(p_fill), 4),
            axe_m_adv_1s_bp=None if m_adv is None else round(float(m_adv), 4),
            axe_ev_quote_bp=None if axe_ev is None else round(float(axe_ev), 4),
            seva_ev_raw_bp=None if seva_raw is None else round(float(seva_raw), 4),
            seva_ev_bp=None if seva_ev is None else round(float(seva_ev), 4),
            seva_strategy=seva_strategy,
            lut_key=lut_key,
            axe_loaded=self.axe is not None,
            seva_loaded=seva_loaded,
        )
