#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""EXIT must not be starved by in-position venue poll rate-limit coupling."""
from __future__ import annotations

import os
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


def _bare(*, real: bool = False) -> m.Wobimm4x2ProtLive:
    r = object.__new__(m.Wobimm4x2ProtLive)
    r.LANE = m.STRATEGY
    r.real = real
    r.size = m.SIZE_BTC
    r.confirmed_net = m.SIZE_BTC
    r.local_net = m.SIZE_BTC
    r.venue_net = m.SIZE_BTC
    r.venue_avg = 10_000_000.0
    r.pos = PosState(side="BUY", entry_price=10_000_000.0, entry_time=time.time() - 60.0)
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
    r.min_hold_sec = 2.0
    r.use_fixed_tp_resting = False
    r.emergency_cross_ticks = 3
    r.entry_reprice_cooldown_sec = 6.0
    r.last_order_ts = 0.0
    r.last_poll_ts = 0.0
    r.last_pos_poll = 0.0
    r.last_col_poll = 0.0
    r.client = mock.MagicMock()
    r.client.send_order.return_value = {"child_order_acceptance_id": "JRF-TEST-EXIT"}
    r.client.get_child_orders.return_value = []
    r.client.cancel_all_child_orders.return_value = None
    r.client._request.return_value = []
    return r


class TestExitNotStarvedByReconcilePoll(unittest.TestCase):
    def test_poll_does_not_consume_order_slot(self):
        r = _bare(real=True)
        now = time.time()
        # Simulate reconcile poll immediately before EXIT post.
        r._mark_poll(now)
        r.last_pos_poll = now
        self.assertTrue(r._can_order(now), "poll must not block order slot")

        with mock.patch.object(m, "_append"):
            r._post("SELL", 10_001_500.0, "TP (ret=+1.50bp age=60.0s)", now, emergency=False)

        self.assertEqual(r.posts, 1)
        self.assertEqual(r.working_side, "SELL")
        self.assertEqual(r.working_id, "JRF-TEST-EXIT")
        self.assertGreater(r.last_order_ts, 0.0)
        r.client.send_order.assert_called_once()

    def test_exit_waits_instead_of_silent_skip_when_order_slot_busy(self):
        r = _bare(real=True)
        now = time.time()
        r.last_order_ts = now  # order slot just used
        sleeps: list[float] = []

        def _sleep(sec: float) -> None:
            sleeps.append(sec)
            # Advance "time" by relaxing last_order_ts so wait succeeds quickly.
            r.last_order_ts = now - m.MIN_ORDER_INTERVAL_SEC

        with mock.patch.object(m, "_append"), mock.patch.object(m.time, "sleep", side_effect=_sleep):
            r._post("SELL", 10_001_500.0, "TP (ret=+2.00bp age=10.0s)", now, emergency=False)

        self.assertEqual(r.posts, 1)
        self.assertTrue(sleeps, "EXIT must wait/retry, not silent-return")
        r.client.send_order.assert_called_once()

    def test_reconcile_marks_poll_not_order(self):
        r = _bare(real=True)
        r.confirmed_net = 0.0
        r.venue_net = 0.0
        r.pos = None
        r.last_pos_poll = 0.0
        r.client.get_positions.return_value = [
            {"side": "BUY", "size": 0.001, "price": 10_305_850.0}
        ]
        now = time.time()
        with mock.patch.object(m, "_append"):
            r._reconcile_venue(now)
        self.assertGreater(r.last_poll_ts, 0.0)
        self.assertEqual(r.last_order_ts, 0.0)
        self.assertAlmostEqual(r.confirmed_net, 0.001)
        self.assertIsNotNone(r.pos)
        self.assertEqual(r.pos.side, "BUY")
        self.assertAlmostEqual(r.pos.entry_price, 10_305_850.0)

    def test_pos_poll_active_interval_ge_3(self):
        self.assertGreaterEqual(m.POS_POLL_ACTIVE_SEC, 3.0)
        self.assertLessEqual(m.POS_POLL_ACTIVE_SEC, 5.0)

    def test_governance_lock_constants(self):
        self.assertEqual(m.SIZE_BTC, 0.001)
        self.assertEqual(m.STOP_PNL_JPY, -300.0)
        self.assertEqual(m.STOP_PNL_BP, -80.0)
        self.assertEqual(m.STOP_CONSEC_LOSS, 8)
        self.assertIs(m.AUTO_APPLY_LIVE, False)


if __name__ == "__main__":
    unittest.main()
