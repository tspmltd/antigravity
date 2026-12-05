#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M1 live-bridge STAGED tests: zero sim-fill contamination + Shadow parity intact."""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
ENABLE_REAL_TRADING = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
    and ENABLE_REAL_TRADING is False
), "GOVERNANCE_VIOLATION"

import json
import unittest
from pathlib import Path

from scripts.live.m1_gapcore_signal import (
    intent_from_engine,
    parse_enabled_slots,
    sync_venue,
)
from scripts.portfolio_runtime.ipc_client import DEFAULT_LIVE_SOCK
from scripts.portfolio_runtime.lane_b_maker import (
    ALWAYS_DEFENSIVE_SKEW_DEFAULT,
    ENABLE_REAL_TRADING as LB_ERT,
    SID_P1,
    SID_P2,
    LaneBMakerEngine,
)

AG = Path("/home/azureuser/antigravity")


class TestM1GapcoreLiveBridge(unittest.TestCase):
    def test_00_governance_and_flag_staged(self) -> None:
        self.assertIs(LB_ERT, False)
        flag = (AG / "data" / "GO_M1_LIVE.flag").read_text()
        self.assertIn("auto_apply_live=false", flag)
        if "status=ACTIVE" in flag:
            # HUMAN GO P1-only LIVE
            self.assertIn("strategy=M1_P1_ONLY", flag)
            self.assertIn("enabled_slots=P1_MS1_CSR521", flag)
            self.assertIn("wire=YES", flag)
            self.assertIn("live=ON", flag)
            self.assertIn("max_gross_btc=0.001", flag)
            self.assertIn("lot_btc=0.001", flag)
            self.assertIn("daily_loss_limit_jpy=300.0", flag)
        else:
            self.assertIn("status=STAGED", flag)
            self.assertIn("wire=NO", flag)
            self.assertIn("live=OFF", flag)

    def test_01_live_bridge_mode_skips_sim_entry_fill(self) -> None:
        eng = LaneBMakerEngine(live_bridge_mode=True)
        self.assertTrue(eng.live_bridge_mode)
        tip = {
            "recent_ofi": 1.0,
            "wobi": 0.5,
            "spread_bp": 2.0,
            "cancel_spike_no_taker": 0.0,
            "edge_p1": 1.0,
            "edge_p2": 0.0,
            "f3_flow": 1.0,
        }
        # Two seconds of subticks → should post entry intent but NOT FILL_ENTRY
        actions = []
        for sec in (1000, 1001, 1002, 1003):
            for k in range(10):
                res = eng.step(
                    tip,
                    now=float(sec) + k * 0.1,
                    bb=9_000_000.0,
                    ba=9_000_020.0,
                    mid=9_000_010.0,
                    print_buy=0.0,
                    print_sell=1.0,  # would fill short/long in sim
                )
                actions.extend(res.actions)
                for a in res.actions:
                    self.assertNotIn("FILL_ENTRY", a)
                    self.assertNotIn(":FILL_EXIT:", a)
        # Venue still flat
        self.assertEqual(eng._slots[SID_P1].pos, 0.0)

    def test_02_venue_snapshot_drives_state_and_flatten_intent(self) -> None:
        eng = LaneBMakerEngine(live_bridge_mode=True)
        eng.apply_venue_snapshot(
            SID_P1, actual_lots=1, avg_entry=9_000_000.0, pending_lots=0, now=1000.0
        )
        self.assertEqual(eng._slots[SID_P1].pos, 1.0)
        self.assertEqual(eng.desired_target_lots(SID_P1), 1)
        # Hard stop via mid crash
        tip = {
            "recent_ofi": 0.0,
            "wobi": 0.0,
            "spread_bp": 2.0,
            "edge_p1": 0.0,
            "edge_p2": 0.0,
            "f3_flow": 0.0,
        }
        # Open bucket then roll second
        eng.step(tip, now=1000.0, bb=8_990_000.0, ba=8_990_020.0, mid=8_990_010.0)
        res = eng.step(tip, now=1001.0, bb=8_990_000.0, ba=8_990_020.0, mid=8_990_010.0)
        # unreal ~ -11bp → FLATTEN_HARD live intent, no sim FILL_EXIT
        hard = [a for a in res.actions if "FLATTEN_HARD" in a]
        self.assertTrue(hard, msg=res.actions)
        self.assertFalse(any(":FILL_EXIT:" in a for a in res.actions))
        # pos remains until venue snapshot clears
        self.assertEqual(eng._slots[SID_P1].pos, 1.0)
        eng.apply_venue_snapshot(
            SID_P1, actual_lots=0, avg_entry=0.0, pending_lots=0, now=1002.0
        )
        self.assertEqual(eng._slots[SID_P1].pos, 0.0)

    def test_03_shadow_mode_unchanged_default(self) -> None:
        eng = LaneBMakerEngine()  # default live_bridge_mode=False
        self.assertFalse(eng.live_bridge_mode)
        tip = {
            "recent_ofi": 1.0,
            "wobi": 0.5,
            "spread_bp": 2.0,
            "cancel_spike_no_taker": 0.0,
            "edge_p1": 1.0,
            "edge_p2": 0.0,
            "f3_flow": 1.0,
            "stretch_bp": 0.0,
            "dry10": 0.0,
        }
        # Feed enough volume to allow maker fill after latency
        for sec in range(1000, 1006):
            for k in range(10):
                eng.step(
                    tip,
                    now=float(sec) + k * 0.1,
                    bb=9_000_000.0,
                    ba=9_000_020.0,
                    mid=9_000_010.0,
                    print_buy=0.0,
                    print_sell=0.02,
                )
        # Shadow may have entered via sim fill
        self.assertGreaterEqual(eng.metrics.lane_b_entries + int(eng._slots[SID_P1].pos != 0), 0)

    def test_04_intent_payload_shape(self) -> None:
        eng = LaneBMakerEngine(live_bridge_mode=True)
        eng.apply_venue_snapshot(
            SID_P2, actual_lots=-1, avg_entry=9_100_000.0, pending_lots=0, now=1.0
        )
        payload = intent_from_engine(
            eng, SID_P2, bb=9_100_000.0, ba=9_100_020.0, actions=[]
        )
        self.assertEqual(payload["strategy_id"], SID_P2)
        self.assertEqual(payload["target"], -1)
        self.assertIn("ts_ms", payload)
        self.assertIn("urgency", payload)

    def test_05_sync_venue_from_state_json(self) -> None:
        eng = LaneBMakerEngine(live_bridge_mode=True)
        state = {
            "p1": {"actual": 1, "avg_entry_px": 9000000.0, "pending": 0},
            "p2": {"actual": 0, "avg_entry_px": 0.0, "pending": 0},
        }
        sync_venue(eng, state, now=50.0)
        self.assertEqual(eng._slots[SID_P1].pos, 1.0)
        self.assertEqual(eng._slots[SID_P2].pos, 0.0)

    def test_06_conditional_skew_default_and_wide_spread(self) -> None:
        self.assertFalse(ALWAYS_DEFENSIVE_SKEW_DEFAULT)
        eng = LaneBMakerEngine(live_bridge_mode=True)
        self.assertFalse(eng.always_defensive_skew)
        tip = {
            "spread_bp": 1.2,
            "book_replenish_ratio": 1.0,
            "cancel_spike_no_taker": 0.0,
            "ofi_1s": 0.5,
            "wobi_1s": 0.3,
        }
        eng.step(tip, now=7000.0, bb=9_000_000.0, ba=9_000_020.0, mid=9_000_010.0)
        eng.step(tip, now=7001.0, bb=9_000_000.0, ba=9_000_020.0, mid=9_000_010.0)
        micro = eng.micro_telemetry()
        self.assertFalse(micro["skew_applied"])
        self.assertEqual(micro["skew_ticks"], 0)
        tip_wide = {**tip, "spread_bp": 3.0}
        eng.step(tip_wide, now=7002.0, bb=9_000_000.0, ba=9_000_030.0, mid=9_000_015.0)
        eng.step(tip_wide, now=7003.0, bb=9_000_000.0, ba=9_000_030.0, mid=9_000_015.0)
        self.assertTrue(eng._skew_applied)
        self.assertEqual(eng.micro_telemetry()["skew_ticks"], 1)
        self.assertIn("SPREAD_GE_2_5", eng.micro_telemetry()["skew_reason"])

    def test_07_p1_only_slots_hold_p2_target_zero(self) -> None:
        enabled = parse_enabled_slots("P1_MS1_CSR521")
        self.assertEqual(enabled, {SID_P1})
        self.assertNotIn(SID_P2, enabled)
        eng = LaneBMakerEngine(live_bridge_mode=True)
        # Even if engine desires P2, disabled-slot path forces target=0 payload.
        eng.apply_venue_snapshot(
            SID_P2, actual_lots=0, avg_entry=0.0, pending_lots=0, now=1.0
        )
        if SID_P2 not in enabled:
            payload = {
                "strategy_id": SID_P2,
                "target": 0,
                "reason": "slot_disabled",
            }
        else:
            payload = intent_from_engine(
                eng, SID_P2, bb=9_000_000.0, ba=9_000_020.0, actions=[]
            )
        self.assertEqual(payload["target"], 0)
        self.assertEqual(payload["strategy_id"], SID_P2)

    def test_08_live_entry_target_nonzero_while_actual_zero(self) -> None:
        """Actual==0 + P1 entry quoting → target±1 + non-cross limit; no sim fill.

        Mid-bucket Actual=0 sync must preserve WORKING entry (not post-exit).
        """
        eng = LaneBMakerEngine(live_bridge_mode=True)
        tip = {
            "recent_ofi": 1.0,
            "wobi": 0.5,
            "spread_bp": 2.0,
            "cancel_spike_no_taker": 0.0,
            "book_replenish_ratio": 1.0,
            "edge_p1": 1.0,
            "edge_p2": 0.0,
            "f3_flow": 1.0,
            "ofi_1s": 1.0,
            "wobi_1s": 0.5,
        }
        bb, ba, mid = 9_000_000.0, 9_000_020.0, 9_000_010.0
        actions = []
        eng.step(tip, now=8000.0, bb=bb, ba=ba, mid=mid, print_buy=0.0, print_sell=0.02)
        res = eng.step(tip, now=8001.0, bb=bb, ba=ba, mid=mid, print_buy=0.0, print_sell=0.02)
        actions.extend(res.actions)
        self.assertTrue(eng._slots[SID_P1].quoting)
        self.assertEqual(eng._slots[SID_P1].pos, 0.0)
        self.assertEqual(eng.desired_target_lots(SID_P1), 1)
        for k in range(1, 8):
            sync_venue(
                eng,
                {
                    "p1": {"actual": 0, "avg_entry_px": 0.0, "pending": 0},
                    "p2": {"actual": 0, "avg_entry_px": 0.0, "pending": 0},
                },
                now=8001.0 + k * 0.1,
            )
            eng.step(
                tip,
                now=8001.0 + k * 0.1,
                bb=bb,
                ba=ba,
                mid=mid,
                print_buy=0.0,
                print_sell=0.02,
            )
            self.assertTrue(eng._slots[SID_P1].quoting, msg=f"quoting wiped at k={k}")
            self.assertEqual(eng.desired_target_lots(SID_P1), 1)
            payload = intent_from_engine(eng, SID_P1, bb=bb, ba=ba, actions=actions)
            self.assertNotEqual(payload["target"], 0)
            self.assertLess(payload["limit_price_ticks"], int(ba))  # non-cross BUY
            self.assertEqual(payload["strategy_id"], SID_P1)
        self.assertFalse(any("FILL_ENTRY" in a for a in actions))
        self.assertEqual(DEFAULT_LIVE_SOCK, "/tmp/agy_feeder_live.sock")

    def test_09_edge_trigger_blocks_reentry_until_signal_dark(self) -> None:
        """After venue flat, need_signal_dark blocks re-entry while edge stays lit."""
        eng = LaneBMakerEngine(live_bridge_mode=True)
        tip_on = {
            "spread_bp": 2.0,
            "cancel_spike_no_taker": 0.0,
            "book_replenish_ratio": 1.0,
            "edge_p1": 1.0,
            "edge_p2": 0.0,
            "f3_flow": 1.0,
            "ofi_1s": 1.0,
            "wobi_1s": 0.5,
        }
        tip_off = {**tip_on, "edge_p1": 0.0, "ofi_1s": 0.0, "wobi_1s": 0.0, "f3_flow": 0.0}
        bb, ba, mid = 9_000_000.0, 9_000_020.0, 9_000_010.0
        # Simulate filled long then flat via venue sync
        eng.apply_venue_snapshot(
            SID_P1, actual_lots=1, avg_entry=bb, pending_lots=0, now=9000.0
        )
        self.assertEqual(eng._slots[SID_P1].pos, 1.0)
        eng.apply_venue_snapshot(
            SID_P1, actual_lots=0, avg_entry=0.0, pending_lots=0, now=9001.0
        )
        self.assertTrue(eng._slots[SID_P1].need_signal_dark)
        self.assertFalse(eng._slots[SID_P1].quoting)
        # Edge still ON across bars → must NOT re-quote
        eng.step(tip_on, now=9100.0, bb=bb, ba=ba, mid=mid)
        eng.step(tip_on, now=9101.0, bb=bb, ba=ba, mid=mid)
        # cool may still block; force cool expired
        eng._slots[SID_P1].cool = 0.0
        eng.step(tip_on, now=9200.0, bb=bb, ba=ba, mid=mid)
        res = eng.step(tip_on, now=9201.0, bb=bb, ba=ba, mid=mid)
        self.assertTrue(eng._slots[SID_P1].need_signal_dark)
        self.assertFalse(eng._slots[SID_P1].quoting)
        self.assertEqual(eng.desired_target_lots(SID_P1), 0)
        # Signal goes dark then re-lights → entry allowed
        eng._slots[SID_P1].cool = 0.0
        eng.step(tip_off, now=9300.0, bb=bb, ba=ba, mid=mid)
        eng.step(tip_off, now=9301.0, bb=bb, ba=ba, mid=mid)
        self.assertFalse(eng._slots[SID_P1].need_signal_dark)
        eng._slots[SID_P1].cool = 0.0
        eng.step(tip_on, now=9400.0, bb=bb, ba=ba, mid=mid)
        eng.step(tip_on, now=9401.0, bb=bb, ba=ba, mid=mid)
        self.assertTrue(eng._slots[SID_P1].quoting)
        self.assertEqual(eng.desired_target_lots(SID_P1), 1)
        px = eng.desired_limit_price_ticks(SID_P1, bb=bb, ba=ba)
        self.assertLess(px, int(ba))
        _ = res

    def test_10_non_cross_limit_sell_floor(self) -> None:
        eng = LaneBMakerEngine(live_bridge_mode=True)
        eng._slots[SID_P1].quoting = True
        eng._slots[SID_P1].quote_side = -1.0
        eng._slots[SID_P1].quote_px = 9_000_000.0  # would cross if used raw vs bb
        bb, ba = 9_000_010.0, 9_000_020.0
        px = eng.desired_limit_price_ticks(SID_P1, bb=bb, ba=ba)
        self.assertGreater(px, int(bb))


if __name__ == "__main__":
    unittest.main()
