# -*- coding: utf-8 -*-
"""M2 LIVE promotion preflight — gates, lot, daily cap, dup/netting, governance."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.live.m2_portfolio_live import (  # noqa: E402
    AUTO_APPLY_LIVE as M2_AUTO,
    ENFORCE as M2_ENFORCE,
    LIVE as M2_LIVE,
    MAX_GROSS_EXPOSURE_BTC,
    ORDER_SIZE_BTC,
    WIRE as M2_WIRE,
)
from scripts.live.m2_portfolio_live.preflight import (  # noqa: E402
    bp_to_jpy,
    jpy_risk_block,
    recommend_daily_cap,
    safety_checklist,
)
from scripts.research.m2_live_promotion_preflight import (  # noqa: E402
    AUTO_APPLY_LIVE,
    ENFORCE,
    LIVE,
    WIRE,
    gate_m2,
    gate_strat,
    sim_model2_accepted,
)
from scripts.research.backtest_3strategies_portfolio import Trade  # noqa: E402


class TestM2LivePromotionPreflight(unittest.TestCase):
    def test_governance_lock(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)
        self.assertEqual(M2_WIRE, "NO")
        self.assertEqual(M2_ENFORCE, 0)
        self.assertEqual(M2_LIVE, "OFF")
        self.assertIs(M2_AUTO, False)

    def test_lot_and_exposure_caps(self) -> None:
        self.assertEqual(ORDER_SIZE_BTC, 0.001)
        self.assertLessEqual(MAX_GROSS_EXPOSURE_BTC, 0.002)
        self.assertAlmostEqual(bp_to_jpy(1.0), 1.5, places=6)  # 0.001*15e6/1e4

    def test_jpy_risk_and_daily_cap(self) -> None:
        risk = jpy_risk_block([10.0, -5.0, 8.0])
        self.assertAlmostEqual(risk["Total_Net_bp"], 13.0, places=5)
        self.assertAlmostEqual(risk["Total_Net_jpy"], 13.0 * 1.5, places=4)
        self.assertAlmostEqual(risk["Max_single_loss_bp"], -5.0, places=5)
        daily = recommend_daily_cap({"2026-12-01": -20.0, "2026-12-02": 5.0})
        # -20bp * 1.5 = -30 JPY → covered by -500
        self.assertEqual(daily["recommended_cap_jpy"], -500.0)
        self.assertTrue(daily["cap_covers_hist_max"])

    def test_dup_cap_and_netting(self) -> None:
        trades = [
            Trade("TF_BREAKOUT_FLOW_EV_900", "BUY", 0.0, 100.0, 5.0, 1.0, 1.0),
            Trade("TF_TAKER_TREND_VR20_IMB85_120", "BUY", 10.0, 50.0, 3.0, 1.0, 1.0),  # dup skip
            Trade("TF_OVERHEAT_STALL_900", "SELL", 20.0, 80.0, -2.0, 1.0, 1.0),  # net vs BO
        ]
        accepted, pnls, skipped, netted = sim_model2_accepted(trades)
        self.assertEqual(skipped, 1)
        self.assertEqual(len(accepted), 2)
        self.assertGreaterEqual(netted, 1)
        self.assertAlmostEqual(sum(pnls), 5.0 - 2.0 + 1.0, places=5)

    def test_promotion_gates(self) -> None:
        strat = {
            "TF_OVERHEAT_STALL_900": {"N": 33, "Net_bp": 10.0, "PF": 1.2, "Calmar": 2.0},
            "TF_BREAKOUT_FLOW_EV_900": {"N": 32, "Net_bp": 10.0, "PF": 1.2, "Calmar": 2.0},
            "TF_TAKER_TREND_VR20_IMB85_120": {"N": 42, "Net_bp": 10.0, "PF": 1.2, "Calmar": 2.0},
        }
        for r in strat.values():
            self.assertEqual(gate_strat(r, n_min=30), "PASS")
        m2_pass = {"N": 100, "Net_bp": 488.0, "PF": 1.80, "Calmar": 6.3}
        self.assertEqual(gate_m2(m2_pass, strat), "PASS")
        m2_fail = {"N": 100, "Net_bp": 488.0, "PF": 1.40, "Calmar": 6.3}
        self.assertEqual(gate_m2(m2_fail, strat), "FAIL")
        short_leg = dict(strat)
        short_leg["TF_OVERHEAT_STALL_900"] = {"N": 10}
        self.assertEqual(gate_m2(m2_pass, short_leg), "FAIL")

    def test_safety_checklist(self) -> None:
        s = safety_checklist()
        self.assertTrue(s["order_size_btc"]["ok"])
        self.assertTrue(s["governance_lock"]["ok"])
        self.assertTrue(s["dup_cap"]["ok"])
        self.assertTrue(s["internal_netting"]["ok"])
        self.assertTrue(s["api_429"]["ok"])
        self.assertTrue(s["all_ok"])


if __name__ == "__main__":
    unittest.main()
