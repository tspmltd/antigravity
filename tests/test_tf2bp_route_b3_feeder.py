"""CSR-616 Route B3 — soak primary board is shared_feeder. REST is fallback."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from antigravity.quant_pipeline.feeder_board_source import read_feeder_board
from antigravity.quant_pipeline import run_micro_live_soak_csr574 as soak


def _latest(*, stale=False, age_ms=100, mid=10000000.0):
    now = 1_700_000_000_000
    return {
        "stale": stale,
        "awaiting_snapshot": False,
        "board_wall_ms": now - age_ms,
        "mid": mid,
        "bids": [{"price": mid - 10, "size": 1.0}],
        "asks": [{"price": mid + 10, "size": 1.0}],
    }


class TestRouteB3Feeder(unittest.TestCase):
    def test_fresh_feeder_is_primary(self):
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "latest.json"
        path.write_text(json.dumps(_latest(age_ms=200)), encoding="utf-8")
        board = read_feeder_board(path, max_stale_ms=5000, now_ms=1_700_000_000_000)
        self.assertIsNotNone(board)
        self.assertEqual(board["source"], "shared_feeder")
        tmp.cleanup()

    def test_stale_feeder_returns_none(self):
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "latest.json"
        path.write_text(json.dumps(_latest(stale=True)), encoding="utf-8")
        self.assertIsNone(read_feeder_board(path, now_ms=1_700_000_000_000))
        tmp.cleanup()

    def test_old_board_returns_none(self):
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "latest.json"
        path.write_text(json.dumps(_latest(age_ms=20_000)), encoding="utf-8")
        self.assertIsNone(read_feeder_board(path, max_stale_ms=5000, now_ms=1_700_000_000_000))
        tmp.cleanup()

    def test_fetch_market_uses_feeder_without_rest(self):
        feeder = {
            "mid_price": 10.0,
            "bids": [{"price": 9.0, "size": 1}],
            "asks": [{"price": 11.0, "size": 1}],
            "source": "shared_feeder",
        }
        with patch.object(soak, "_read_feeder_board", return_value=feeder), patch.object(
            soak, "_fetch_board", side_effect=AssertionError("REST must not run")
        ), patch.object(
            soak, "_fetch_exec_vols", side_effect=AssertionError("REST exec must not run")
        ):
            board, vols, src = soak._fetch_market("FX_BTC_JPY")
        self.assertEqual(src, "shared_feeder")
        self.assertEqual(board["mid_price"], 10.0)
        self.assertEqual(vols["buy"], 0.0)

    def test_fetch_market_falls_back_to_rest(self):
        rest_board = {"mid_price": 20.0, "bids": [], "asks": []}
        with patch.object(soak, "_read_feeder_board", return_value=None), patch.object(
            soak, "_fetch_board", return_value=rest_board
        ), patch.object(soak, "_fetch_exec_vols", return_value={"buy": 1.0, "sell": 2.0}):
            board, vols, src = soak._fetch_market("FX_BTC_JPY")
        self.assertEqual(src, "rest_fallback")
        self.assertEqual(board["mid_price"], 20.0)
        self.assertEqual(vols["sell"], 2.0)


if __name__ == "__main__":
    unittest.main()
