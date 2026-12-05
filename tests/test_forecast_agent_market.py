"""A3 Forecast AgentMarketSource consumer — read confirmation only. No network."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from antigravity.quant_pipeline.agent_market_source import AgentMarketSource
from antigravity.multi_asset.forecast_agent_market import ForecastAgentMarket
from antigravity.multi_asset.alpha_opportunity_engine import ForecastAgent
from antigravity.multi_asset.schemas import MacroImpact
from news_pipeline.market_impact_scorer import MarketEvent


class TestForecastAgentMarket(unittest.TestCase):
    def _feeder(self, tmp: Path, *, stale: bool = False):
        now = int(time.time() * 1000)
        (tmp / "latest.json").write_text(
            json.dumps(
                {
                    "symbol": "FX_BTC_JPY",
                    "wall_ms": now,
                    "board_wall_ms": now,
                    "best_bid": 12900000.0,
                    "best_ask": 12900100.0,
                    "mid": 12900050.0,
                    "stale": stale,
                    "awaiting_snapshot": False,
                    "bids": [{"price": 12900000.0, "size": 0.1}],
                    "asks": [{"price": 12900100.0, "size": 0.1}],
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
                    "board_age_ms": 10,
                    "symbol": "FX_BTC_JPY",
                    "metrics": {"drops": 0, "reconnects": 0, "log_drops": 0},
                }
            ),
            encoding="utf-8",
        )
        (tmp / "executions.jsonl").write_text("", encoding="utf-8")

    def test_read_mid_last_board_age_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._feeder(root)
            src = AgentMarketSource(
                latest_path=root / "latest.json",
                health_path=root / "health.json",
                exec_path=root / "executions.jsonl",
            )
            mkt = ForecastAgentMarket(market=src).read()
            self.assertEqual(mkt["via"], "agent_market_source")
            self.assertFalse(mkt["stale"])
            self.assertEqual(mkt["mid"], 12900050.0)
            self.assertEqual(mkt["last"], 12900050.0)
            self.assertIsInstance(mkt["board_age_ms"], float)
            self.assertTrue(mkt["available"])

    def test_forecast_stamps_market_read_without_changing_injected_price(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._feeder(root)
            src = AgentMarketSource(
                latest_path=root / "latest.json",
                health_path=root / "health.json",
                exec_path=root / "executions.jsonl",
            )
            bridge = ForecastAgentMarket(market=src)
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
            fc = ForecastAgent.generate_forecast(
                event, macro, current_market_price=2000.0, market=bridge
            )
            self.assertIsNotNone(fc)
            assert fc is not None
            self.assertEqual(fc.current_price, 2000.0)  # injected wins; JP not BTC mid
            self.assertIsNotNone(fc.market_read)
            assert fc.market_read is not None
            self.assertEqual(fc.market_read["via"], "agent_market_source")
            self.assertEqual(fc.market_read["mid"], 12900050.0)
            self.assertFalse(fc.market_read["stale"])

    def test_crypto_symbol_uses_feeder_mid_when_no_inject(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._feeder(root)
            src = AgentMarketSource(
                latest_path=root / "latest.json",
                health_path=root / "health.json",
                exec_path=root / "executions.jsonl",
            )
            bridge = ForecastAgentMarket(market=src)
            event = MarketEvent(
                event_type="マクロ",
                name="BTC",
                symbol="FX_BTC_JPY",
                headline_metric="プレミアム+2.0%",
                price_change=8.0,
            )
            macro = MacroImpact(
                impact_score=70,
                level="WARNING",
                primary_event="PTS",
                opportunity_score=80,
                opportunity_type="PTS_MOMENTUM",
            )
            fc = ForecastAgent.generate_forecast(event, macro, market=bridge)
            self.assertIsNotNone(fc)
            assert fc is not None
            self.assertEqual(fc.current_price, 12900050.0)
            self.assertEqual(fc.market_read["last"], 12900050.0)


if __name__ == "__main__":
    unittest.main()
