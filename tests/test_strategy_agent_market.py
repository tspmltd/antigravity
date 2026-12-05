"""A5 Strategy AgentMarketSource consumer — read confirmation. No network / no orders."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from antigravity.quant_pipeline.agent_market_source import AgentMarketSource
from antigravity.multi_asset.strategy_agent_market import StrategyAgentMarket
from antigravity.multi_asset.alpha_opportunity_engine import ForecastAgent, StrategyAgent
from antigravity.multi_asset.schemas import MacroImpact
from news_pipeline.market_impact_scorer import MarketEvent


class TestStrategyAgentMarket(unittest.TestCase):
    def _feeder(self, tmp: Path, *, stale: bool = False):
        now = int(time.time() * 1000)
        (tmp / "latest.json").write_text(
            json.dumps(
                {
                    "symbol": "FX_BTC_JPY",
                    "wall_ms": now,
                    "board_wall_ms": now,
                    "best_bid": 100.0,
                    "best_ask": 101.0,
                    "mid": 100.5,
                    "stale": stale,
                    "awaiting_snapshot": False,
                    "bids": [{"price": 100.0, "size": 1.0}],
                    "asks": [{"price": 101.0, "size": 1.0}],
                }
            ),
            encoding="utf-8",
        )
        (tmp / "health.json").write_text(
            json.dumps(
                {
                    "connected": not stale,
                    "running": True,
                    "stale": stale,
                    "awaiting_snapshot": False,
                    "board_age_ms": 3,
                    "symbol": "FX_BTC_JPY",
                    "metrics": {"drops": 0, "reconnects": 0, "log_drops": 0},
                }
            ),
            encoding="utf-8",
        )
        (tmp / "executions.jsonl").write_text(
            json.dumps({"wall_ms": now, "rows": [{"id": 1, "side": "BUY", "size": 0.1}]}) + "\n",
            encoding="utf-8",
        )

    def _forecast(self, market):
        event = MarketEvent(
            event_type="TOB",
            name="東京機械",
            symbol="6335",
            headline_metric="公開買付 買付価格2500円 (プレミアム+25.0%)",
        )
        macro = MacroImpact(
            impact_score=75,
            level="WARNING",
            primary_event="TOB",
            opportunity_score=95,
            opportunity_type="TOB_ARBITRAGE",
            is_special_event=True,
        )
        from antigravity.multi_asset.forecast_agent_market import ForecastAgentMarket

        return ForecastAgent.generate_forecast(
            event, macro, current_market_price=2000.0, market=ForecastAgentMarket(market=market)
        )

    def test_read_and_formulate_no_trading(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._feeder(root)
            src = AgentMarketSource(
                latest_path=root / "latest.json",
                health_path=root / "health.json",
                exec_path=root / "executions.jsonl",
            )
            sm = StrategyAgentMarket(market=src)
            mkt = sm.read()
            self.assertEqual(mkt["via"], "agent_market_source")
            self.assertFalse(mkt["stale"])
            self.assertEqual(mkt["mid"], 100.5)
            fc = self._forecast(src)
            self.assertIsNotNone(fc)
            plan = StrategyAgent.formulate_plan(fc, current_price=2000.0, market=sm)
            self.assertFalse(plan.trading)
            self.assertEqual(plan.order_style, "PEG_v2")
            self.assertEqual(plan.action, "BUY")
            self.assertEqual(plan.market_read["via"], "agent_market_source")
            self.assertEqual(plan.market_read["mid"], 100.5)

    def test_stale_forces_hold(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._feeder(root, stale=True)
            src = AgentMarketSource(
                latest_path=root / "latest.json",
                health_path=root / "health.json",
                exec_path=root / "executions.jsonl",
            )
            # forecast needs healthy feeder for stamp; use healthy for forecast then stale for strategy
            healthy = Path(tmp) / "healthy"
            healthy.mkdir()
            self._feeder(healthy, stale=False)
            hsrc = AgentMarketSource(
                latest_path=healthy / "latest.json",
                health_path=healthy / "health.json",
                exec_path=healthy / "executions.jsonl",
            )
            fc = self._forecast(hsrc)
            plan = StrategyAgent.formulate_plan(
                fc, market=StrategyAgentMarket(market=src)
            )
            self.assertEqual(plan.action, "HOLD")
            self.assertFalse(plan.trading)
            self.assertTrue(plan.market_read["stale"])


if __name__ == "__main__":
    unittest.main()
