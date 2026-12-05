"""
A4 — Alpha Agent ↔ AgentMarketSource bridge.

Alpha reads latest / executions / board_age / stale / health via market.xxx() only.
Builds MicroSignal/state features from Feeder IPC — no bitFlyer.
A4 = read + feature confirmation; not used for order decisions.
Market Data Foundation untouched.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from .schemas import MicroSignal
from .pods.crypto.crypto_micro_agent import CryptoMicroAgent

try:
    from antigravity.quant_pipeline.agent_market_source import (
        AgentMarketSource,
        get_default_market,
    )
except Exception:  # pragma: no cover
    AgentMarketSource = None  # type: ignore
    get_default_market = None  # type: ignore


class AlphaAgentMarket:
    """Alpha Agent's sole market handle: market.xxx() only."""

    def __init__(self, market: Optional[Any] = None):
        if market is not None:
            self.market = market
        elif get_default_market is not None:
            self.market = get_default_market()
        else:
            self.market = None
        self._micro = CryptoMicroAgent()

    def read(self) -> Dict[str, Any]:
        """A4 confirmation: latest + executions peek + board_age + stale + health."""
        if self.market is None:
            return {
                "agent": "Alpha",
                "via": "agent_market_source",
                "available": False,
                "stale": True,
                "mid": None,
                "last": None,
                "board_age_ms": None,
                "exec_count": 0,
                "connected": False,
                "reason": "market_adapter_unavailable",
            }
        stale = bool(self.market.stale())
        health = self.market.health()
        latest = None if stale else self.market.latest()
        execs = [] if stale else self.market.executions(drain=False, max_rows=100)
        mid = None if latest is None else latest.get("mid")
        return {
            "agent": "Alpha",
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

    def features(self) -> Dict[str, Any]:
        """OrderBook-aligned features from Feeder latest + recent executions.

        imbalance / micro_price / depth / spread / taker_aggressiveness.
        Returns empty feature set when STALE (no venue fallback).
        """
        base = {
            "imbalance": None,
            "micro_price": None,
            "depth_bid_levels": None,
            "depth_ask_levels": None,
            "spread_jpy": None,
            "taker_aggressiveness": None,
            "taker_delta": None,
            "stale": True,
        }
        if self.market is None or self.market.stale():
            return base
        latest = self.market.latest()
        if latest is None:
            return base
        bid = float(latest.get("best_bid") or 0.0)
        ask = float(latest.get("best_ask") or 0.0)
        bid_sz = float(latest.get("best_bid_size") or 0.0)
        ask_sz = float(latest.get("best_ask_size") or 0.0)
        mid = float(latest.get("mid") or 0.0) or ((bid + ask) / 2.0 if bid and ask else 0.0)
        spread = max(0.0, ask - bid) if bid and ask else None
        imbalance = (bid_sz / ask_sz) if ask_sz > 0 else None
        if bid > 0 and ask > 0 and (bid_sz + ask_sz) > 0:
            micro_price = (bid * ask_sz + ask * bid_sz) / (bid_sz + ask_sz)
        else:
            micro_price = mid or None

        execs = self.market.executions(drain=False, max_rows=100)
        buy_sz = sell_sz = 0.0
        for row in execs:
            side = str(row.get("side") or "").upper()
            sz = float(row.get("size") or 0.0)
            # Feeder rows: side BUY = taker buy, SELL = taker sell
            if side in ("BUY", "B"):
                buy_sz += sz
            elif side in ("SELL", "S"):
                sell_sz += sz
        taker_delta = buy_sz - sell_sz
        tot = buy_sz + sell_sz
        taker_aggr = (buy_sz / tot) if tot > 0 else 0.5

        return {
            "imbalance": None if imbalance is None else round(imbalance, 4),
            "micro_price": None if micro_price is None else round(float(micro_price), 1),
            "depth_bid_levels": latest.get("bid_levels"),
            "depth_ask_levels": latest.get("ask_levels"),
            "spread_jpy": None if spread is None else round(spread, 1),
            "taker_aggressiveness": round(taker_aggr, 4),
            "taker_delta": round(taker_delta, 6),
            "mid": mid,
            "stale": False,
        }

    def _market_data_for_micro(self) -> Optional[Dict[str, Any]]:
        if self.market is None or self.market.stale():
            return None
        latest = self.market.latest()
        if latest is None:
            return None
        feat = self.features()
        return {
            "symbol": latest.get("symbol") or "FX_BTC_JPY",
            "bid_price": float(latest.get("best_bid") or 0.0),
            "ask_price": float(latest.get("best_ask") or 0.0),
            "bid_vol": float(latest.get("best_bid_size") or 0.01),
            "ask_vol": float(latest.get("best_ask_size") or 0.01),
            "taker_delta": float(feat.get("taker_delta") or 0.0),
            "timestamp": time.time(),
        }

    def micro_signal(self) -> Optional[MicroSignal]:
        """Build MicroSignal/state from Feeder — Alpha's primary input shape."""
        md = self._market_data_for_micro()
        if md is None:
            return None
        return self._micro.evaluate_micro(md)


_ALPHA_MARKET: Optional[AlphaAgentMarket] = None


def get_alpha_market() -> AlphaAgentMarket:
    global _ALPHA_MARKET
    if _ALPHA_MARKET is None:
        _ALPHA_MARKET = AlphaAgentMarket()
    return _ALPHA_MARKET
