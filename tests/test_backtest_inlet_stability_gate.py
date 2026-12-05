# -*- coding: utf-8 -*-
"""Tests for inlet microstructure stability gate BT — as-of causality, side symmetry, locks."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research.backtest_inlet_stability_gate import (  # noqa: E402
    AUTO_APPLY_LIVE,
    ENFORCE,
    LIVE,
    WIRE,
    BoardSnap,
    JoinedTrade,
    asof_join,
    metrics,
    tier1_pass,
    tier2_pass,
)
from scripts.research.backtest_m2_plus_model_d import Event  # noqa: E402
from scripts.research import backtest_inlet_stability_gate as mod  # noqa: E402


class TestInletStabilityGate(unittest.TestCase):
    def test_governance_lock(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)

    def test_asof_strict_past(self) -> None:
        snaps = [
            BoardSnap(10.0, -0.1, 0.2, 0.2, 0.5),
            BoardSnap(20.0, 0.1, -0.1, -0.1, 2.0),
            BoardSnap(30.0, -0.2, 0.3, 0.3, 0.1),
        ]
        ts_list = [s.ts for s in snaps]
        # entry at 20.0 must take board_ts=10.0 (< 20), not 20.0
        hit = asof_join(20.0, "BUY", ts_list, snaps)
        self.assertIsNotNone(hit)
        assert hit is not None
        snap, q, _rep, _cv = hit
        self.assertEqual(snap.ts, 10.0)
        self.assertLess(snap.ts, 20.0)
        self.assertEqual(q, -0.1)  # bid side

        hit2 = asof_join(20.0001, "BUY", ts_list, snaps)
        self.assertIsNotNone(hit2)
        assert hit2 is not None
        self.assertEqual(hit2[0].ts, 20.0)
        self.assertLess(hit2[0].ts, 20.0001)

        self.assertIsNone(asof_join(5.0, "BUY", ts_list, snaps))

    def test_buy_sell_side_symmetry(self) -> None:
        snaps = [BoardSnap(10.0, -1.0, 2.0, 0.5, 0.1)]
        ts_list = [10.0]
        fb = asof_join(11.0, "BUY", ts_list, snaps)
        fs = asof_join(11.0, "SELL", ts_list, snaps)
        self.assertIsNotNone(fb)
        self.assertIsNotNone(fs)
        assert fb is not None and fs is not None
        self.assertEqual(fb[1], -1.0)  # bid depletion for BUY
        self.assertEqual(fs[1], 2.0)  # ask depletion for SELL
        self.assertNotEqual(fb[1], fs[1])

    def test_pass_rate_and_tiers(self) -> None:
        trades = [
            JoinedTrade("M2", "BUY", 1, 2, 10.0, "A", 0.5, -0.1, 0.2, 0.5),
            JoinedTrade("M2", "BUY", 3, 4, -5.0, "A", 2.5, 0.5, -0.1, 0.5),
            JoinedTrade("M2", "SELL", 5, 6, 8.0, "A", 4.5, -0.2, 0.1, 2.0),
            JoinedTrade("M2", "SELL", 7, 8, 1.0, "A", None, None, None, None),
        ]
        m0, _k0 = mod.apply_tier(trades, 0)
        self.assertEqual(m0["Trades_N"], 4)
        self.assertAlmostEqual(m0["Pass_Rate_pct"], 100.0, places=3)

        m1, k1 = mod.apply_tier(trades, 1)
        self.assertEqual(len(k1), 2)
        self.assertAlmostEqual(m1["Pass_Rate_pct"], 50.0, places=3)

        m2, k2 = mod.apply_tier(trades, 2)
        self.assertEqual(len(k2), 1)
        self.assertAlmostEqual(m2["Pass_Rate_pct"], 25.0, places=3)

        self.assertTrue(tier1_pass(trades[0], None))  # type: ignore[arg-type]
        self.assertFalse(tier2_pass(trades[2], None))  # type: ignore[arg-type]

    def test_metrics_pass_rate(self) -> None:
        m = metrics([10.0, -5.0], attempted=10, passed=2)
        self.assertEqual(m["Trades_N"], 2)
        self.assertAlmostEqual(m["Pass_Rate_pct"], 20.0, places=4)
        self.assertAlmostEqual(m["Total_Net_bp"], 5.0, places=5)

    def test_join_events_causal(self) -> None:
        snaps = [
            BoardSnap(100.0, -0.2, 0.1, 0.3, 0.4),
            BoardSnap(200.0, 0.9, -0.5, -0.5, 3.0),
        ]
        ts_list = [s.ts for s in snaps]
        evs = [
            Event("M2", "BUY", 150.0, 160.0, 1.0, "T"),
            Event("M2", "SELL", 250.0, 260.0, 2.0, "T"),
        ]
        joined = mod.join_events(evs, ts_list, snaps)
        self.assertTrue(joined[0].joined)
        self.assertEqual(joined[0].board_ts, 100.0)
        self.assertLess(joined[0].board_ts, joined[0].entry_ts)
        self.assertEqual(joined[0].queue_depletion_rate_side, -0.2)
        self.assertEqual(joined[1].board_ts, 200.0)
        self.assertLess(joined[1].board_ts, joined[1].entry_ts)
        self.assertEqual(joined[1].queue_depletion_rate_side, -0.5)


if __name__ == "__main__":
    unittest.main()
