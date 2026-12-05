"""D1 FeederBoardSource unit tests. No network."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from antigravity.quant_pipeline.feeder_board_source import (
    FeederBoardSource,
    SOURCE_LIVE_BOARD,
    SOURCE_SHARED,
    resolve_market_source,
)
from antigravity.quant_pipeline.schema import OrderbookMicroSnapshot


class TestFeederBoardSource(unittest.TestCase):
    def test_resolve_default_is_legacy(self):
        self.assertEqual(resolve_market_source(None), SOURCE_LIVE_BOARD)
        self.assertEqual(resolve_market_source("live_board_feed"), SOURCE_LIVE_BOARD)
        self.assertEqual(resolve_market_source("shared_feeder"), SOURCE_SHARED)

    def test_reads_latest_into_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            latest = Path(tmp) / "latest.json"
            execs = Path(tmp) / "executions.jsonl"
            now = 1_700_000_000_000
            latest.write_text(
                json.dumps(
                    {
                        "board_wall_ms": now,
                        "mid": 100.5,
                        "stale": False,
                        "awaiting_snapshot": False,
                        "bids": [{"price": 100.0, "size": 1.0}, {"price": 99.0, "size": 2.0}],
                        "asks": [{"price": 101.0, "size": 1.5}],
                    }
                ),
                encoding="utf-8",
            )
            execs.write_text(
                json.dumps({"wall_ms": now, "rows": [{"id": 1, "price": 101.0, "size": 0.2, "side": "BUY"}]})
                + "\n",
                encoding="utf-8",
            )
            ingestion = MagicMock()
            expected = OrderbookMicroSnapshot(
                timestamp=now,
                latency_ms=1.0,
                best_bid=100.0,
                best_ask=101.0,
                mid_price=100.5,
                micro_price=100.5,
                micro_dev=0.0,
                bid_depth_1=1.0,
                ask_depth_1=1.5,
                total_bid_depth=3.0,
                total_ask_depth=1.5,
                imbalance=0.0,
                taker_volume_bid=0.0,
                taker_volume_ask=0.2,
                taker_aggressiveness=0.0,
            )
            ingestion.process_board_data.return_value = expected
            src = FeederBoardSource(ingestion, latest_path=latest, exec_path=execs, max_stale_ms=1e12)
            src.start()
            # Pretend file existed empty at start so we read from 0
            src._exec_offset = 0
            snap = src.get(0.1)
            self.assertIs(snap, expected)
            args, kwargs = ingestion.process_board_data.call_args
            board = args[0]
            self.assertEqual(board["taker_volume_ask"], 0.2)
            self.assertEqual(len(board["bids"]), 2)


if __name__ == "__main__":
    unittest.main()
