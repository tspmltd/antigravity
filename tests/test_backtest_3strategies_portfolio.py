# -*- coding: utf-8 -*-
"""Tests for 3-strategy portfolio BT — causal order, dup-cap, netting, governance."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research.backtest_3strategies_portfolio import (  # noqa: E402
    AUTO_APPLY_LIVE,
    ENFORCE,
    LIVE,
    STRAT_BREAKOUT,
    STRAT_OVERHEAT,
    STRAT_TAKER,
    WIRE,
    Trade,
    sim_model1,
    sim_model2,
    sim_model3,
)


class TestPortfolio3(unittest.TestCase):
    def test_governance(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)

    def test_causal_order_no_future_skip(self) -> None:
        # Later trend cannot block earlier trend; earlier blocks later same-dir
        trades = [
            Trade(STRAT_BREAKOUT, "BUY", 100.0, 200.0, 5.0, 1.0, 1.0),
            Trade(STRAT_TAKER, "BUY", 150.0, 180.0, 3.0, 1.0, 1.0),  # overlaps → skip
            Trade(STRAT_TAKER, "BUY", 250.0, 300.0, 4.0, 1.0, 1.0),  # after BO exit → keep
        ]
        r = sim_model2(trades)
        self.assertEqual(r.skipped_dup_n, 1)
        self.assertEqual(r.trades_n, 2)
        self.assertAlmostEqual(r.total_net_bp, 5.0 + 4.0, places=5)

    def test_same_dir_cap_and_opp_netting(self) -> None:
        trades = [
            Trade(STRAT_BREAKOUT, "BUY", 0.0, 100.0, 10.0, 1.0, 1.0),
            Trade(STRAT_OVERHEAT, "SELL", 20.0, 80.0, -2.0, 1.0, 1.0),  # opp → netting
            Trade(STRAT_TAKER, "BUY", 30.0, 90.0, 7.0, 1.0, 1.0),  # same dir as BO → skip
        ]
        r2 = sim_model2(trades)
        self.assertEqual(r2.skipped_dup_n, 1)
        self.assertGreaterEqual(r2.netted_n, 1)
        # accepted: BO + OH, plus 1bp netting credit
        self.assertEqual(r2.trades_n, 2)
        self.assertAlmostEqual(r2.total_net_bp, 10.0 - 2.0 + 1.0, places=5)

        r1 = sim_model1(trades)
        self.assertEqual(r1.skipped_dup_n, 0)
        self.assertEqual(r1.trades_n, 3)
        self.assertAlmostEqual(r1.total_net_bp, 10.0 - 2.0 + 7.0, places=5)

    def test_model3_weight(self) -> None:
        trades = [
            Trade(STRAT_OVERHEAT, "BUY", 0.0, 50.0, 10.0, 1.0, 1.0),
            Trade(STRAT_BREAKOUT, "BUY", 60.0, 100.0, 4.0, 1.0, 1.0),
        ]
        r = sim_model3(trades)
        self.assertEqual(r.trades_n, 2)
        self.assertAlmostEqual(r.total_net_bp, 10.0 * 1.5 + 4.0 * 1.0, places=5)
        self.assertGreater(r.avg_size, 1.0)


if __name__ == "__main__":
    unittest.main()
