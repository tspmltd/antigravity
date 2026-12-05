"""CSR-610 Phase 3 chaos — Paper/Sandbox only. No REAL LIVE. No Watchdog kill."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import List
from unittest.mock import patch

from antigravity.quant_pipeline.tf2bp_live_state_machine import (
    LiveState,
    OrderLookupResult,
    TF2BPLiveStateMachine,
    VenueSnapshot,
)
from antigravity.quant_pipeline import run_micro_live_soak_csr574 as runner_mod


class TestPhase3Chaos(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hb = self.root / "hb.json"
        self.audit = self.root / "audit.jsonl"
        self.halt = self.root / "ENTRY_HALT.flag"
        self.lock_path = self.root / "runner.lock"

    def tearDown(self):
        self.tmp.cleanup()

    def _sm(self, **kw) -> TF2BPLiveStateMachine:
        return TF2BPLiveStateMachine(
            max_size=0.001,
            heartbeat_path=self.hb,
            audit_path=self.audit,
            entry_halt_flag_path=self.halt,
            **kw,
        )

    def test_1_kill9_then_new_process_adopts_no_extra_buy(self):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.assertIsNone(child.poll())
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=5)
        self.assertIsNotNone(child.returncode)

        dead = self._sm(run_id="dead")
        dead.begin_reconcile()
        dead.apply_reconcile(
            VenueSnapshot(net=0.001, avg_entry=1e7, open_orders_known=True, open_order_count=0, ok=True)
        )
        self.assertEqual(dead.state, LiveState.LONG)

        born = self._sm(run_id="born")
        born.begin_reconcile()
        born.apply_reconcile(
            VenueSnapshot(net=0.001, avg_entry=1e7, open_orders_known=True, open_order_count=0, ok=True)
        )
        self.assertEqual(born.state, LiveState.LONG)
        ok, _ = born.can_submit_buy(
            strategy_action="buy",
            venue_recheck=VenueSnapshot(net=0.001, open_orders_known=True, open_order_count=0, ok=True),
        )
        self.assertFalse(ok)

        posts: List[str] = []

        class FakeClient:
            enable_real_trading = True
            max_order_size = 0.05

            def get_positions(self, *a, **k):
                return [{"side": "BUY", "size": 0.001, "price": 10000000.0}]

            def get_child_orders(self, *a, **k):
                return []

            def send_order(self, product, side, size, order_type="MARKET"):
                posts.append(side)
                return {"child_order_acceptance_id": "no"}

        board = {
            "mid_price": 10000000.0,
            "bids": [{"price": 9999990.0, "size": 1.0}],
            "asks": [{"price": 10000010.0, "size": 1.0}],
        }
        stop = self.root / "STOP.flag"
        with patch.object(runner_mod, "RUNNER_LOCK", self.lock_path), patch.object(
            runner_mod, "HB_PATH", self.hb
        ), patch.object(runner_mod, "SM_AUDIT", self.audit), patch.object(
            runner_mod, "STOP_FLAG", stop
        ), patch.object(
            runner_mod, "ENTRY_HALT_FLAG", self.halt
        ), patch.object(
            runner_mod, "BitFlyerClient", return_value=FakeClient()
        ), patch.object(
            runner_mod, "_read_feeder_board", return_value=None
        ), patch.object(
            runner_mod, "_fetch_board", return_value=board
        ), patch.object(
            runner_mod, "_fetch_exec_vols", return_value={"buy": 0.0, "sell": 0.0}
        ), patch.object(
            runner_mod, "_foreign_runner_pids", return_value=[]
        ), patch(
            "antigravity.strategies.tf2bp_strategy.TF2BPStrategy.on_tick",
            return_value={"action": "buy", "reason": "force"},
        ):
            row = runner_mod.run_tf2bp(
                size=0.001,
                max_trades=0,
                real=True,
                interval=0.02,
                max_runtime_sec=0.15,
                daily_loss_jpy=800,
            )
        self.assertEqual(posts, [])
        self.assertAlmostEqual(float(row.get("venue_position") or 0.0), 0.001, places=6)

    def test_2_timeout_no_repost_until_lookup(self):
        sm = self._sm()
        sm.begin_reconcile()
        sm.apply_reconcile(VenueSnapshot(net=0.0, open_orders_known=True, open_order_count=0, ok=True))
        sm.mark_entry_pending(order_qty=0.001, order_id="ack-1")
        sm.enter_order_unknown(detail={"reason": "timeout"})
        self.assertEqual(sm.state, LiveState.ENTRY_PENDING)
        self.assertFalse(
            sm.can_submit_buy(
                strategy_action="buy",
                venue_recheck=VenueSnapshot(net=0.0, open_orders_known=True, open_order_count=0, ok=True),
            )[0]
        )
        sm.recover_order_unknown(
            venue=VenueSnapshot(
                net=0.001, avg_entry=1e7, open_orders_known=True, open_order_count=0, ok=True
            ),
            order_lookup=OrderLookupResult(known=True, filled=True, acceptance_id="ack-1"),
            expected_side="BUY",
        )
        self.assertEqual(sm.state, LiveState.LONG)
        self.assertFalse(
            sm.can_submit_buy(
                strategy_action="buy",
                venue_recheck=VenueSnapshot(net=0.001, open_orders_known=True, open_order_count=0, ok=True),
            )[0]
        )

    def test_2b_cancel_vs_completed_adopts_not_orphan_flat(self):
        sm = self._sm()
        sm.begin_reconcile()
        sm.apply_reconcile(VenueSnapshot(net=0.0, open_orders_known=True, open_order_count=0, ok=True))
        sm.mark_entry_pending(order_qty=0.001, order_id="race-1")
        sm.enter_order_unknown(detail={"reason": "timeout_cancel"})
        sm.recover_order_unknown(
            venue=VenueSnapshot(
                net=0.001, avg_entry=1e7, open_orders_known=True, open_order_count=0, ok=True
            ),
            order_lookup=OrderLookupResult(
                known=True, filled=True, rejected_or_absent=True, acceptance_id="race-1"
            ),
            expected_side="BUY",
        )
        self.assertEqual(sm.state, LiveState.LONG)
        self.assertNotEqual(sm.state, LiveState.READY_FLAT)
        self.assertAlmostEqual(float(sm.venue_position or 0.0), 0.001)

    def test_3_repeat_block_no_buy_storm(self):
        sm = self._sm()
        sm.begin_reconcile()
        sm.apply_reconcile(
            VenueSnapshot(net=0.001, avg_entry=1e7, open_orders_known=True, open_order_count=0, ok=True)
        )
        buys = 0
        for _ in range(80):
            ok, _ = sm.can_submit_buy(
                strategy_action="buy",
                venue_recheck=VenueSnapshot(
                    net=0.001, open_orders_known=True, open_order_count=0, ok=True
                ),
            )
            if ok:
                buys += 1
        self.assertEqual(buys, 0)
        self.assertEqual(sm.state, LiveState.LONG)


if __name__ == "__main__":
    unittest.main()
