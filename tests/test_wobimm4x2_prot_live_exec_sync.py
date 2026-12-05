#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LIVE exec sync: getexecutions VWAP, Cycle-1 parity (no MIN_HOLD, deep-cross, no entry reprice)."""
from __future__ import annotations

import time
import unittest
from unittest import mock

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

from antigravity.quant_pipeline import run_wobimm4x2_prot_live as m  # noqa: E402
from antigravity.quant_pipeline.run_wobimm4x2_prot_live import PosState  # noqa: E402


def _bare(*, real: bool = True) -> m.Wobimm4x2ProtLive:
    r = object.__new__(m.Wobimm4x2ProtLive)
    r.LANE = m.STRATEGY
    r.real = real
    r.size = m.SIZE_BTC
    r.confirmed_net = 0.0
    r.local_net = 0.0
    r.venue_net = 0.0
    r.venue_avg = 0.0
    r.pos = None
    r.working_side = None
    r.working_px = 0.0
    r.working_id = ""
    r.working_why = ""
    r.working_emergency = False
    r.working_posted_ts = 0.0
    r.last_entry_oid = ""
    r.last_exit_oid = ""
    r.cancel_pending = False
    r.pending_exit_tag = ""
    r.pending_fill = False
    r.unconfirmed_order = False
    r.inventory_mismatch = False
    r.halt_new_entries = False
    r.posts = 0
    r.cancels = 0
    r.fills = 0
    r.rejects = 0
    r.api_errors = 0
    r.blocked_posts = 0
    r.consec_losses = 0
    r.pnl_bp = 0.0
    r.pnl_jpy = 0.0
    r.trades = 0
    r.wins = 0
    r.history = []
    r.last_order_ts = 0.0
    r.last_poll_ts = 0.0
    r.last_pos_poll = 0.0
    r.last_col_poll = 0.0
    r.collateral = 5000.0
    r.collateral_ok = True
    r.last_params_load = time.time()
    r.exec_cycle_id = "EXEC_CYCLE_002_RESTING_HOLD"
    r.min_hold_sec = 2.0
    r.use_fixed_tp_resting = False
    r.emergency_cross_ticks = 3
    r.entry_reprice_cooldown_sec = 6.0
    r.client = mock.MagicMock()
    r.client.send_order.return_value = {"child_order_acceptance_id": "JRF-TEST"}
    r.client.get_child_orders.return_value = []
    r.client.cancel_all_child_orders.return_value = None
    r.client.cancel_child_order.return_value = None
    return r


class TestGetExecutionsFillPx(unittest.TestCase):
    def test_exit_uses_getexecutions_vwap_not_entry_collapse(self):
        r = _bare(real=True)
        r.pos = PosState(side="BUY", entry_price=10_000_000.0, entry_time=time.time() - 30.0)
        r.confirmed_net = m.SIZE_BTC
        r.last_exit_oid = "JRF-EXIT-1"
        r.client._request.return_value = [
            {"price": 10_002_000.0, "size": 0.0006},
            {"price": 10_001_000.0, "size": 0.0004},
        ]
        with mock.patch.object(m, "_append"):
            r._on_exit_fill(
                "SELL",
                10_000_000.0,
                "VENUE_FLAT",
                time.time(),
                acceptance_id="JRF-EXIT-1",
            )
        self.assertEqual(r.trades, 1)
        row = r.history[-1]
        self.assertAlmostEqual(row["entry_px"], 10_000_000.0)
        self.assertAlmostEqual(row["fill_price"], 10_001_600.0, places=1)
        self.assertNotEqual(row["entry_px"], row["fill_price"])
        self.assertGreater(row["pnl_bp"], 0.0)
        self.assertEqual(row["px_src"], "GETEXECUTIONS")


class TestCycle1NoMinHoldTpBbBa(unittest.TestCase):
    def test_young_pos_uses_resting_exit_not_tp_resting(self):
        now = time.time()
        pos = PosState(side="BUY", entry_price=10_000_000.0, entry_time=now - 10.0)
        mid = 10_000_500.0  # +0.5bp
        bb, ba = 10_000_400.0, 10_000_600.0
        side, px, reason, emergency = m.decide_wobimm4x2_prot(
            pos=pos,
            now=now,
            mid=mid,
            bb=bb,
            ba=ba,
            wobi=0.0,
            ofi=0.0,
            micro_skew_bp=0.0,
            l1_ratio=0.5,
            tb_200ms=0.0,
            ta_200ms=0.0,
        )
        self.assertEqual(side, "SELL")
        self.assertFalse(emergency)
        self.assertEqual(reason, "RESTING_EXIT")
        self.assertFalse(reason.startswith("TP_RESTING"))
        self.assertEqual(px, ba)

    def test_tp_posts_current_ba_when_ret_ge_15bp(self):
        now = time.time()
        pos = PosState(side="BUY", entry_price=10_000_000.0, entry_time=now - 5.0)
        mid = 10_003_000.0  # +3bp
        bb, ba = 10_002_500.0, 10_003_500.0
        side, px, reason, emergency = m.decide_wobimm4x2_prot(
            pos=pos,
            now=now,
            mid=mid,
            bb=bb,
            ba=ba,
            wobi=0.0,
            ofi=0.0,
            micro_skew_bp=0.0,
            l1_ratio=0.5,
            tb_200ms=0.0,
            ta_200ms=0.0,
        )
        self.assertEqual(side, "SELL")
        self.assertEqual(px, ba)
        self.assertTrue(reason.startswith("TP "))
        self.assertFalse(emergency)


class TestCycle1EmergencyDeepCross(unittest.TestCase):
    def test_deep_cross_limit_never_market(self):
        px = m._deep_cross_limit_px("SELL", 10_000_000.0, 10_000_100.0, ticks=3)
        self.assertEqual(px, 10_000_000.0 - 3)
        px_b = m._deep_cross_limit_px("BUY", 10_000_000.0, 10_000_100.0, ticks=3)
        self.assertEqual(px_b, 10_000_100.0 + 3)
        # whitelist clamp: request 30 → max 5
        px_c = m._deep_cross_limit_px("SELL", 10_000_000.0, 10_000_100.0, ticks=30)
        self.assertEqual(px_c, 10_000_000.0 - 5)

    def test_sl_emergency_posts_deep_cross_limit(self):
        r = _bare(real=True)
        r.confirmed_net = m.SIZE_BTC
        r.pos = PosState(side="BUY", entry_price=10_000_000.0, entry_time=time.time() - 40.0)
        r.working_id = "JRF-OLD-TP"
        r.working_side = "SELL"
        r.working_px = 10_001_500.0
        r.working_why = "TP (ret=+1.50bp age=10.0s)"
        bb, ba = 9_995_000.0, 9_995_100.0
        with mock.patch.object(m, "_append"):
            r._post_emergency_deep_cross(
                "SELL",
                bb,
                ba,
                "SL (ret=-5.00bp age=40.0s)",
                time.time(),
            )
        self.assertEqual(r.posts, 1)
        self.assertTrue(r.working_emergency)
        ticks = int(getattr(r, "emergency_cross_ticks", m.EMERGENCY_CROSS_TICKS))
        self.assertEqual(r.working_px, bb - ticks)
        args, kwargs = r.client.send_order.call_args
        self.assertEqual(args[3], "LIMIT")
        self.assertNotIn("MARKET", args)
        self.assertEqual(args[1], "SELL")
        self.assertEqual(kwargs.get("price"), int(bb - ticks))


class TestCycle1EntryRepriceCooldown(unittest.TestCase):
    def test_entry_same_side_blocked_within_cooldown(self):
        r = _bare(real=True)
        r.confirmed_net = 0.0
        r.working_id = "JRF-ENTRY"
        r.working_side = "BUY"
        r.working_px = 10_000_000.0
        r.working_why = "WOBIMM4x2_BUY"
        r.working_posted_ts = time.time() - 1.0
        r.entry_reprice_cooldown_sec = 6.0
        posts_before = r.posts
        with mock.patch.object(m, "_append"):
            r._post("BUY", 10_000_050.0, "WOBIMM4x2_BUY", time.time(), emergency=False)
        self.assertEqual(r.posts, posts_before)
        self.assertEqual(r.working_id, "JRF-ENTRY")
        self.assertGreaterEqual(r.blocked_posts, 1)
        r.client.send_order.assert_not_called()


class TestKillConsecLossEight(unittest.TestCase):
    def test_four_losses_do_not_kill_eight_do(self):
        r = _bare(real=False)
        r.pnl_jpy = 0.0
        r.pnl_bp = 0.0
        r.consec_losses = 4
        self.assertIsNone(r._kill_check())
        r.consec_losses = 7
        self.assertIsNone(r._kill_check())
        r.consec_losses = 8
        reason = r._kill_check()
        self.assertIsNotNone(reason)
        self.assertIn("STOP_CONSEC_LOSS", reason or "")

    def test_stop_pnl_jpy_still_kills(self):
        r = _bare(real=False)
        r.consec_losses = 0
        r.pnl_bp = 0.0
        r.pnl_jpy = -300.0
        reason = r._kill_check()
        self.assertIsNotNone(reason)
        self.assertIn("STOP_PNL_JPY", reason or "")

    def test_constants(self):
        self.assertEqual(m.STOP_CONSEC_LOSS, 8)
        self.assertEqual(m.STOP_PNL_JPY, -300.0)
        self.assertEqual(m.STOP_PNL_BP, -80.0)
        self.assertEqual(m.MIN_HOLD_SEC, 0.0)  # module default; Cycle2 via params file
        self.assertFalse(m.USE_FIXED_TP_RESTING)
        self.assertGreaterEqual(m.EMERGENCY_CROSS_TICKS, 1)
        self.assertLessEqual(m.EMERGENCY_CROSS_TICKS, 5)
        self.assertGreaterEqual(m.ENTRY_REPRICE_COOLDOWN_SEC, 2.0)
        self.assertLessEqual(m.ENTRY_REPRICE_COOLDOWN_SEC, 10.0)
        self.assertIs(m.AUTO_APPLY_LIVE, False)
        p = m.load_live_exec_params()
        self.assertEqual(p["emergency_cross_ticks"], 3)
        self.assertEqual(p["min_hold_sec"], 2.0)
        self.assertFalse(p["use_fixed_tp_resting"])
        self.assertEqual(p["entry_reprice_cooldown_sec"], 6.0)


class TestInventoryLockStrict(unittest.TestCase):
    def test_entry_blocked_while_pending_fill(self):
        r = _bare(real=True)
        r.confirmed_net = 0.0
        now = time.time()
        with mock.patch.object(m, "_append"), mock.patch.object(m, "_log"):
            r._post("BUY", 10_000_000.0, "WOBIMM4x2_BUY", now, emergency=False)
        self.assertEqual(r.posts, 1)
        self.assertTrue(r.pending_fill)
        self.assertTrue(r.unconfirmed_order)
        posts_before = r.posts
        # Simulate in-flight: working cleared but pending_fill still True (optimistic gap)
        r.working_id = ""
        r.working_side = None
        r.working_why = ""
        r.client.get_child_orders.return_value = []
        r.last_order_ts = 0.0
        with mock.patch.object(m, "_append"), mock.patch.object(m, "_log"):
            r._post("BUY", 10_000_000.0, "WOBIMM4x2_BUY", time.time(), emergency=False)
        self.assertEqual(r.posts, posts_before)
        self.assertGreaterEqual(r.blocked_posts, 1)

    def test_oversize_halts_and_reduce_only_flatten(self):
        r = _bare(real=True)
        r.confirmed_net = 0.0014
        r.local_net = 0.0014
        r.venue_net = 0.0014
        r.venue_avg = 10_000_000.0
        r.pos = PosState(side="BUY", entry_price=10_000_000.0, entry_time=time.time())
        r.last_order_ts = 0.0
        with mock.patch.object(m, "_append"), mock.patch.object(m, "_log"):
            with mock.patch.object(
                r,
                "_depth",
                return_value=(
                    [{"price": 9_999_000.0, "size": 1.0}],
                    [{"price": 9_999_100.0, "size": 1.0}],
                ),
            ):
                fired = r._protect_inventory(time.time(), why="test_oversize")
        self.assertTrue(fired)
        self.assertTrue(r.halt_new_entries)
        self.assertGreaterEqual(r.posts, 1)
        self.assertTrue(r.working_emergency)
        args, kwargs = r.client.send_order.call_args
        self.assertEqual(args[3], "LIMIT")
        self.assertEqual(args[1], "SELL")
        self.assertLessEqual(float(args[2]), m.SIZE_BTC + 1e-12)
        # New entry must be refused while oversize / halt
        r.last_order_ts = 0.0
        r.pending_fill = False
        r.unconfirmed_order = False
        r.working_id = ""
        posts_before = r.posts
        with mock.patch.object(m, "_append"), mock.patch.object(m, "_log"):
            r._post("BUY", 10_000_000.0, "WOBIMM4x2_BUY", time.time(), emergency=False)
        self.assertEqual(r.posts, posts_before)


class TestCycle2MinHoldResting(unittest.TestCase):
    def test_resting_suppressed_before_min_hold_tp_sl_pass(self):
        now = time.time()
        # age 1.0s < min_hold 2.0 → HOLD (no RESTING)
        pos = PosState(side="BUY", entry_price=10_000_000.0, entry_time=now - 1.0)
        mid = 10_000_500.0  # +0.5bp
        bb, ba = 10_000_400.0, 10_000_600.0
        side, px, reason, emergency = m.decide_wobimm4x2_prot(
            pos=pos,
            now=now,
            mid=mid,
            bb=bb,
            ba=ba,
            wobi=0.0,
            ofi=0.0,
            micro_skew_bp=0.0,
            l1_ratio=0.5,
            tb_200ms=0.0,
            ta_200ms=0.0,
            min_hold_sec=2.0,
            use_fixed_tp_resting=False,
        )
        self.assertIsNone(side)
        self.assertTrue(reason.startswith("HOLD"))
        self.assertFalse(emergency)

        # TP still immediate under min_hold
        pos_tp = PosState(side="BUY", entry_price=10_000_000.0, entry_time=now - 0.5)
        mid_tp = 10_003_000.0
        side2, px2, reason2, em2 = m.decide_wobimm4x2_prot(
            pos=pos_tp,
            now=now,
            mid=mid_tp,
            bb=10_002_500.0,
            ba=10_003_500.0,
            wobi=0.0,
            ofi=0.0,
            micro_skew_bp=0.0,
            l1_ratio=0.5,
            tb_200ms=0.0,
            ta_200ms=0.0,
            min_hold_sec=2.0,
            use_fixed_tp_resting=False,
        )
        self.assertEqual(side2, "SELL")
        self.assertTrue(reason2.startswith("TP "))
        self.assertFalse(em2)

        # SL still immediate under min_hold
        pos_sl = PosState(side="BUY", entry_price=10_000_000.0, entry_time=now - 0.5)
        mid_sl = 9_995_000.0  # -5bp
        side3, px3, reason3, em3 = m.decide_wobimm4x2_prot(
            pos=pos_sl,
            now=now,
            mid=mid_sl,
            bb=9_994_900.0,
            ba=9_995_100.0,
            wobi=0.0,
            ofi=0.0,
            micro_skew_bp=0.0,
            l1_ratio=0.5,
            tb_200ms=0.0,
            ta_200ms=0.0,
            min_hold_sec=2.0,
            use_fixed_tp_resting=False,
        )
        self.assertEqual(side3, "SELL")
        self.assertTrue(reason3.startswith("SL "))
        self.assertTrue(em3)

        # After min_hold → RESTING_EXIT allowed
        pos_old = PosState(side="BUY", entry_price=10_000_000.0, entry_time=now - 3.0)
        side4, px4, reason4, em4 = m.decide_wobimm4x2_prot(
            pos=pos_old,
            now=now,
            mid=mid,
            bb=bb,
            ba=ba,
            wobi=0.0,
            ofi=0.0,
            micro_skew_bp=0.0,
            l1_ratio=0.5,
            tb_200ms=0.0,
            ta_200ms=0.0,
            min_hold_sec=2.0,
            use_fixed_tp_resting=False,
        )
        self.assertEqual(side4, "SELL")
        self.assertEqual(reason4, "RESTING_EXIT")
        self.assertFalse(em4)


if __name__ == "__main__":
    unittest.main()
