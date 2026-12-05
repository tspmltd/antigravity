"""A1 AgentMarketSource — Feeder IPC only. No network / no bitFlyer."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from antigravity.quant_pipeline.agent_market_source import AgentMarketSource
from news_pipeline.news_agent_market import NewsAgentMarket


class TestAgentMarketSource(unittest.TestCase):
    def _write_feeder(self, tmp: Path, *, stale: bool = False, age_offset_ms: int = 0):
        now = int(time.time() * 1000) - age_offset_ms
        latest = {
            "symbol": "FX_BTC_JPY",
            "wall_ms": now,
            "board_wall_ms": now,
            "best_bid": 100.0,
            "best_ask": 101.0,
            "mid": 100.5,
            "best_bid_size": 1.0,
            "best_ask_size": 1.5,
            "bids": [{"price": 100.0, "size": 1.0}],
            "asks": [{"price": 101.0, "size": 1.5}],
            "stale": stale,
            "awaiting_snapshot": False,
            "source": "shared_feeder",
            "rest": False,
        }
        health = {
            "service": "market_feeder",
            "connected": not stale,
            "running": True,
            "stale": stale,
            "awaiting_snapshot": False,
            "board_age_ms": age_offset_ms,
            "symbol": "FX_BTC_JPY",
            "metrics": {"drops": 0, "reconnects": 0, "log_drops": 0, "queue_wait_us": {"p99": 12.0}},
            "policy": {"rest": False, "private_api": False},
        }
        (tmp / "latest.json").write_text(json.dumps(latest), encoding="utf-8")
        (tmp / "health.json").write_text(json.dumps(health), encoding="utf-8")
        # empty at create — AgentMarketSource tails from EOF (new rows only)
        (tmp / "executions.jsonl").write_text("", encoding="utf-8")
        return now

    def test_latest_legacy_health_executions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = self._write_feeder(root)
            m = AgentMarketSource(
                latest_path=root / "latest.json",
                health_path=root / "health.json",
                exec_path=root / "executions.jsonl",
                legacy_interval_sec=1.0,
            )
            lat = m.latest()
            self.assertIsNotNone(lat)
            assert lat is not None
            self.assertEqual(lat["mid"], 100.5)
            self.assertEqual(lat["view"], "latest")
            self.assertFalse(m.stale())
            self.assertIsInstance(m.board_age(), float)
            h = m.health()
            self.assertTrue(h["connected"])
            self.assertEqual(h["mid"], 100.5)
            leg1 = m.legacy(interval_sec=10.0)
            leg2 = m.legacy(interval_sec=10.0)
            self.assertEqual(leg1["mid"], leg2["mid"])
            self.assertEqual(leg2["view"], "legacy")
            # append after cursor is at EOF
            with (root / "executions.jsonl").open("a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {"wall_ms": now, "rows": [{"id": 1, "price": 100.5, "size": 0.01, "side": "BUY"}]}
                    )
                    + "\n"
                )
            rows = m.executions(drain=True)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], 1)
            self.assertEqual(m.executions(drain=True), [])

    def test_stale_when_feeder_flags_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_feeder(root, stale=True)
            m = AgentMarketSource(
                latest_path=root / "latest.json",
                health_path=root / "health.json",
                exec_path=root / "executions.jsonl",
            )
            self.assertTrue(m.stale())
            h = m.health()
            self.assertTrue(h["stale"])

    def test_news_bridge_uses_market_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_feeder(root)
            m = AgentMarketSource(
                latest_path=root / "latest.json",
                health_path=root / "health.json",
                exec_path=root / "executions.jsonl",
            )
            news = NewsAgentMarket(market=m)
            ctx = news.context(min_interval_sec=0.0)
            self.assertEqual(ctx["via"], "agent_market_source")
            self.assertTrue(ctx["available"])
            self.assertEqual(ctx["mid"], 100.5)
            self.assertFalse(ctx["stale"])


if __name__ == "__main__":
    unittest.main()
