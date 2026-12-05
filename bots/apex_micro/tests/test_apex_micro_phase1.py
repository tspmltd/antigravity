#!/usr/bin/env python3
"""Phase-1/3 unit tests for APEX_MICRO (no LIVE, no network)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

AG = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(AG))

from bots.apex_micro.adapters.honest_dryrun_adapter import HonestDryrunAdapter
from bots.apex_micro.adapters.live_blocked import LiveApiBlockedError, assert_live_blocked, place_live_order
from bots.apex_micro.core.execution_fsm import ExecutionFSM, FSMState
from bots.apex_micro.core.feature_engine import BookTick, FeatureEngine
from bots.apex_micro.core.risk_guard import RiskGuard
from bots.apex_micro.core.strategy_brain import StrategyBrain


class TestLiveBlock(unittest.TestCase):
    def test_shadow_ok_live_blocked(self):
        assert_live_blocked("SHADOW_HONEST")
        with self.assertRaises(LiveApiBlockedError):
            assert_live_blocked("LIVE")
        with self.assertRaises(LiveApiBlockedError):
            place_live_order()


class TestFSM(unittest.TestCase):
    def test_soft_hard_paths(self):
        fsm = ExecutionFSM(hard_stop_bp=-1.8)
        fsm.request_enter("BUY", 100.0, 0.001, ts_ms=0)
        self.assertEqual(fsm.state, FSMState.ENTER)
        fsm.on_enter_filled("BUY", 0.001, 100.0, 1)
        self.assertEqual(fsm.state, FSMState.HOLD)
        fsm.request_flatten_soft("tp")
        self.assertEqual(fsm.state, FSMState.FLATTEN_SOFT)
        closed = fsm.on_flatten_filled()
        self.assertEqual(fsm.state, FSMState.FLAT)
        self.assertEqual(closed["side"], "BUY")

    def test_maker_offset_3s_stale_pull(self):
        fsm = ExecutionFSM(maker_timeout_ms=3000, hard_stop_bp=-4.5)
        bid, ask, mid = 100.0, 100.2, 100.1
        px = ExecutionFSM.maker_offset_px("BUY", bid, ask, mid, 0.97)
        self.assertLess(px, ask)
        self.assertGreaterEqual(px, bid)
        fsm.request_enter("BUY", px, 0.001, ts_ms=1000, timeout_ms=3000)
        self.assertEqual(fsm.state, FSMState.ENTER)
        self.assertFalse(fsm.should_pull_stale(2000))
        self.assertFalse(fsm.should_pull_stale(3999))
        self.assertTrue(fsm.should_pull_stale(4000))
        fsm.pull_enter("STALE_3S")
        self.assertEqual(fsm.state, FSMState.FLAT)
        self.assertIn("PULLED", fsm.last_event)

    def test_trail_and_tp_marks(self):
        fsm = ExecutionFSM(trail_arm_bp=4.0, trail_drop_bp=1.5, tp_bp=15.0, hard_stop_bp=-4.5)
        fsm.request_enter("BUY", 100.0, 0.001, 0)
        fsm.on_enter_filled("BUY", 0.001, 100.0, 0)
        fsm.mark_hold_pnl(100.05)  # +5bp
        self.assertTrue(fsm.pos.trail_armed)
        self.assertGreaterEqual(fsm.pos.mfe_bp, 4.0)
        fsm.mark_hold_pnl(100.03)  # giveback ~2bp from peak 5 → trail hit
        self.assertTrue(fsm.trail_hit())
        self.assertTrue(fsm.tp_hit(100.16))  # +16bp > 15


class TestRisk(unittest.TestCase):
    def test_cooldown_and_daily_cap(self):
        with tempfile.TemporaryDirectory() as td:
            g = RiskGuard(
                cooldown_ms=1000,
                max_orders_per_minute=20,
                daily_loss_limit_jpy=-1000,
                state_path=Path(td) / "risk_state.json",
            )
            ok, _ = g.allow_order(10_000)
            self.assertTrue(ok)
            g.register_order(10_000)
            ok2, why = g.allow_order(10_500)
            self.assertFalse(ok2)
            self.assertIn("COOLDOWN", why)
            g.record_pnl_jpy(-1001, ts_ms=20_000)
            self.assertTrue(g._halted)


class TestAdapter(unittest.TestCase):
    def test_no_phantom_cross(self):
        ad = HonestDryrunAdapter(rtt_ms=120)
        ok, msg = ad.post_maker(
            "BUY", 101.0, 0.001, 0, [{"price": 100.0, "size": 0.001}], bid=100.0, ask=101.0
        )
        self.assertFalse(ok)
        self.assertIn("CROSS", msg)

    def test_taker_enter_rtt(self):
        ad = HonestDryrunAdapter(rtt_ms=120)
        with self.assertRaises(ValueError):
            ad.taker_enter("BUY", 0.001, 100.0, 101.0, signal_ts_ms=0, fill_ts_ms=50)
        fill = ad.taker_enter("BUY", 0.001, 100.0, 101.0, signal_ts_ms=0, fill_ts_ms=120)
        self.assertEqual(fill["px"], 101.0)
        self.assertEqual(fill["src"], "TAKER_CROSS_ENTRY")

    def test_maker_post_cancel_rtt_120ms(self):
        ad = HonestDryrunAdapter(rtt_ms=120)
        ok, _ = ad.post_maker(
            "BUY", 100.0, 0.001, 0, [{"price": 100.0, "size": 0.0}], bid=100.0, ask=100.2
        )
        self.assertTrue(ok)
        self.assertEqual(ad.request_cancel(1000), "CANCEL_PENDING_RTT")
        # still alive before RTT
        self.assertIsNotNone(ad.working)
        ad.on_market(1119, 100.0, 100.2, 0.0, 0.0, "")
        self.assertIsNotNone(ad.working)
        ad.on_market(1120, 100.0, 100.2, 0.0, 0.0, "")
        self.assertIsNone(ad.working)


class TestBrainPhase3(unittest.TestCase):
    def _rules(self, **over):
        rules = {
            "entry_enabled": True,
            "spread_min_bp": 1.25,
            "spread_max_bp": 3.5,
            "size_btc": 0.001,
            "toxicity_veto": {
                "enabled": True,
                "bid_side_any": [{"feature": "bid_depth_decay_1s", "op": "<=", "value": -0.08}],
                "ask_side_any": [{"feature": "ask_depth_decay_1s", "op": "<=", "value": -0.08}],
            },
            "inventory": {
                "skew_after_ms": 5000,
                "skew_step_bp": 0.25,
                "skew_interval_ms": 1000,
                "hard_stop_bp": -1.8,
                "max_hold_ms": 20000,
            },
            "hard_exit": {"hard_stop_bp": -1.8},
        }
        rules.update(over)
        return rules

    def test_spread_gate_and_veto(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(self._rules(), f)
            path = Path(f.name)
        brain = StrategyBrain(path, force_entry_eval=False)
        self.assertFalse(brain.force_entry_eval)
        # spread too tight
        d0 = brain.decide({"spread_bp": 1.0, "bid_depth_decay_1s": 0.0, "ask_depth_decay_1s": 0.0}, False)
        self.assertEqual(d0.action, "HOLD_FLAT")
        # open spread, both sides OK
        d1 = brain.decide({"spread_bp": 1.4, "bid_depth_decay_1s": 0.0, "ask_depth_decay_1s": 0.0}, False)
        self.assertEqual(d1.action, "QUOTE")
        self.assertTrue(d1.quote_bid and d1.quote_ask)
        # toxic bid only
        d2 = brain.decide({"spread_bp": 1.4, "bid_depth_decay_1s": -0.2, "ask_depth_decay_1s": 0.0}, False)
        self.assertEqual(d2.action, "QUOTE")
        self.assertFalse(d2.quote_bid)
        self.assertTrue(d2.quote_ask)
        # inventory hard stop
        d3 = brain.decide(
            {"spread_bp": 1.4},
            True,
            unrealized_bp=-2.0,
            hold_ms=1000,
            bid=100,
            ask=101,
            mid=100.5,
            inventory_side="BUY",
        )
        self.assertEqual(d3.action, "HARD_EXIT")
        # skew exit hint
        d4 = brain.decide(
            {"spread_bp": 1.4},
            True,
            unrealized_bp=0.2,
            hold_ms=6000,
            bid=100,
            ask=101,
            mid=100.5,
            inventory_side="BUY",
        )
        self.assertEqual(d4.action, "EXIT_SKEW")
        self.assertIsNotNone(d4.exit_px_hint)


class TestBrainPhase5(unittest.TestCase):
    def _rules(self, **over):
        rules = {
            "strategy": "MomentumOnset_H8_AsymMakerTP",
            "LIVE": "OFF",
            "entry_enabled": True,
            "entry": {
                "side": "BUY",
                "size_btc": 0.001,
                "spread_max_bp": 1.15,
                "mom_5_15_bp_min": 1.5,
                "ret_60s_bp_abs_max": 6.0,
                "h8": {
                    "exclude_fake_cancel_only": True,
                    "taker_aggressiveness_gt": 0.0,
                    "log_depth_ratio_l5_gt": 0.0,
                    "wobi_l1_gt": 0.10,
                    "require_h9_moderate": False,
                },
            },
            "exit": {"tp_bp": 2.2, "sl_bp": -4.0, "timeout_ms": 25000},
        }
        rules.update(over)
        return rules

    def test_mom_h8_enter_and_asym_exit(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(self._rules(), f)
            path = Path(f.name)
        brain = StrategyBrain(path)
        base = {
            "spread_bp": 1.0,
            "mom_5_15_bp": 2.0,
            "ret_5s_bp": 1.0,
            "ret_60s_bp_abs": 2.0,
            "fake_cancel_only": 0.0,
            "taker_aggressiveness": 0.2,
            "wobi_l1": 0.2,
            "log_depth_ratio_l5": 0.1,
        }
        d0 = brain.decide({**base, "mom_5_15_bp": 0.5}, False)
        self.assertEqual(d0.action, "HOLD_FLAT")
        d1 = brain.decide(base, False)
        self.assertEqual(d1.action, "TAKER_ENTER")
        d2 = brain.decide(
            base, True, unrealized_bp=-4.5, hold_ms=1000, bid=99, ask=100, mid=99.5, inventory_side="BUY", entry_px=100
        )
        self.assertEqual(d2.action, "SL_EXIT")
        d3 = brain.decide(
            base, True, unrealized_bp=0.5, hold_ms=1000, bid=99, ask=100.3, mid=100.1, inventory_side="BUY", entry_px=100
        )
        self.assertEqual(d3.action, "MAKER_TP")
        self.assertGreaterEqual(d3.exit_px_hint, 100 * (1 + 2.2 / 10000))


class TestBrainPhase8(unittest.TestCase):
    def _rules(self, **over):
        rules = {
            "strategy": "MakerOffset_TrailTP15",
            "LIVE": "OFF",
            "entry_enabled": True,
            "execution": {
                "entry": "MAKER_OFFSET",
                "maker_offset_ratio": 0.97,
                "maker_timeout_ms": 3000,
            },
            "entry": {
                "spread_max_bp": 3.0,
                "wobi_abs_min": 0.35,
                "size_btc": 0.001,
                "h8": {"enabled": False},
            },
            "exit": {
                "style": "TRAIL_TP15",
                "tp_bp": 15.0,
                "trail_arm_bp": 4.0,
                "trail_drop_bp": 1.5,
                "sl_bp": -4.5,
                "max_hold_ms": 300000,
            },
        }
        rules.update(over)
        return rules

    def test_maker_enter_and_stale_pull(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(self._rules(), f)
            path = Path(f.name)
        brain = StrategyBrain(path)
        feats = {
            "spread_bp": 1.5,
            "wobi_l1": 0.4,
            "taker_aggressiveness": 0.2,
            "fake_cancel_only": 0.0,
        }
        d = brain.decide(feats, False, bid=100.0, ask=100.2, mid=100.1)
        self.assertEqual(d.action, "MAKER_ENTER")
        self.assertIsNotNone(d.exit_px_hint)
        d_pull = brain.decide(
            feats, False, enter_working=True, enter_age_ms=3000, bid=100.0, ask=100.2, mid=100.1
        )
        self.assertEqual(d_pull.action, "PULL")
        d_trail = brain.decide(
            feats,
            True,
            unrealized_bp=2.4,
            hold_ms=10000,
            bid=100.0,
            ask=100.2,
            mid=100.1,
            inventory_side="BUY",
            entry_px=100.0,
            mfe_bp=4.0,
            lock_armed=True,
        )
        self.assertEqual(d_trail.action, "TRAIL_EXIT")


class TestBrainPhase7(unittest.TestCase):
    def _rules(self, **over):
        rules = {
            "strategy": "FreshMom_ProfitLock_CSR521",
            "LIVE": "OFF",
            "entry_enabled": True,
            "entry": {
                "side": "BUY",
                "size_btc": 0.001,
                "spread_max_bp": 1.20,
                "mom_5_10_bp_min": 1.5,
                "ret_60s_bp_abs_max": 4.5,
                "h8": {"enabled": False},
            },
            "exit": {
                "style": "PROFIT_LOCK",
                "arm_bp": 1.5,
                "trail_bp": 0.6,
                "stagnant_ms": 15000,
                "stagnant_pnl_bp": -0.5,
                "sl_bp": -3.5,
                "max_hold_ms": 30000,
            },
        }
        rules.update(over)
        return rules

    def test_profit_lock_and_stagnant_cut(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(self._rules(), f)
            path = Path(f.name)
        brain = StrategyBrain(path)
        base = {
            "spread_bp": 1.0,
            "mom_5_10_bp": 2.0,
            "ret_5s_bp": 1.0,
            "ret_60s_bp_abs": 2.0,
            "fake_cancel_only": 0.0,
        }
        self.assertEqual(brain.decide(base, False).action, "TAKER_ENTER")
        # profit lock: armed MFE=2.0, giveback to 1.3 (= MFE-0.7) with trail 0.6 → exit
        d_pl = brain.decide(
            base,
            True,
            unrealized_bp=1.3,
            hold_ms=5000,
            bid=100,
            ask=100.1,
            inventory_side="BUY",
            mfe_bp=2.0,
            lock_armed=True,
        )
        self.assertEqual(d_pl.action, "PROFIT_LOCK_EXIT")
        # stagnant loser only
        d_st = brain.decide(
            base,
            True,
            unrealized_bp=-0.8,
            hold_ms=16000,
            bid=99.9,
            ask=100,
            inventory_side="BUY",
            mfe_bp=0.2,
            lock_armed=False,
        )
        self.assertEqual(d_st.action, "STAGNANT_CUT")
        # winner past stagnant window stays (HOLD_POS)
        d_win = brain.decide(
            base,
            True,
            unrealized_bp=0.8,
            hold_ms=16000,
            bid=100,
            ask=100.1,
            inventory_side="BUY",
            mfe_bp=1.0,
            lock_armed=False,
        )
        self.assertEqual(d_win.action, "HOLD_POS")


class TestFeatures(unittest.TestCase):
    def test_o1_update_1s_aliases(self):
        eng = FeatureEngine()
        t0 = BookTick(0, 100.0, 99.0, 101.0, 200.0, 0.2, 0.05, 0.05, 0.1, 0.1, 0.1, 0.0, 0.0)
        eng.update(t0)
        t1 = BookTick(1000, 100.0, 99.0, 101.0, 200.0, 0.1, 0.04, 0.05, 0.2, 0.05, 0.2, 0.02, 0.0)
        f = eng.update(t1)
        self.assertIn("bid_depth_decay_1s", f)
        self.assertIn("wobi_velocity_1s", f)
        self.assertLess(f["wobi_velocity_1s"], 0)
        self.assertIn("mom_5_15_bp", f)
        self.assertIn("mom_5_10_bp", f)
        self.assertIn("ret_5s_bp", f)


if __name__ == "__main__":
    unittest.main()
