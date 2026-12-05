"""MS2 EV_GONE → MS1 maker wait (CSR-691)."""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock

from antigravity.quant_pipeline import run_dryrun_ms2_wobi_honest as ms2_mod
from antigravity.quant_pipeline.run_dryrun_ms2_wobi_honest import MS2WobiHonestDryRun


class TestMS2EvGoneMs1Exit(unittest.TestCase):
    def _runner(self) -> MS2WobiHonestDryRun:
        r = object.__new__(MS2WobiHonestDryRun)
        r.DYN_STOP_ENABLED = True
        r.ENTRY_VETO_ENABLED = False
        r.HARD_STOP_ENABLED = False
        r.adverse_fast_cuts = 0
        r.adverse_hard_stops = 0
        r.adverse_entry_vetoes = 0
        r.dyn_stop_cuts = 0
        r.resting_ofi_invert_pulls = 0
        r.honest_posts = 0
        r.honest_fills = 0
        r.gate_pulls = 0
        r.quote_side = None
        r.quote_px = 0.0
        r.working_id = ""
        r.pending_exit_tag = ""
        r.pending_exit_reason = ""
        r.exit_posted_ts = 0.0
        r._last_wobi3_verdict = {}
        r._last_m = {}
        r._last_hb = time.time()
        r._entry_feat = {}
        r.ae = MagicMock()
        r.queue_obs = MagicMock()
        r.wobi3 = MagicMock()
        r.wobi3.position_side = "buy"
        return r

    def test_ev_gone_not_in_force_tags(self):
        self.assertNotIn("EV_GONE", ms2_mod._FORCE_EXIT_TAGS)
        self.assertIn("DYN_STOP", ms2_mod._FORCE_EXIT_TAGS)

    def test_ev_gone_uses_calculate_optimal_not_soft_bid(self):
        r = self._runner()
        r._extract_metrics = MagicMock(  # type: ignore[method-assign]
            return_value={
                "spread_bp": 1.5,
                "wobi": -0.2,
                "recent_ofi": -0.1,
                "mid_price": 10_000_000.0,
            }
        )
        r._read_latest_depth = MagicMock(return_value=([], []))  # type: ignore[method-assign]
        r._tf2bp_common = MagicMock(return_value={})  # type: ignore[method-assign]
        r._poll_execs = MagicMock(return_value=[])  # type: ignore[method-assign]
        r._maybe_fill_board = MagicMock()  # type: ignore[method-assign]
        r._record_gate = MagicMock(return_value=(True, "ok"))  # type: ignore[method-assign]
        r.plan_wobi3_pre_tick = MagicMock(  # type: ignore[method-assign]
            return_value={"intent": "EXIT", "tag": "EV_GONE", "reason": "ev_gone"}
        )
        r._parity_maybe_hard_exit = MagicMock(return_value=False)  # type: ignore[method-assign]
        r._parity_mark_exit_posted = MagicMock()  # type: ignore[method-assign]
        posted: list = []

        def _post(side, px, why):
            posted.append((side, px, why))

        r._post_quote = _post  # type: ignore[method-assign]
        with mock.patch.object(
            ms2_mod,
            "calculate_optimal_order_price",
            return_value=(10_001_000.0, "WALL_ANCHOR_L1"),
        ) as opt:
            snap = SimpleNamespace(
                mid_price=10_000_000.0, best_bid=9_999_000.0, best_ask=10_001_000.0
            )
            MS2WobiHonestDryRun._tick_pair_inner(r, snap, time.time())
            opt.assert_called_once()
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0][0], "sell")
        self.assertEqual(posted[0][1], 10_001_000.0)
        self.assertNotIn("SOFT_BID", posted[0][2])
        self.assertEqual(r.pending_exit_reason, "ev_gone")
        r._parity_maybe_hard_exit.assert_not_called()
        r._parity_mark_exit_posted.assert_not_called()

    def test_dyn_stop_still_soft_bid(self):
        r = self._runner()
        r._extract_metrics = MagicMock(  # type: ignore[method-assign]
            return_value={"mid_price": 10_000_000.0, "best_bid": 9_999_000.0}
        )
        r._read_latest_depth = MagicMock(return_value=([], []))  # type: ignore[method-assign]
        r._tf2bp_common = MagicMock(return_value={})  # type: ignore[method-assign]
        r._poll_execs = MagicMock(return_value=[])  # type: ignore[method-assign]
        r._maybe_fill_board = MagicMock()  # type: ignore[method-assign]
        r._record_gate = MagicMock(return_value=(True, "ok"))  # type: ignore[method-assign]
        r.plan_wobi3_pre_tick = MagicMock(  # type: ignore[method-assign]
            return_value={"intent": "EXIT", "tag": "DYN_STOP", "reason": "dyn_stop"}
        )
        r._parity_maybe_hard_exit = MagicMock(return_value=False)  # type: ignore[method-assign]
        r._parity_mark_exit_posted = MagicMock()  # type: ignore[method-assign]
        posted: list = []
        r._post_quote = lambda side, px, why: posted.append((side, px, why))  # type: ignore[method-assign]
        with mock.patch.object(ms2_mod, "calculate_optimal_order_price") as opt:
            snap = SimpleNamespace(
                mid_price=10_000_000.0, best_bid=9_999_000.0, best_ask=10_001_000.0
            )
            MS2WobiHonestDryRun._tick_pair_inner(r, snap, time.time())
            opt.assert_not_called()
        self.assertEqual(posted[0][1], 9_999_000.0)
        self.assertIn("SOFT_BID", posted[0][2])
        r._parity_mark_exit_posted.assert_called()
        r._parity_maybe_hard_exit.assert_called()


if __name__ == "__main__":
    unittest.main()
