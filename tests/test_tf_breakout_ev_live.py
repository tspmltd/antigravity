# -*- coding: utf-8 -*-
"""Unit tests for TF_BREAKOUT_FLOW_EV_900 LIVE — never MARKET."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

ROOT = Path("/home/azureuser/antigravity")
import sys

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.live.tf_breakout_ev_live.engine import (  # noqa: E402
    EvPos,
    TfBreakoutEvEngine,
    deep_cross_px,
    passive_exit_px,
)
from scripts.live.tf_breakout_ev_live.kill_switch import KillSwitch  # noqa: E402
from scripts.live.tf_breakout_ev_live.oid_ledger import ClaimedOidLedger  # noqa: E402
from scripts.live.tf_pfill_live.oms import TfLiveOms  # noqa: E402


class MockClient:
    def __init__(self) -> None:
        self.orders: List[Dict[str, Any]] = []
        self.positions: List[Dict[str, Any]] = []
        self.sent: List[Dict[str, Any]] = []
        self._oid_n = 0
        self.enable_real_trading = True

    def send_order(
        self,
        product_code: str = "FX_BTC_JPY",
        side: str = "BUY",
        size: float = 0.001,
        order_type: str = "LIMIT",
        price: Optional[float] = None,
    ) -> Dict[str, Any]:
        assert order_type.upper() != "MARKET", "MARKET_FORBIDDEN"
        self._oid_n += 1
        oid = f"OID-{self._oid_n}"
        body = {
            "product_code": product_code,
            "side": side.upper(),
            "size": size,
            "child_order_type": order_type.upper(),
            "price": price,
            "child_order_acceptance_id": oid,
            "child_order_state": "ACTIVE",
        }
        self.sent.append(dict(body))
        self.orders.append(dict(body))
        return {"status": "SUBMITTED", "child_order_acceptance_id": oid, "order_details": body}

    def cancel_child_order(
        self, product_code: str = "FX_BTC_JPY", child_order_acceptance_id: Optional[str] = None
    ) -> Dict[str, Any]:
        self.orders = [
            o
            for o in self.orders
            if str(o.get("child_order_acceptance_id")) != str(child_order_acceptance_id)
        ]
        return {"status": "OK"}

    def cancel_all_child_orders(self, product_code: str = "FX_BTC_JPY") -> Dict[str, Any]:
        self.orders = []
        return {"status": "OK"}

    def get_positions(self, product_code: str = "FX_BTC_JPY") -> List[Dict[str, Any]]:
        return list(self.positions)

    def get_child_orders(
        self,
        product_code: str = "FX_BTC_JPY",
        child_order_state: str = "ACTIVE",
        child_order_acceptance_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        rows = list(self.orders)
        if child_order_acceptance_id:
            rows = [
                o
                for o in rows
                if str(o.get("child_order_acceptance_id")) == str(child_order_acceptance_id)
            ]
        return rows

    def get_execution_price_by_acceptance_id(
        self,
        product_code: str = "FX_BTC_JPY",
        acceptance_id: Optional[str] = None,
        max_retries: int = 1,
        retry_interval_sec: float = 0.0,
    ) -> Optional[float]:
        return 10_000_000.0


class TestTfBreakoutEvLive(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.client = MockClient()
        self.oms = TfLiveOms(
            self.client,
            wire_armed=True,
            sleep_fn=lambda _s: None,
            time_fn=time.time,
        )
        self.oids = ClaimedOidLedger(self.td / "claimed_oids.json")
        self.engine = TfBreakoutEvEngine(oms=self.oms, oid_ledger=self.oids)
        self.kill = KillSwitch(self.td / "kill.json")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_never_market_on_deep_cross(self) -> None:
        self.client.positions = [{"side": "BUY", "size": 0.001, "price": 10_000_000}]
        self.engine.pos = EvPos(side="BUY", entry_px=10_000_000, entry_t=time.time() - 10)
        bb, ba = 9_999_000.0, 10_001_000.0
        dec = self.engine.decide(
            now=time.time(),
            bb=bb,
            ba=ba,
            mid=9_900_000.0,  # ~-100bp unreal → SL (-90bp)
            feat=0.0,
            buy_print=0.0,
            sell_print=0.0,
            mom_1s=0.0,
            p_hardstop=0.0,
        )
        self.assertEqual(dec.action, "DEEP_CROSS")
        wo = self.engine.apply_decision_with_book(dec, bb=bb, ba=ba)
        self.assertIsNotNone(wo)
        self.assertTrue(all(s["child_order_type"] == "LIMIT" for s in self.client.sent))
        self.assertEqual(self.engine.market_orders, 0)
        # 3-tick cross under bid
        self.assertEqual(wo.price, deep_cross_px("SELL", bb, ba, 3))

    def test_stagnation_passive_limit(self) -> None:
        now = time.time()
        self.engine.pos = EvPos(
            side="BUY",
            entry_px=10_000_000,
            entry_t=now - 200.0,
            mfe_bp=2.0,
        )
        self.client.positions = [{"side": "BUY", "size": 0.001, "price": 10_000_000}]
        bb, ba = 9_999_500.0, 10_000_500.0
        mid = 9_999_800.0  # slight unreal loss
        dec = self.engine.decide(
            now=now,
            bb=bb,
            ba=ba,
            mid=mid,
            feat=0.0,
            buy_print=0.0,
            sell_print=0.0,
            mom_1s=0.0,
        )
        self.assertEqual(dec.action, "PASSIVE_EXIT")
        side, px = passive_exit_px("BUY", bb, ba)
        self.assertEqual(dec.side, side)
        self.assertEqual(dec.price, px)
        self.assertEqual(side, "SELL")
        self.assertEqual(px, ba)

    def test_quote_hold_60s_no_mid_pull(self) -> None:
        now = time.time()
        self.engine.last_sig_side = "BUY"
        self.engine.last_sig_t = now
        # first entry
        dec1 = self.engine.decide(
            now=now,
            bb=10_000_000,
            ba=10_000_100,
            mid=10_000_050,
            feat=1.0,
            buy_print=0,
            sell_print=0,
            mom_1s=0,
        )
        self.assertEqual(dec1.action, "ENTRY")
        wo = self.engine.apply_decision(dec1)
        self.assertIsNotNone(wo)
        oid1 = wo.acceptance_id
        # mid-hold: feature flips to sell — must NOT cancel (still within 60s)
        # last_sig updates on feat, but hold from new sig resets — simulate feat=0 keep buy hold
        self.engine.last_sig_side = "BUY"
        self.engine.last_sig_t = now
        dec2 = self.engine.decide(
            now=now + 30.0,
            bb=10_000_000,
            ba=10_000_100,
            mid=10_000_050,
            feat=0.0,  # no new signal
            buy_print=0,
            sell_print=0,
            mom_1s=0,
        )
        # still hold_alive → ENTRY keep resting
        self.assertIn(dec2.action, ("ENTRY", "HOLD", "NONE"))
        if dec2.action == "ENTRY":
            wo2 = self.engine.apply_decision(dec2)
            self.assertEqual(wo2.acceptance_id, oid1)  # no cancel/repost
        # after 60s expiry → CANCEL_ENTRY
        dec3 = self.engine.decide(
            now=now + 61.0,
            bb=10_000_000,
            ba=10_000_100,
            mid=10_000_050,
            feat=0.0,
            buy_print=0,
            sell_print=0,
            mom_1s=0,
        )
        self.assertEqual(dec3.action, "CANCEL_ENTRY")
        self.engine.apply_decision(dec3)
        self.assertEqual(len(self.client.orders), 0)

    def test_p_hardstop_deep_cross(self) -> None:
        now = time.time()
        self.engine.pos = EvPos(side="BUY", entry_px=10_000_000, entry_t=now - 5)
        self.client.positions = [{"side": "BUY", "size": 0.001, "price": 10_000_000}]
        bb, ba = 10_000_000.0, 10_000_100.0
        dec = self.engine.decide(
            now=now,
            bb=bb,
            ba=ba,
            mid=10_000_050.0,
            feat=0,
            buy_print=0,
            sell_print=0,
            mom_1s=0,
            p_hardstop=0.70,
        )
        self.assertEqual(dec.action, "DEEP_CROSS")
        self.assertEqual(dec.reason, "P_HARDSTOP_CROSS")

    def test_oid_duplicate_blocked(self) -> None:
        self.assertTrue(self.oids.claim("OID-1"))
        self.assertFalse(self.oids.claim("OID-1"))
        self.assertFalse(self.engine.claim_fill_oid("OID-1"))
        kinds = [e["kind"] for e in self.engine.events]
        self.assertIn("OID_DUP_BLOCKED", kinds)

    def test_kill_switch_daily_loss(self) -> None:
        for _ in range(3):
            r = self.kill.record_trade(pnl_jpy=-100.0, pnl_bp=-30.0)
        self.assertIsNotNone(r)
        self.assertTrue(self.kill.state.stopped)
        self.assertIn("daily_loss_jpy", self.kill.state.stop_reason)

    def test_kill_switch_eight_losses(self) -> None:
        # small losses that don't trip daily jpy/bp first
        for i in range(8):
            r = self.kill.record_trade(pnl_jpy=-1.0, pnl_bp=-0.5)
        self.assertIsNotNone(r)
        self.assertTrue(self.kill.state.stopped)
        self.assertIn("consec_losses", self.kill.state.stop_reason)

    def test_sigterm_flatten_path(self) -> None:
        """Simulate SIGTERM flatten: cancel_all + deep cross, no MARKET."""
        self.client.positions = [{"side": "BUY", "size": 0.001, "price": 10_000_000}]
        from scripts.live.run_tf_breakout_ev_live import flatten_venue

        # after deep cross post, mock fills by clearing position on next reconcile
        calls = {"n": 0}
        orig_reconcile = self.oms.reconcile

        def reconcile_then_flat():
            calls["n"] += 1
            snap = orig_reconcile()
            if calls["n"] >= 2:
                self.client.positions = []
                return orig_reconcile()
            return snap

        self.oms.reconcile = reconcile_then_flat  # type: ignore[method-assign]
        net = flatten_venue(self.oms, bb=9_999_000.0, ba=10_001_000.0, max_rounds=3)
        self.assertLess(abs(net), 0.0005)
        self.assertTrue(all(s["child_order_type"] == "LIMIT" for s in self.client.sent))
        self.assertFalse(any(s["child_order_type"] == "MARKET" for s in self.client.sent))

    def test_oms_deep_cross_never_market(self) -> None:
        self.client.positions = [{"side": "SELL", "size": 0.001, "price": 10_000_000}]
        wo = self.oms.deep_cross_close(side="BUY", bb=10_000_000, ba=10_000_100, ticks=3)
        self.assertIsNotNone(wo)
        self.assertEqual(wo.price, 10_000_103.0)
        self.assertEqual(self.client.sent[-1]["child_order_type"], "LIMIT")


if __name__ == "__main__":
    unittest.main()
