"""
A3 — Forecast Agent ↔ AgentMarketSource bridge.

Forecast reads mid/last/board_age/stale/health via market.xxx() only.
No bitFlyer. Not used for order decisions (A3 = read confirmation).
Market Data Foundation untouched.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

try:
    from antigravity.quant_pipeline.agent_market_source import (
        AgentMarketSource,
        get_default_market,
    )
except Exception:  # pragma: no cover
    AgentMarketSource = None  # type: ignore
    get_default_market = None  # type: ignore


class ForecastAgentMarket:
    """Forecast Agent's sole market handle: market.xxx() only."""

    def __init__(self, market: Optional[Any] = None):
        if market is not None:
            self.market = market
        elif get_default_market is not None:
            self.market = get_default_market()
        else:
            self.market = None

    def read(self) -> Dict[str, Any]:
        """A3 confirmation read: mid / last / board_age / stale / health.

        Feeder latest has no separate last-trade field — last := mid.
        When Feeder is STALE, mid/last are None (no venue fallback).
        """
        if self.market is None:
            return {
                "agent": "Forecast",
                "via": "agent_market_source",
                "available": False,
                "stale": True,
                "mid": None,
                "last": None,
                "board_age_ms": None,
                "connected": False,
                "health": {},
                "reason": "market_adapter_unavailable",
            }
        stale = bool(self.market.stale())
        health = self.market.health()
        latest = None if stale else self.market.latest()
        mid = None if latest is None else latest.get("mid")
        return {
            "agent": "Forecast",
            "via": "agent_market_source",
            "available": latest is not None and not stale and mid is not None,
            "stale": stale,
            "mid": mid,
            "last": mid,  # Feeder latest-state: last ≈ mid
            "board_age_ms": self.market.board_age(),
            "best_bid": None if latest is None else latest.get("best_bid"),
            "best_ask": None if latest is None else latest.get("best_ask"),
            "symbol": health.get("symbol"),
            "connected": health.get("connected"),
            "health": {
                "connected": health.get("connected"),
                "running": health.get("running"),
                "drops": health.get("drops"),
                "reconnects": health.get("reconnects"),
                "queue_wait_p99_us": health.get("queue_wait_p99_us"),
            },
        }


_FORECAST_MARKET: Optional[ForecastAgentMarket] = None


def get_forecast_market() -> ForecastAgentMarket:
    global _FORECAST_MARKET
    if _FORECAST_MARKET is None:
        _FORECAST_MARKET = ForecastAgentMarket()
    return _FORECAST_MARKET
