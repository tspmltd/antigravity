"""MT5Adapter paper-mode unit tests (no MetaTrader5 terminal required)."""

from __future__ import annotations

import time
import unittest

from antigravity.multi_asset.adapters.mt5_adapter import MT5Adapter, MT5Risk
from antigravity.multi_asset.contracts.pod_io import OrderIntent
from antigravity.multi_asset.contracts.venue_adapter import VenueAdapter


class TestMT5AdapterPaper(unittest.TestCase):
    def setUp(self) -> None:
        self.ad = MT5Adapter(enable_real=False, paper_balance=1_000_000.0)

    def tearDown(self) -> None:
        self.ad.disconnect()

    def test_is_venue_adapter(self) -> None:
        self.assertIsInstance(self.ad, VenueAdapter)
        self.assertEqual(self.ad.venue, "mt5")
        self.assertTrue(self.ad.is_paper())

    def test_symbol_suffix(self) -> None:
        ad = MT5Adapter(enable_real=False, symbol_suffix=".a")
        self.assertEqual(ad.resolve_symbol("USD_JPY"), "USDJPY.a")

    def test_subscribe_and_order(self) -> None:
        ticks = []
        self.ad.subscribe_market(["USDJPY"], lambda t: ticks.append(t))
        time.sleep(0.7)
        self.ad.stop_market()
        self.assertGreaterEqual(len(ticks), 1)
        self.assertIn("bid", ticks[0])

        rep = self.ad.submit_order(
            OrderIntent(
                asset_class="FX",
                symbol="USDJPY",
                venue="mt5",
                side="BUY",
                qty=0.1,
                order_type="MARKET",
                strategy_id="test",
            )
        )
        self.assertEqual(rep.status, "FILLED")
        self.assertEqual(rep.venue, "mt5")
        pos = self.ad.get_positions(symbol="USDJPY")
        self.assertEqual(len(pos), 1)
        bal = self.ad.get_balance()
        self.assertTrue(bal["paper"])
        m = self.ad.get_margin()
        self.assertGreaterEqual(m.available_margin, 0.0)
        spec = self.ad.fetch_instrument_spec("USDJPY")
        self.assertEqual(spec.venue, "mt5")
        self.assertEqual(spec.asset_class, "FX")

    def test_risk_rejects_wide_spread(self) -> None:
        risk = MT5Risk(max_spread_pips=0.01)
        ok, _ = risk.pre_order_check("USDJPY", 0.1, spread_pips=5.0)
        self.assertFalse(ok)


if __name__ == "__main__":
    unittest.main()
