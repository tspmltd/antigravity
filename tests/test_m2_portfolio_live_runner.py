# -*- coding: utf-8 -*-
"""Tests for M2 LIVE runner safety — lot, daily cap, dup/netting, kill."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.live.m2_portfolio_live import (  # noqa: E402
    AUTO_APPLY_LIVE,
    DAILY_LOSS_CAP_JPY,
    MAX_API_ERRORS,
    MAX_GROSS_EXPOSURE_BTC,
    ORDER_SIZE_BTC,
)
from scripts.live.m2_portfolio_live.kill_switch import KillSwitch  # noqa: E402
from scripts.live.m2_portfolio_live.portfolio_gate import (  # noqa: E402
    OpenLeg,
    PortfolioState,
    decide_entry,
)


class TestM2PortfolioLiveRunner(unittest.TestCase):
    def test_lot_and_exposure(self) -> None:
        self.assertEqual(ORDER_SIZE_BTC, 0.001)
        self.assertEqual(MAX_GROSS_EXPOSURE_BTC, 0.002)
        self.assertIs(AUTO_APPLY_LIVE, False)

    def test_daily_cap_and_api_kill(self) -> None:
        self.assertEqual(DAILY_LOSS_CAP_JPY, -500.0)
        self.assertEqual(MAX_API_ERRORS, 3)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "kill.json"
            ks = KillSwitch(p, daily_loss_jpy=-500.0, max_api_errors=3)
            self.assertIsNone(ks.record_trade(pnl_jpy=-100.0, pnl_bp=-10.0))
            self.assertFalse(ks.state.stopped)
            r = ks.record_trade(pnl_jpy=-450.0, pnl_bp=-50.0)
            self.assertIsNotNone(r)
            self.assertTrue(ks.state.stopped)
            self.assertIn("daily_loss_jpy", ks.state.stop_reason)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "kill2.json"
            ks = KillSwitch(p, max_api_errors=3)
            self.assertIsNone(ks.record_api_error())
            self.assertIsNone(ks.record_api_error())
            r = ks.record_api_error()
            self.assertIsNotNone(r)
            self.assertTrue(ks.state.stopped)

    def test_dup_cap_skip(self) -> None:
        st = PortfolioState()
        st.legs["TF_BREAKOUT_FLOW_EV_900"] = OpenLeg(
            "TF_BREAKOUT_FLOW_EV_900", "BUY", 0.001, 1.0, 100.0
        )
        d, reason = decide_entry(st, strategy_id="TF_TAKER_TREND_VR20_IMB85_120", side="BUY")
        self.assertEqual(d, "SKIP")
        self.assertIn("dup_cap", reason)

    def test_netting_opposing(self) -> None:
        st = PortfolioState()
        st.legs["TF_BREAKOUT_FLOW_EV_900"] = OpenLeg(
            "TF_BREAKOUT_FLOW_EV_900", "BUY", 0.001, 1.0, 100.0
        )
        d, reason = decide_entry(st, strategy_id="TF_OVERHEAT_STALL_900", side="SELL")
        self.assertEqual(d, "NET")
        self.assertIn("net_vs_", reason)

    def test_gross_cap(self) -> None:
        st = PortfolioState()
        st.legs["TF_OVERHEAT_STALL_900"] = OpenLeg(
            "TF_OVERHEAT_STALL_900", "BUY", 0.001, 1.0, 100.0
        )
        st.legs["TF_BREAKOUT_FLOW_EV_900"] = OpenLeg(
            "TF_BREAKOUT_FLOW_EV_900", "BUY", 0.001, 1.0, 100.0
        )
        # third would exceed 0.002
        d, reason = decide_entry(st, strategy_id="TF_TAKER_TREND_VR20_IMB85_120", side="SELL")
        # SELL taker vs BUY overheat → NET first (opp overheat)
        self.assertIn(d, ("NET", "SKIP"))


if __name__ == "__main__":
    unittest.main()
