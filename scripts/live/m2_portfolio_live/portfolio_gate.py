# -*- coding: utf-8 -*-
"""M2 dup-cap (Skip) + opposing netting (Netted) decisions."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Literal, Optional, Tuple

from scripts.live.m2_portfolio_live import (
    DUP_CAP_ENABLED,
    INTERNAL_NETTING_ENABLED,
    MAX_GROSS_EXPOSURE_BTC,
    ORDER_SIZE_BTC,
    STRAT_OVERHEAT,
    TREND_STRATS,
)

Decision = Literal["ALLOW", "SKIP", "NET"]


@dataclass
class OpenLeg:
    strategy_id: str
    side: str  # BUY/SELL
    size_btc: float
    entry_ts: float
    entry_px: float

    @property
    def sign(self) -> int:
        return 1 if self.side.upper() in ("BUY", "LONG", "B") else -1


@dataclass
class PortfolioState:
    legs: Dict[str, OpenLeg] = field(default_factory=dict)  # strategy_id -> leg
    skipped_n: int = 0
    netted_n: int = 0

    def gross_btc(self) -> float:
        return float(sum(abs(l.size_btc) for l in self.legs.values()))

    def net_btc(self) -> float:
        return float(sum(l.sign * l.size_btc for l in self.legs.values()))

    def to_dict(self) -> dict:
        return {
            "legs": {
                k: {
                    "strategy_id": v.strategy_id,
                    "side": v.side,
                    "size_btc": v.size_btc,
                    "entry_ts": v.entry_ts,
                    "entry_px": v.entry_px,
                }
                for k, v in self.legs.items()
            },
            "skipped_n": self.skipped_n,
            "netted_n": self.netted_n,
            "gross_btc": self.gross_btc(),
            "net_btc": self.net_btc(),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "PortfolioState":
        st = cls(
            skipped_n=int(d.get("skipped_n") or 0),
            netted_n=int(d.get("netted_n") or 0),
        )
        for k, v in (d.get("legs") or {}).items():
            st.legs[str(k)] = OpenLeg(
                strategy_id=str(v.get("strategy_id") or k),
                side=str(v.get("side") or "BUY"),
                size_btc=float(v.get("size_btc") or ORDER_SIZE_BTC),
                entry_ts=float(v.get("entry_ts") or 0.0),
                entry_px=float(v.get("entry_px") or 0.0),
            )
        return st


def decide_entry(
    state: PortfolioState,
    *,
    strategy_id: str,
    side: str,
    size_btc: float = ORDER_SIZE_BTC,
) -> Tuple[Decision, str]:
    """Return (decision, reason)."""
    side_u = side.upper()
    sign = 1 if side_u in ("BUY", "LONG", "B") else -1

    # already open same strategy
    if strategy_id in state.legs:
        return "SKIP", "already_open_same_strategy"

    # dup-cap: trend same-dir while another trend open
    if DUP_CAP_ENABLED and strategy_id in TREND_STRATS:
        for leg in state.legs.values():
            if leg.strategy_id in TREND_STRATS and leg.sign == sign:
                state.skipped_n += 1
                return "SKIP", f"dup_cap_vs_{leg.strategy_id}"

    # opposing netting opportunity: close opposing leg instead of adding risk
    if INTERNAL_NETTING_ENABLED:
        if strategy_id == STRAT_OVERHEAT:
            for sid, leg in list(state.legs.items()):
                if sid in TREND_STRATS and leg.sign != sign:
                    state.netted_n += 1
                    return "NET", f"net_vs_{sid}"
        elif strategy_id in TREND_STRATS:
            for sid, leg in list(state.legs.items()):
                if sid == STRAT_OVERHEAT and leg.sign != sign:
                    state.netted_n += 1
                    return "NET", f"net_vs_{sid}"

    # exposure
    projected_gross = state.gross_btc() + abs(float(size_btc))
    if projected_gross > MAX_GROSS_EXPOSURE_BTC + 1e-12:
        return "SKIP", f"gross_cap_{projected_gross:.4f}"

    if abs(float(size_btc)) > ORDER_SIZE_BTC + 1e-12:
        return "SKIP", "lot_over_cap"

    return "ALLOW", "ok"
