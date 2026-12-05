"""A4 Alpha AgentMarketSource consumer — read/feature confirmation. No network."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from antigravity.quant_pipeline.agent_market_source import AgentMarketSource
from antigravity.multi_asset.alpha_agent_market import AlphaAgentMarket
from antigravity.multi_asset.pods.crypto.crypto_alpha_agent import CryptoAlphaAgent


class TestAlphaAgentMarket(unittest.TestCase):
    def _feeder(self, tmp: Path, *, stale: bool = False):
        now = int(time.time() * 1000)
        (tmp / "latest.json").write_text(
            json.dumps(
                {
                    "symbol": "FX_BTC_JPY",
                    "wall_ms": now,
                    "board_wall_ms": now,
                    "best_bid": 10000000.0,
                    "best_ask": 10000200.0,
                    "mid": 10000100.0,
                    "best_bid_size": 2.0,
                    "best_ask_size": 1.0,
                    "bid_levels": 10,
                    "ask_levels": 12,
                    "stale": stale,
                    "awaiting_snapshot": False,
                    "bids": [{"price": 10000000.0, "size": 2.0}],
                    "asks": [{"price": 10000200.0, "size": 1.0}],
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
                    "board_age_ms": 5,
                    "symbol": "FX_BTC_JPY",
                    "metrics": {"drops": 0, "reconnects": 0, "log_drops": 0},
                }
            ),
            encoding="utf-8",
        )
        (tmp / "executions.jsonl").write_text(
            json.dumps(
                {
                    "wall_ms": now,
                    "rows": [
                        {"id": 1, "price": 10000100.0, "size": 0.5, "side": "BUY"},
                        {"id": 2, "price": 10000050.0, "size": 0.2, "side": "SELL"},
                    ],
                }
            )
            + "\n",
            encoding="utf-8",
        )

    def test_read_and_features(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._feeder(root)
            src = AgentMarketSource(
                latest_path=root / "latest.json",
                health_path=root / "health.json",
                exec_path=root / "executions.jsonl",
            )
            # start cursor at 0 so peek sees the written batch
            src._exec_offset = 0
            am = AlphaAgentMarket(market=src)
            mkt = am.read()
            self.assertEqual(mkt["via"], "agent_market_source")
            self.assertFalse(mkt["stale"])
            self.assertEqual(mkt["mid"], 10000100.0)
            self.assertGreaterEqual(mkt["exec_count"], 1)
            feat = am.features()
            self.assertEqual(feat["imbalance"], 2.0)
            self.assertIsNotNone(feat["micro_price"])
            self.assertEqual(feat["depth_bid_levels"], 10)
            self.assertGreater(feat["taker_delta"], 0)
            sig = am.micro_signal()
            self.assertIsNotNone(sig)
            assert sig is not None
            self.assertEqual(sig.asset_class, "BTC")
            self.assertGreater(sig.imbalance_ratio, 1.0)

    def test_evaluate_from_feeder_no_trading(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._feeder(root)
            src = AgentMarketSource(
                latest_path=root / "latest.json",
                health_path=root / "health.json",
                exec_path=root / "executions.jsonl",
            )
            src._exec_offset = 0
            am = AlphaAgentMarket(market=src)
            out = CryptoAlphaAgent().evaluate_from_feeder(market=am)
            self.assertFalse(out["trading"])
            self.assertIn(out["action"], ("BUY", "SELL", "HOLD"))
            self.assertEqual(out["market_read"]["via"], "agent_market_source")
            self.assertIsNotNone(out["features"]["imbalance"])

    def test_stale_suppresses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._feeder(root, stale=True)
            src = AgentMarketSource(
                latest_path=root / "latest.json",
                health_path=root / "health.json",
                exec_path=root / "executions.jsonl",
            )
            out = CryptoAlphaAgent().evaluate_from_feeder(market=AlphaAgentMarket(market=src))
            self.assertEqual(out["action"], "HOLD")
            self.assertEqual(out["reason"], "feeder_stale_suppress")
            self.assertFalse(out["trading"])


if __name__ == "__main__":
    unittest.main()
