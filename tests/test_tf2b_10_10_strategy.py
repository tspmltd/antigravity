"""Unit tests for TF2B_10.10 two-sided rank gates."""
from __future__ import annotations

import time
import unittest

from antigravity.strategies.tf2b_10_10_strategy import CALIB_MIN, TF2B_10_10_Strategy


class TestTF2B1010(unittest.TestCase):
    def _feed_rank_window(self, strat: TF2B_10_10_Strategy, t0: float) -> None:
        # 10 low, 10 mid, 10 high imbalance bars to populate rank window.
        vals = [-0.2] * 10 + [0.0] * 10 + [0.2] * 10
        for i, imb in enumerate(vals):
            strat.on_tick(
                mid_price=10_000_000.0 + i,
                best_bid=9_999_000.0,
                best_ask=10_001_000.0,
                bid_depth_1=0.01,
                ask_depth_1=0.01,
                total_ask_depth=30.0,
                total_bid_depth=30.0,
                imbalance=imb,
                now=t0 + i * 10.0,
            )

    def test_buy_on_high_rank(self):
        strat = TF2B_10_10_Strategy({})
        t0 = time.time() - 50 * 10.0
        self._feed_rank_window(strat, t0)
        self.assertGreaterEqual(len(strat._imb_hist), CALIB_MIN)
        # Flatten any position from bootstrap entries during feed.
        strat.position_side = None
        strat.cooldown_until_ms = 0
        res = strat.on_tick(
            mid_price=10_000_500.0,
            best_bid=9_999_000.0,
            best_ask=10_001_000.0,
            total_ask_depth=28.0,
            total_bid_depth=30.0,
            imbalance=0.25,
            now=t0 + 50 * 10.0,
        )
        self.assertEqual(res["action"], "buy")

    def test_sell_on_low_rank(self):
        strat = TF2B_10_10_Strategy({})
        t0 = time.time() - 50 * 10.0
        self._feed_rank_window(strat, t0)
        strat.position_side = None
        strat.cooldown_until_ms = 0
        res = strat.on_tick(
            mid_price=10_000_500.0,
            best_bid=9_999_000.0,
            best_ask=10_001_000.0,
            total_ask_depth=30.0,
            total_bid_depth=28.0,
            imbalance=-0.25,
            now=t0 + 50 * 10.0,
        )
        self.assertEqual(res["action"], "sell")

    def test_mid_rank_holds(self):
        strat = TF2B_10_10_Strategy({})
        t0 = time.time() - 50 * 10.0
        self._feed_rank_window(strat, t0)
        strat.position_side = None
        strat.cooldown_until_ms = 0
        res = strat.on_tick(
            mid_price=10_000_500.0,
            best_bid=9_999_000.0,
            best_ask=10_001_000.0,
            total_ask_depth=30.0,
            total_bid_depth=30.0,
            imbalance=0.0,
            now=t0 + 50 * 10.0,
        )
        self.assertEqual(res["action"], "hold")

    def test_bootstrap_sell_when_ask_heavy(self):
        strat = TF2B_10_10_Strategy({})
        t0 = time.time() - 20 * 10.0
        for i in range(12):
            strat.on_tick(
                mid_price=10_000_000.0 + i,
                best_bid=9_999_000.0,
                best_ask=10_001_000.0,
                total_ask_depth=30.0,
                total_bid_depth=30.0,
                imbalance=0.0,
                now=t0 + i * 10.0,
            )
        strat.position_side = None
        strat.cooldown_until_ms = 0
        res = strat.on_tick(
            mid_price=10_000_500.0,
            best_bid=9_999_000.0,
            best_ask=10_001_000.0,
            total_ask_depth=30.0,
            total_bid_depth=25.0,
            imbalance=-0.12,
            now=t0 + 20 * 10.0,
        )
        self.assertEqual(res["action"], "sell")


if __name__ == "__main__":
    unittest.main()
