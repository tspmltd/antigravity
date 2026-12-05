"""
data/ml_spine/distilled_axe.py

Shadow scorer. Returns numbers in bp, never verbs.
mu_1s_bp comes from the frozen 60-cell mean-drift LUT (yen → bp).
p_fill / m_adv / ev_quote come from empirical fill-EV enrichment.
Thin cells (n < min_n) stay null — fail-open. Do not regenerate this
file from build_distilled_axe_lut.py.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional


DEFAULT_MIN_N = 30
DEFAULT_SHRINK_N0 = 200


def yen_to_bp(delta_yen: float, mid: float) -> Optional[float]:
    if mid is None or mid <= 0:
        return None
    return (float(delta_yen) / float(mid)) * 10000.0


def _f(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _shrink(raw: Optional[float], n: int, prior: Optional[float], n0: int) -> Optional[float]:
    if raw is None or n <= 0:
        return None
    if prior is None:
        return raw
    return (n * raw + n0 * prior) / (n + n0)


class DistilledAxe:
    def __init__(self, lut_path: str = None):
        if lut_path is None:
            lut_path = str(Path(__file__).parent / "distilled_axe_lut.json")
        with open(lut_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.matrix = data.get("matrix", {})
        fill_ev = (data.get("metadata") or {}).get("fill_ev") or {}
        self.min_n = int(fill_ev.get("min_n") or DEFAULT_MIN_N)
        self.shrink_n0 = int(fill_ev.get("shrink_n0") or DEFAULT_SHRINK_N0)
        self.prior_p_fill_bid = _f(fill_ev.get("global_p_fill_bid"))
        self.prior_p_fill_ask = _f(fill_ev.get("global_p_fill_ask"))
        self.prior_m_adv_bid = _f(fill_ev.get("global_m_adv_bid_1s_bp"))
        self.prior_m_adv_ask = _f(fill_ev.get("global_m_adv_ask_1s_bp"))

    def _lut_key(self, wobi: float, spread_bp: float, cancel_rate: float, micro_dev: float) -> str:
        if wobi >= 0.30:
            w = "STRONG_BID"
        elif wobi >= 0.05:
            w = "WEAK_BID"
        elif wobi >= -0.15:
            w = "NEUTRAL"
        elif wobi >= -0.35:
            w = "WEAK_ASK"
        else:
            w = "STRONG_ASK"
        tension = spread_bp * abs(wobi)
        if tension < 0.30:
            t = "TENSION_LOW"
        elif tension < 0.80:
            t = "TENSION_MID"
        else:
            t = "TENSION_HIGH"
        c = "SPOOF_RISK_HIGH" if cancel_rate >= 0.35 else "NORMAL"
        m = "MICRO_FAVORABLE" if micro_dev >= 0 else "MICRO_ADVERSE"
        return f"{w}_{t}_{c}_{m}"

    def evaluate(
        self,
        wobi: float,
        spread_bp: float,
        cancel_rate: float,
        micro_dev: float,
        mid: float = 0.0,
        capture_bp: Optional[float] = None,
        fee_bp: float = 0.0,
        venue_net: float = 0.0,
        side: str = "BUY",
    ) -> Dict[str, Any]:
        """Return quote numbers. Missing teachers stay null. No action/grade."""
        key = self._lut_key(wobi, spread_bp, cancel_rate, micro_dev)
        cell = self.matrix.get(key) or {}
        drift_yen = cell.get("expected_drift_1s")
        try:
            drift_yen_f = float(drift_yen) if drift_yen is not None else None
        except (TypeError, ValueError):
            drift_yen_f = None
        mu_1s_bp = yen_to_bp(drift_yen_f, mid) if drift_yen_f is not None else None
        if capture_bp is None:
            capture_bp = float(spread_bp) / 2.0 if spread_bp is not None else None

        n = int(cell.get("fill_n") or 0)
        side_u = (side or "BUY").upper()
        if side_u == "SELL":
            raw_p = _f(cell.get("p_fill_ask"))
            raw_adv = _f(cell.get("m_adv_ask_1s_bp"))
            prior_p = self.prior_p_fill_ask
            prior_adv = self.prior_m_adv_ask
        else:
            raw_p = _f(cell.get("p_fill_bid"))
            raw_adv = _f(cell.get("m_adv_bid_1s_bp"))
            prior_p = self.prior_p_fill_bid
            prior_adv = self.prior_m_adv_bid

        p_fill = None
        m_adv = None
        if n >= self.min_n:
            p_fill = _shrink(raw_p, n, prior_p, self.shrink_n0)
            m_adv = _shrink(raw_adv, n, prior_adv, self.shrink_n0)
            if p_fill is not None:
                p_fill = min(1.0, max(0.0, p_fill))

        inv_penalty_bp = 0.0
        ev_quote = None
        if p_fill is not None and m_adv is not None and capture_bp is not None:
            ev_quote = (
                p_fill * (float(capture_bp) - m_adv)
                - inv_penalty_bp
                - float(fee_bp or 0.0)
            )

        return {
            "mu_1s_bp": None if mu_1s_bp is None else round(mu_1s_bp, 4),
            "p_fill": None if p_fill is None else round(p_fill, 4),
            "m_adv_1s_bp": None if m_adv is None else round(m_adv, 4),
            "inv_penalty_bp": round(inv_penalty_bp, 4),
            "capture_bp": None if capture_bp is None else round(float(capture_bp), 4),
            "fee_bp": round(float(fee_bp), 4),
            "ev_quote_bp": None if ev_quote is None else round(ev_quote, 4),
            "lut_key": key,
            "lut_drift_yen": drift_yen_f,
            "fill_n": n,
            "venue_net": venue_net,
        }
