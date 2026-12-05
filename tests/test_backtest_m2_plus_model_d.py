# -*- coding: utf-8 -*-
"""Tests for M2 + Model D portfolio BT — causal order, metrics, governance."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research.backtest_m2_plus_model_d import (  # noqa: E402
    AUTO_APPLY_LIVE,
    ENFORCE,
    LIVE,
    WIRE,
    Event,
    apply_cross_netting,
    metrics_from_events,
    run_patterns,
)


class TestM2PlusModelD(unittest.TestCase):
    def test_governance(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)

    def test_metrics_pf_maxdd_calmar(self) -> None:
        ev = [
            Event("M2", "BUY", 1.0, 2.0, 10.0),
            Event("M2", "SELL", 3.0, 4.0, -5.0),
            Event("M2", "BUY", 5.0, 6.0, 8.0),
        ]
        m = metrics_from_events(ev, model="T")
        self.assertEqual(m["Trades_N"], 3)
        self.assertAlmostEqual(m["Total_Net_bp"], 13.0, places=5)
        self.assertAlmostEqual(m["Profit_Factor"], 18.0 / 5.0, places=5)
        # equity: 10, 5, 13 → maxDD from peak 10 to 5 = -5
        self.assertAlmostEqual(m["Max_DD_bp"], -5.0, places=5)
        self.assertAlmostEqual(m["Calmar_Ratio"], 13.0 / 5.0, places=5)

    def test_cross_netting_causal_opp(self) -> None:
        m2 = [Event("M2", "BUY", 0.0, 100.0, 5.0, "TF")]
        md = [Event("MODEL_D", "SELL", 10.0, 50.0, -2.0, "MS1x2_PROT_MODEL_D")]
        out, n = apply_cross_netting(m2, md)
        self.assertEqual(n, 1)
        self.assertEqual(len(out), 2)
        # credit on last event
        self.assertAlmostEqual(sum(e.pnl_bp for e in out), 5.0 - 2.0 + 1.0, places=5)

    def test_patterns_ordered(self) -> None:
        m2 = [
            Event("M2", "BUY", 100.0, 110.0, 3.0),
            Event("M2", "SELL", 200.0, 210.0, 1.0),
        ]
        md = [
            Event("MODEL_D", "BUY", 150.0, 160.0, 2.0),
            Event("MODEL_D", "SELL", 250.0, 260.0, -1.0),
        ]
        block = run_patterns(m2, md, "T")
        self.assertEqual(block["patterns"]["P1"]["Trades_N"], 2)
        self.assertEqual(block["patterns"]["P2"]["Trades_N"], 2)
        self.assertEqual(block["patterns"]["P3"]["Trades_N"], 4)
        self.assertEqual(block["patterns"]["P4"]["Trades_N"], 4)
        self.assertAlmostEqual(
            block["patterns"]["P3"]["Total_Net_bp"], 3.0 + 1.0 + 2.0 - 1.0, places=5
        )


if __name__ == "__main__":
    unittest.main()
