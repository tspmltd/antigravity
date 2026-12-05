#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase 1: HonestAdverseKit profile layers (scalp path_toxic OFF + hard stop)."""
from __future__ import annotations

import tempfile
import unittest

from antigravity.quant_pipeline.honest_adverse_kit import (
    ADVERSE_FAST_MAE_BP,
    ENTRY_ADVERSE_SCORE_MAX,
    HARD_STOP_BP,
    HonestAdverseKit,
    StrategyProfile,
)


class TestHonestAdverseKitProfiles(unittest.TestCase):
    def _kit(self, profile: StrategyProfile) -> HonestAdverseKit:
        return HonestAdverseKit(
            lane="TEST",
            save_dir=tempfile.mkdtemp(),
            profile=profile,
        )

    def test_scalp_path_toxic_always_false(self):
        kit = self._kit(StrategyProfile.SCALP)
        toxic, why = kit.is_path_toxic_values(ADVERSE_FAST_MAE_BP - 1.0, -5.0)
        self.assertFalse(toxic)
        self.assertEqual(why, "")
        self.assertFalse(kit.path_toxic()[0])

    def test_inventory_mm_path_toxic_fires_on_mae(self):
        kit = self._kit(StrategyProfile.INVENTORY_MM)
        toxic, why = kit.is_path_toxic_values(-1.6, None)
        self.assertTrue(toxic)
        self.assertIn("adverse_fast_mae", why)

    def test_inventory_mm_path_toxic_fires_on_ae1s(self):
        kit = self._kit(StrategyProfile.INVENTORY_MM)
        toxic, why = kit.is_path_toxic_values(0.0, -1.2)
        self.assertTrue(toxic)
        self.assertIn("adverse_fast_ae1s", why)

    def test_trend_path_toxic_bypassed(self):
        kit = self._kit(StrategyProfile.TREND)
        toxic, _ = kit.is_path_toxic_values(-9.0, -9.0)
        self.assertFalse(toxic)

    def test_hard_stop_all_profiles(self):
        for profile in StrategyProfile:
            kit = self._kit(profile)
            ok, why = kit.is_hard_stop(HARD_STOP_BP)
            self.assertTrue(ok, profile)
            self.assertIn("hard_stop", why)
            self.assertFalse(kit.is_hard_stop(-3.9)[0])

    def test_scalp_hs_shield_blocks_minus4_early(self):
        kit = self._kit(StrategyProfile.SCALP)
        # Within 5s: -4 does not fire; -8 does.
        self.assertFalse(kit.is_hard_stop(-4.0, holding_time_sec=2.0)[0])
        self.assertFalse(kit.is_hard_stop(-7.9, holding_time_sec=2.0)[0])
        ok, why = kit.is_hard_stop(-8.0, holding_time_sec=2.0)
        self.assertTrue(ok)
        self.assertIn("hard_stop_shield", why)
        # After shield: -4 fires.
        ok2, why2 = kit.is_hard_stop(-4.0, holding_time_sec=5.01)
        self.assertTrue(ok2)
        self.assertIn("hard_stop (", why2)
        self.assertIn("hold=", why2)

    def test_inventory_mm_no_shield(self):
        kit = self._kit(StrategyProfile.INVENTORY_MM)
        self.assertEqual(kit.hs_shield_duration_sec, 0.0)
        self.assertTrue(kit.is_hard_stop(-4.0, holding_time_sec=0.5)[0])

    def test_hard_stop_execution_is_force(self):
        kit = self._kit(StrategyProfile.SCALP)
        self.assertEqual(
            kit.get_recommended_execution(is_hard_stop_triggered=True),
            "HIT_BID_FORCE",
        )
        self.assertEqual(kit.get_recommended_execution(), "HIT_BID")
        mm = self._kit(StrategyProfile.INVENTORY_MM)
        self.assertEqual(mm.get_recommended_execution(), "HIT_TOUCH")

    def test_entry_veto(self):
        kit = self._kit(StrategyProfile.SCALP)
        self.assertFalse(kit.should_veto_entry(None)[0])
        self.assertFalse(kit.should_veto_entry(ENTRY_ADVERSE_SCORE_MAX - 0.1)[0])
        ok, why = kit.should_veto_entry(ENTRY_ADVERSE_SCORE_MAX)
        self.assertTrue(ok)
        self.assertIn("ADVERSE_ENTRY_VETO", why)
        # static compat
        self.assertTrue(HonestAdverseKit.entry_veto_adverse_score(60.0)[0])


class TestMS2ExitRouting(unittest.TestCase):
    def test_eval_order_hard_stop_before_ev(self):
        from antigravity.quant_pipeline.run_dryrun_ms2_wobi_honest import (
            MS2WobiHonestDryRun,
        )

        # Lightweight stub: avoid full dryrun ctor network/files where possible.
        runner = MS2WobiHonestDryRun.__new__(MS2WobiHonestDryRun)
        runner.HARD_STOP_BP = -4.0
        runner.HS_SHIELD_DURATION_SEC = 5.0
        runner.HS_SHIELD_BP = -8.0
        runner.ae = HonestAdverseKit(
            lane="MS2_TEST",
            save_dir=tempfile.mkdtemp(),
            profile=StrategyProfile.SCALP,
            hard_stop_bp=-4.0,
            hs_shield_duration_sec=5.0,
            hs_shield_bp=-8.0,
        )
        runner.adverse_fast_cuts = 0
        runner.adverse_hard_stops = 0

        class _W:
            entry_price = 10_000_000.0
            position_side = "buy"

        class _T:
            entry_price = 10_000_000.0
            entry_ts = 1000.0

        runner.wobi3 = _W()
        runner.wobi3_trailing = _T()
        runner._live_long_ev = lambda m: True  # would hold if HS not first

        # HARD_STOP execution is intentionally disabled; never-green DYN_STOP wins.
        m = {"wobi": 0.5, "recent_ofi": 0.1, "best_bid": 10_000_000.0 * (1.0 - 5e-4)}
        do, tag, _px, why = MS2WobiHonestDryRun._eval_wobi3_dynamic_exit(
            runner, 10_000_000.0, [], [], m, 1010.0
        )
        self.assertTrue(do)
        self.assertEqual(tag, "DYN_STOP")
        self.assertIn("dyn_stop", why)
        self.assertEqual(runner.adverse_hard_stops, 0)
        self.assertEqual(runner.dyn_stop_cuts, 1)
        self.assertEqual(runner.adverse_fast_cuts, 0)

        # Within shield (hold=2s): -5bp does NOT hard-stop; EV_HOLD.
        runner.adverse_hard_stops = 0
        do_s, tag_s, _, _ = MS2WobiHonestDryRun._eval_wobi3_dynamic_exit(
            runner, 10_000_000.0, [], [], m, 1002.0
        )
        self.assertFalse(do_s)
        self.assertEqual(tag_s, "EV_HOLD")

        # After 5s, shallow-but-never-green also routes through DYN_STOP.
        runner.adverse_hard_stops = 0
        m2 = {"wobi": 0.5, "recent_ofi": 0.1, "best_bid": 10_000_000.0 * (1.0 - 1.6e-4)}
        do2, tag2, _, _ = MS2WobiHonestDryRun._eval_wobi3_dynamic_exit(
            runner, 10_000_000.0, [], [], m2, 1010.0
        )
        self.assertTrue(do2)
        self.assertEqual(tag2, "DYN_STOP")
        self.assertEqual(runner.dyn_stop_cuts, 2)
        self.assertEqual(runner.adverse_fast_cuts, 0)


class TestMM4Phase2HitTouch(unittest.TestCase):
    def test_flatten_hit_touch_includes_hard_stop(self):
        from antigravity.quant_pipeline.run_dryrun_wobimm4 import WOBIMM4DryRun

        runner = WOBIMM4DryRun.__new__(WOBIMM4DryRun)
        runner.ADVERSE_HIT_TOUCH = True
        self.assertTrue(runner._flatten_hit_touch("hard_stop (x)"))
        self.assertTrue(runner._flatten_hit_touch("adverse_cut (-1.8bp)"))
        self.assertTrue(runner._flatten_hit_touch("adverse_fast (mae)"))
        self.assertEqual(runner._hit_touch_force_src("hard_stop (x)"), "HIT_BID_FORCE")
        self.assertEqual(runner._hit_touch_force_src("adverse_fast (x)"), "HIT_TOUCH_FORCE")

    def test_mm4_honest_defaults(self):
        from antigravity.quant_pipeline.run_dryrun_wobimm4_honest import (
            WOBIMM4HonestDryRun,
        )

        # CSR-687: MM4 = pre-LIVE_PARITY board-imitation harvest baseline
        self.assertEqual(WOBIMM4HonestDryRun.FILL_MODEL, "BOARD_IMITATION")
        self.assertTrue(WOBIMM4HonestDryRun.INSTANT_HARVEST)
        self.assertFalse(bool(getattr(WOBIMM4HonestDryRun, "LIVE_PARITY", False)))
        self.assertFalse(hasattr(WOBIMM4HonestDryRun, "_ae_path_override"))


if __name__ == "__main__":
    unittest.main()
