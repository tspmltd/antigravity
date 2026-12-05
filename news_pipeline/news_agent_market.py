"""
A2 — NEWS Agent ↔ AgentMarketSource bridge.

NEWS must not call bitFlyer. Optional crypto/FX context comes only from
AgentMarketSource (Feeder IPC). Market Data Foundation untouched.
"""
from __future__ import annotations

import time
from typing import Any, Dict, Optional

try:
    from antigravity.quant_pipeline.agent_market_source import (
        AgentMarketSource,
        get_default_market,
    )
except Exception:  # pragma: no cover — allow news_pipeline import without package path
    AgentMarketSource = None  # type: ignore
    get_default_market = None  # type: ignore


class NewsAgentMarket:
    """NEWS Agent's sole market handle: market.xxx() only."""

    def __init__(self, market: Optional[Any] = None):
        if market is not None:
            self.market = market
        elif get_default_market is not None:
            self.market = get_default_market()
        else:
            self.market = None
        self._last_ctx: Optional[Dict[str, Any]] = None
        self._last_ctx_mono = 0.0

    def context(self, *, min_interval_sec: float = 5.0) -> Dict[str, Any]:
        """Lightweight ambient market state for NEWS hub hooks.

        Low-frequency: NEWS does not need tick-level board. Returns stale=True
        and mid=None when Feeder is down — never invents a venue fallback.
        """
        now = time.monotonic()
        if self._last_ctx is not None and (now - self._last_ctx_mono) < min_interval_sec:
            return self._last_ctx
        if self.market is None:
            ctx = {
                "agent": "NEWS",
                "via": "agent_market_source",
                "available": False,
                "stale": True,
                "mid": None,
                "board_age_ms": None,
                "reason": "market_adapter_unavailable",
            }
            self._last_ctx = ctx
            self._last_ctx_mono = now
            return ctx

        stale = bool(self.market.stale())
        health = self.market.health()
        latest = None if stale else self.market.latest()
        ctx = {
            "agent": "NEWS",
            "via": "agent_market_source",
            "available": latest is not None and not stale,
            "stale": stale,
            "symbol": health.get("symbol"),
            "mid": None if latest is None else latest.get("mid"),
            "best_bid": None if latest is None else latest.get("best_bid"),
            "best_ask": None if latest is None else latest.get("best_ask"),
            "board_age_ms": self.market.board_age(),
            "connected": health.get("connected"),
            "ts_mono": now,
        }
        self._last_ctx = ctx
        self._last_ctx_mono = now
        return ctx


_NEWS_MARKET: Optional[NewsAgentMarket] = None


def get_news_market() -> NewsAgentMarket:
    global _NEWS_MARKET
    if _NEWS_MARKET is None:
        _NEWS_MARKET = NewsAgentMarket()
    return _NEWS_MARKET
