#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Position-aligned flow strength → MFE research meter (WIRE=NO / observation).

Measures how strongly public taker flow and board pressure agree with the
open position during the hold. Intended as the missing link between
"same-direction trades" and P(MFE ≥ target).

Does not post, cancel, or change strategy exits.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from antigravity.quant_pipeline.honest_paper_fill import taker_volumes

# Early windows for live prediction research (seconds since entry).
STRENGTH_WINDOWS_S: tuple[float, ...] = (5.0, 15.0, 30.0, 60.0)


@dataclass
class PositionFlowStrength:
    """Accumulate same-direction flow while a position is open."""

    side: str = "buy"  # buy = long, sell = short
    entry_ts: float = 0.0
    target_mfe_bp: float = 5.0
    _open: bool = False

    same_btc: float = 0.0
    opp_btc: float = 0.0
    ticks: int = 0
    agree_ticks: int = 0  # wobi∩ofi sign agrees with position
    wobi_sum: float = 0.0
    ofi_sum: float = 0.0

    # First-touch snapshots (frozen once window elapsed)
    window_snap: Dict[str, Optional[Dict[str, float]]] = field(
        default_factory=lambda: {f"t{int(w)}s": None for w in STRENGTH_WINDOWS_S}
    )
    hit_mfe_target: bool = False
    t_mfe_target_s: Optional[float] = None

    def reset(self, *, side: str, entry_ts: float, target_mfe_bp: float = 5.0) -> None:
        self.side = (side or "buy").lower()
        self.entry_ts = float(entry_ts)
        self.target_mfe_bp = float(target_mfe_bp)
        self._open = True
        self.same_btc = 0.0
        self.opp_btc = 0.0
        self.ticks = 0
        self.agree_ticks = 0
        self.wobi_sum = 0.0
        self.ofi_sum = 0.0
        self.window_snap = {f"t{int(w)}s": None for w in STRENGTH_WINDOWS_S}
        self.hit_mfe_target = False
        self.t_mfe_target_s = None

    def clear(self) -> None:
        self._open = False
        self.entry_ts = 0.0
        self.ticks = 0

    @property
    def active(self) -> bool:
        return bool(self._open)

    def _signed_cvd(self, buy: float, sell: float) -> float:
        """Positive = flow with position."""
        cvd = float(buy) - float(sell)
        if self.side == "sell":
            return -cvd
        return cvd

    def _board_agrees(self, wobi: float, ofi: float) -> bool:
        if self.side == "buy":
            return wobi >= 0.0 and ofi >= 0.0
        return wobi <= 0.0 and ofi <= 0.0

    def update(
        self,
        *,
        now: float,
        execs: Optional[Sequence[Dict[str, Any]]] = None,
        wobi: float = 0.0,
        ofi: float = 0.0,
        unrealized_bp: Optional[float] = None,
    ) -> Dict[str, float]:
        if not self.active:
            return {}
        buy, sell, _ = taker_volumes(list(execs or []))
        aligned = self._signed_cvd(buy, sell)
        if aligned >= 0.0:
            self.same_btc += aligned
        else:
            self.opp_btc += -aligned

        self.ticks += 1
        self.wobi_sum += float(wobi)
        self.ofi_sum += float(ofi)
        if self._board_agrees(float(wobi), float(ofi)):
            self.agree_ticks += 1

        if unrealized_bp is not None and not self.hit_mfe_target:
            if float(unrealized_bp) >= self.target_mfe_bp:
                self.hit_mfe_target = True
                self.t_mfe_target_s = max(0.0, float(now) - self.entry_ts)

        snap = self.snapshot(now=now)
        elapsed = max(0.0, float(now) - self.entry_ts)
        for w in STRENGTH_WINDOWS_S:
            key = f"t{int(w)}s"
            if self.window_snap.get(key) is None and elapsed >= w:
                self.window_snap[key] = {
                    "strength": snap["flow_strength"],
                    "imbalance": snap["flow_imbalance"],
                    "agree_frac": snap["board_agree_frac"],
                    "same_btc": snap["same_btc"],
                    "opp_btc": snap["opp_btc"],
                    "mean_wobi": snap["mean_wobi"],
                    "mean_ofi": snap["mean_ofi"],
                }
        return snap

    def snapshot(self, *, now: Optional[float] = None) -> Dict[str, float]:
        tot = self.same_btc + self.opp_btc
        imb = (self.same_btc - self.opp_btc) / tot if tot > 1e-12 else 0.0
        # strength in [0,1]: share of aligned taker volume
        strength = self.same_btc / tot if tot > 1e-12 else 0.0
        agree = self.agree_ticks / self.ticks if self.ticks else 0.0
        mean_wobi = self.wobi_sum / self.ticks if self.ticks else 0.0
        mean_ofi = self.ofi_sum / self.ticks if self.ticks else 0.0
        # Composite in roughly [-1, +1]: flow imbalance × board agreement weight
        composite = imb * (0.5 + 0.5 * agree)
        hold_s = None if now is None or not self.active else max(0.0, float(now) - self.entry_ts)
        out: Dict[str, float] = {
            "flow_strength": round(strength, 4),
            "flow_imbalance": round(imb, 4),
            "flow_composite": round(composite, 4),
            "board_agree_frac": round(agree, 4),
            "same_btc": round(self.same_btc, 5),
            "opp_btc": round(self.opp_btc, 5),
            "mean_wobi": round(mean_wobi, 4),
            "mean_ofi": round(mean_ofi, 4),
            "flow_ticks": float(self.ticks),
        }
        if hold_s is not None:
            out["hold_s"] = round(hold_s, 2)
        return out

    def close_fields(self, *, now: float, mfe_bp: Optional[float] = None) -> Dict[str, Any]:
        """Fields to merge into paired ledger / AE meta on EXIT."""
        snap = self.snapshot(now=now)
        hit = self.hit_mfe_target
        if mfe_bp is not None and float(mfe_bp) >= self.target_mfe_bp:
            hit = True
        early: Dict[str, Any] = {}
        for w in STRENGTH_WINDOWS_S:
            key = f"t{int(w)}s"
            s = self.window_snap.get(key)
            if not s:
                continue
            early[f"flow_str_{key}"] = s.get("strength")
            early[f"flow_imb_{key}"] = s.get("imbalance")
            early[f"flow_agree_{key}"] = s.get("agree_frac")
            early[f"flow_comp_{key}"] = round(
                float(s.get("imbalance") or 0.0) * (0.5 + 0.5 * float(s.get("agree_frac") or 0.0)),
                4,
            )
        return {
            "flow_strength": snap["flow_strength"],
            "flow_imbalance": snap["flow_imbalance"],
            "flow_composite": snap["flow_composite"],
            "board_agree_frac": snap["board_agree_frac"],
            "flow_same_btc": snap["same_btc"],
            "flow_opp_btc": snap["opp_btc"],
            "flow_mean_wobi": snap["mean_wobi"],
            "flow_mean_ofi": snap["mean_ofi"],
            "flow_ticks": int(snap["flow_ticks"]),
            "flow_hit_mfe5": bool(hit),
            "flow_t_mfe5_s": None
            if self.t_mfe_target_s is None
            else round(float(self.t_mfe_target_s), 2),
            **early,
            "research": "position_flow_strength→MFE",
        }
