"""
A5 — Strategy Agent ↔ AgentMarketSource bridge.

Strategy reads latest / executions / board_age / stale / health via market.xxx() only.
No bitFlyer. A5 = read confirmation; not wired to orders.
Market Data Foundation untouched.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

try:
    from antigravity.quant_pipeline.agent_market_source import get_default_market
except Exception:  # pragma: no cover
    get_default_market = None  # type: ignore


class StrategyAgentMarket:
    """Strategy Agent's sole market handle: market.xxx() only."""

    def __init__(self, market: Optional[Any] = None):
        if market is not None:
            self.market = market
        elif get_default_market is not None:
            self.market = get_default_market()
        else:
            self.market = None

    def read(self) -> Dict[str, Any]:
        """A5 confirmation: latest / executions / board_age / stale / health."""
        if self.market is None:
            return {
                "agent": "Strategy",
                "via": "agent_market_source",
                "available": False,
                "stale": True,
                "mid": None,
                "last": None,
                "board_age_ms": None,
                "exec_count": 0,
                "connected": False,
                "health": {},
                "reason": "market_adapter_unavailable",
            }
        stale = bool(self.market.stale())
        health = self.market.health()
        latest = None if stale else self.market.latest()
        execs = [] if stale else self.market.executions(drain=False, max_rows=50)
        mid = None if latest is None else latest.get("mid")
        return {
            "agent": "Strategy",
            "via": "agent_market_source",
            "available": latest is not None and not stale and mid is not None,
            "stale": stale,
            "mid": mid,
            "last": mid,
            "board_age_ms": self.market.board_age(),
            "best_bid": None if latest is None else latest.get("best_bid"),
            "best_ask": None if latest is None else latest.get("best_ask"),
            "exec_count": len(execs),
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


_STRATEGY_MARKET: Optional[StrategyAgentMarket] = None


def get_strategy_market() -> StrategyAgentMarket:
    global _STRATEGY_MARKET
    if _STRATEGY_MARKET is None:
        _STRATEGY_MARKET = StrategyAgentMarket()
    return _STRATEGY_MARKET
