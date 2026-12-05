# -*- coding: utf-8 -*-
"""A1+E2 Warm Path + microstructure + LUT + gapcore paper UDS tests."""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GAPCORE = Path("/home/azureuser/gapcore-platform")


class TestA1Netting(unittest.TestCase):
    def test_pyramid_collapses_to_one_lot(self) -> None:
        from scripts.portfolio_runtime.a1_e2_brain import a1_net_target

        t, reason = a1_net_target(
            {
                "TF_BREAKOUT_FLOW_EV_900": 0.001,
                "TF_TAKER_TREND_VR20_IMB85_120": 0.001,
            }
        )
        self.assertEqual(t, 1)
        self.assertIn("PYRAMID_SUPPRESS", reason)

    def test_opposite_nets_flat(self) -> None:
        from scripts.portfolio_runtime.a1_e2_brain import a1_net_target

        t, reason = a1_net_target(
            {
                "TF_BREAKOUT_FLOW_EV_900": 0.001,
                "TF_TAKER_TREND_VR20_IMB85_120": -0.001,
            }
        )
        self.assertEqual(t, 0)
        self.assertIn("FLAT_NETTED", reason)


class TestEntryVetoMicro(unittest.TestCase):
    def test_cancel_spike_blocks_entry(self) -> None:
        from scripts.portfolio_runtime.a1_e2_brain import E2ExitStateMachine, entry_veto_reason

        tip = {
            "cancel_spike_no_taker": 0.80,
            "book_replenish_ratio": 1.0,
            "queue_depletion_rate_bid": 0.0,
            "queue_depletion_rate_ask": 0.0,
            "wall_collapse_bid": 0.0,
            "wall_collapse_ask": 0.0,
        }
        self.assertIn("CANCEL_SPIKE", entry_veto_reason(1, tip) or "")
        sm = E2ExitStateMachine()
        d = sm.step(
            actual_lots=0,
            entry_target=1,
            entry_reason="ENTRY_A1:X",
            unrealized_bp=0.0,
            tip=tip,
        )
        self.assertEqual(d.target, 0)
        self.assertIn("ENTRY_VETO", d.reason)

    def test_ask_vacuum_blocks_long(self) -> None:
        from scripts.portfolio_runtime.a1_e2_brain import entry_veto_reason

        tip = {
            "cancel_spike_no_taker": 0.0,
            "book_replenish_ratio": 0.1,
            "queue_depletion_rate_ask": 0.5,
            "queue_depletion_rate_bid": 0.0,
            "wall_collapse_ask": 0.0,
            "wall_collapse_bid": 0.0,
        }
        self.assertIn("ASK_VACUUM", entry_veto_reason(1, tip) or "")


class TestE2LutMapping(unittest.TestCase):
    def test_contev_negative_soft(self) -> None:
        from scripts.portfolio_runtime.a1_e2_brain import E2ExitStateMachine, ExitPhase
        from scripts.portfolio_runtime.gapcore_uds_client import URGENCY_PASSIVE

        # TF X3 path: explicit cont_ev < 0 → soft (no MM LUT)
        sm = E2ExitStateMachine(use_mm_exits=False)
        d = sm.step(
            actual_lots=1,
            entry_target=1,
            entry_reason="ENTRY_A1:X",
            unrealized_bp=-2.0,
            cont_ev_bp=-0.5,
            tip={"recent_ofi": 0.0, "spread_bp": 2.0},
        )
        self.assertEqual(d.phase, ExitPhase.FLATTEN_SOFT)
        self.assertEqual(d.target, 0)
        self.assertEqual(d.urgency, URGENCY_PASSIVE)

    def test_p_hardstop_hard(self) -> None:
        from scripts.portfolio_runtime.a1_e2_brain import E2ExitStateMachine, ExitPhase
        from scripts.portfolio_runtime.gapcore_uds_client import URGENCY_CROSS

        # MM-scoped path only
        sm = E2ExitStateMachine(use_mm_exits=True)
        d = sm.step(
            actual_lots=1,
            entry_target=1,
            entry_reason="ENTRY_A1:X",
            unrealized_bp=-5.0,
            p_hardstop=0.70,
            cont_ev_bp=1.0,
        )
        self.assertEqual(d.phase, ExitPhase.FLATTEN_HARD)
        self.assertEqual(d.target, 0)
        self.assertEqual(d.urgency, URGENCY_CROSS)
        self.assertIn("P_HARDSTOP", d.reason)

    def test_tf_ignores_mm_p_hardstop(self) -> None:
        from scripts.portfolio_runtime.a1_e2_brain import E2ExitStateMachine, ExitPhase

        sm = E2ExitStateMachine(use_mm_exits=False)
        d = sm.step(
            actual_lots=1,
            entry_target=1,
            entry_reason="ENTRY_A1:X",
            unrealized_bp=-5.0,
            tip={"recent_ofi": 0.4, "spread_bp": 2.0},
            hold_sec=5.0,
        )
        # Strong aligned flow → hold despite what MM LUT would say
        self.assertEqual(d.phase, ExitPhase.EV_HOLD)
        self.assertEqual(d.target, 1)

    def test_irreversible_after_hard(self) -> None:
        from scripts.portfolio_runtime.a1_e2_brain import E2ExitStateMachine, ExitPhase

        sm = E2ExitStateMachine(use_mm_exits=True)
        sm.step(
            actual_lots=1,
            entry_target=1,
            entry_reason="ENTRY_A1:X",
            unrealized_bp=-5.0,
            p_hardstop=0.7,
            cont_ev_bp=1.0,
        )
        d = sm.step(
            actual_lots=1,
            entry_target=1,
            entry_reason="ENTRY_A1:X",
            unrealized_bp=5.0,
            p_hardstop=0.1,
            cont_ev_bp=2.0,
        )
        self.assertEqual(d.phase, ExitPhase.FLATTEN_HARD)
        self.assertEqual(d.target, 0)

    def test_catastrophic_emergency(self) -> None:
        from scripts.portfolio_runtime.a1_e2_brain import E2ExitStateMachine
        from scripts.portfolio_runtime.gapcore_uds_client import URGENCY_EMERGENCY

        sm = E2ExitStateMachine(use_mm_exits=False)
        d = sm.step(
            actual_lots=1,
            entry_target=1,
            entry_reason="ENTRY_A1:X",
            unrealized_bp=-95.0,
            tip={"recent_ofi": 0.5, "spread_bp": 2.0},
        )
        self.assertEqual(d.urgency, URGENCY_EMERGENCY)
        self.assertIn("CATASTROPHIC", d.reason)

    def test_edge_no_reentry_until_reset(self) -> None:
        from scripts.portfolio_runtime.a1_e2_brain import TfSingleOwnerSM

        sm = TfSingleOwnerSM()
        tip_on = {
            "taker_trend_10s_vr20_imb85_long": 1.0,
            "overheat_stall_rev": 0.0,
            "breakout_flow_900s": 0.0,
            "recent_ofi": 0.0,
            "spread_bp": 2.0,
        }
        tip_off = {**tip_on, "taker_trend_10s_vr20_imb85_long": 0.0}
        t0 = 1_000_000.0
        mid = 10_000_000.0
        r0 = sm.step(tip_on, signal_ts=t0, mid=mid, bb=mid - 1, ba=mid + 1)
        self.assertGreater(abs(r0.desired_legs["TF_TAKER_TREND_VR20_IMB85_120"]), 0)
        # Force flatten via opposing flow surge while tip LEVEL stays ON
        tip_surge = {**tip_on, "recent_ofi": -0.5}
        for i in range(1, 5):
            sm.step(tip_surge, signal_ts=t0 + i, mid=mid, bb=mid - 1, ba=mid + 1)
        self.assertIsNone(sm.legs["TF_TAKER_TREND_VR20_IMB85_120"])
        # Level still ON without reset-to-zero → no re-entry (churn structurally blocked)
        r_block = sm.step(tip_on, signal_ts=t0 + 10, mid=mid, bb=mid - 1, ba=mid + 1)
        self.assertAlmostEqual(r_block.desired_legs["TF_TAKER_TREND_VR20_IMB85_120"], 0.0)
        # Reset to zero then fresh edge
        sm.step(tip_off, signal_ts=t0 + 11, mid=mid, bb=mid - 1, ba=mid + 1)
        r_re = sm.step(tip_on, signal_ts=t0 + 12, mid=mid, bb=mid - 1, ba=mid + 1)
        self.assertGreater(abs(r_re.desired_legs["TF_TAKER_TREND_VR20_IMB85_120"]), 0)

    def test_lut_fallback_does_not_crash(self) -> None:
        from scripts.portfolio_runtime.a1_e2_brain import PositionEvLut

        lut = PositionEvLut(path=Path("/tmp/does_not_exist_lut.json"))
        ev = lut.evaluate(hold_sec=12.0, unrealized_bp=-3.0, mfe_bp=0.5)
        self.assertFalse(ev.lut_ok)
        self.assertEqual(ev.source, "flow_fallback")
        self.assertGreaterEqual(ev.p_hardstop, 0.0)


class TestMicroFeaturesIncremental(unittest.TestCase):
    def test_depth_drop_raises_cancel_spike(self) -> None:
        from antigravity.quant_pipeline.feeder_ipc import TickFrame
        from scripts.portfolio_runtime.features_incremental import IncrementalM2Features

        feats = IncrementalM2Features()
        base_ms = int(time.time() * 1000)
        # Seed stable book
        for i in range(5):
            fr = TickFrame(
                seq=i,
                wall_ms=base_ms + i * 50,
                board_wall_ms=base_ms + i * 50,
                bb=100.0,
                ba=100.1,
                mid=100.05,
                bb_sz=1.0,
                ba_sz=1.0,
                bid_depth5=5.0,
                ask_depth5=5.0,
                micro_skew_bp=0.0,
                prints=[],
            )
            tip = feats.on_tick(fr)
        # Sudden depth collapse without prints → cancel spike / depletion
        fr = TickFrame(
            seq=99,
            wall_ms=base_ms + 300,
            board_wall_ms=base_ms + 300,
            bb=100.0,
            ba=100.1,
            mid=100.05,
            bb_sz=0.2,
            ba_sz=0.2,
            bid_depth5=0.5,
            ask_depth5=0.5,
            micro_skew_bp=0.0,
            prints=[],
        )
        tip = feats.on_tick(fr)
        self.assertIn("cancel_spike_no_taker", tip)
        self.assertGreaterEqual(tip["cancel_spike_no_taker"], 0.45)
        self.assertGreater(tip["queue_depletion_rate_bid"], 0.2)


class TestPrivateKeyGuard(unittest.TestCase):
    def test_private_keys_scrubbed_then_clean(self) -> None:
        from scripts.portfolio_runtime import gapcore_uds_client as mod

        os.environ["BITFLYER_API_KEY"] = "x"
        os.environ["BITFLYER_API_SECRET"] = "y"
        removed = mod.scrub_private_api_env()
        self.assertIn("BITFLYER_API_KEY", removed)
        self.assertNotIn("BITFLYER_API_KEY", os.environ)
        # After scrub, client may construct (no UDS connect required for guard)
        mod._assert_no_private_api(scrub=False)

    def test_runtime100_live_refuses_bf_client(self) -> None:
        from scripts.portfolio_runtime.runtime100 import Runtime100

        os.environ["WIRE"] = "YES"
        os.environ["LIVE"] = "ON"
        os.environ["GO"] = "ACTIVE"
        os.environ["AUTO_APPLY_LIVE"] = "False"
        os.environ["ENABLE_REAL_TRADING"] = "false"
        os.environ["RUNTIME100_EXECUTOR"] = "gapcore_uds"
        try:
            with self.assertRaises(RuntimeError) as ctx:
                Runtime100(mode="live", bf_client=object())
            self.assertIn("bf_client", str(ctx.exception))
        finally:
            for k in (
                "WIRE",
                "LIVE",
                "GO",
                "AUTO_APPLY_LIVE",
                "ENABLE_REAL_TRADING",
                "RUNTIME100_EXECUTOR",
            ):
                os.environ.pop(k, None)


@unittest.skipUnless(GAPCORE.exists(), "gapcore-platform missing")
class TestTfPaperUdsSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bin = GAPCORE / "bin" / "tf-runtime100-paper-bridge"
        cls.bin.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            ["go", "build", "-o", str(cls.bin), "./cmd/tf-runtime100-paper-bridge"],
            cwd=str(GAPCORE),
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            raise unittest.SkipTest(f"go build failed: {r.stderr}")

    def test_bidi_intent_and_fill(self) -> None:
        from scripts.portfolio_runtime.gapcore_uds_client import (
            GapcoreUdsClient,
            URGENCY_PASSIVE,
        )

        td = tempfile.mkdtemp(prefix="tf100-paper-")
        uds = str(Path(td) / "tf.sock")
        state = str(Path(td) / "state.json")
        proc = subprocess.Popen(
            [
                str(self.bin),
                "-uds",
                uds,
                "-state",
                state,
                "-state-dir",
                td,
                "-fill-ms",
                "80",
                "-duration",
                "15s",
            ],
            cwd=str(GAPCORE),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            for _ in range(50):
                if Path(uds).exists():
                    break
                time.sleep(0.05)
            self.assertTrue(Path(uds).exists(), "uds not created")

            cli = GapcoreUdsClient(uds, ttl_ms=5000, assert_no_keys=True)
            snap0 = cli.connect()
            self.assertEqual(snap0.actual, 0)
            self.assertAlmostEqual(snap0.daily_limit_jpy, 500.0, places=0)

            cli.send_intent(
                1,
                reason="ENTRY_A1:TF_BREAKOUT_FLOW_EV_900",
                urgency=URGENCY_PASSIVE,
                limit_price_ticks=10_000_000,
            )
            filled = cli.wait_until(lambda s: s.actual == 1, timeout=3.0)
            self.assertEqual(filled.actual, 1, f"fill missing last={cli.last}")

            cli.send_intent(0, reason="FLATTEN_SOFT_CONTEV", urgency=URGENCY_PASSIVE)
            flat = cli.wait_until(
                lambda s: s.actual == 0 and s.target == 0, timeout=3.0
            )
            self.assertEqual(flat.actual, 0, f"flatten missing last={cli.last}")
            self.assertEqual(flat.target, 0)
            cli.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    unittest.main()
