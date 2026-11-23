#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""strict90: age>=MAX_HOLD forces cross before TP / PROT_RESTING_LOCK. WIRE=NO."""
from __future__ import annotations

import unittest

from antigravity.quant_pipeline.liveparity import CrossExitSlip
from antigravity.quant_pipeline.run_unified_dryrun_platform import (
    MAX_HOLD_S,
    Position,
    decide_strategy,
)


def _metrics() -> dict:
    return {
        "wobi": 0.0,
        "recent_ofi": 0.0,
        "z_score": 0.0,
        "micro_dev_bp": 0.0,
    }


def _flow() -> dict:
    return {
        "td_2s": 0.0,
        "td_5s": 0.0,
        "tr_2s": 0.0,
        "tb_2s": 0.0,
        "ta_2s": 0.0,
        "tb_200ms": 0.0,
        "ta_200ms": 0.0,
        "cancel_spread": 0.0,
    }


def _pos(*, entry: float, side: str = "BUY", entry_t: float = 0.0) -> Position:
    return Position(
        side=side,
        size=0.001,
        entry_price=entry,
        entry_time=entry_t,
        entry_tag="TEST_ENTRY",
        mfe_bp=0.0,
        mae_bp=0.0,
    )


class TestDecideStrategyMaxHold(unittest.TestCase):
    def test_age91_ret_plus2_is_max_hold_cross_not_tp(self) -> None:
        # mid 2bp above entry on BUY → ret≈+2
        entry = 10_000_000.0
        mid = entry * (1.0 + 2.0 / 1e4)
        bb, ba = mid - 50.0, mid + 50.0
        pos = _pos(entry=entry, entry_t=0.0)
        side, px, reason = decide_strategy(
            "MS1x2_PROT",
            pos,
            None,
            _metrics(),
            _flow(),
            bb,
            ba,
            mid,
            now=MAX_HOLD_S + 1.0,
        )
        self.assertIsNotNone(side)
        self.assertTrue(reason.startswith("MAX_HOLD_CROSS"), reason)
        self.assertFalse(reason.startswith("TP"), reason)
        # unfavorable touch for closing long
        self.assertEqual(side, "SELL")
        self.assertEqual(px, bb)

    def test_age30_ret_plus2_is_tp(self) -> None:
        entry = 10_000_000.0
        mid = entry * (1.0 + 2.0 / 1e4)
        bb, ba = mid - 50.0, mid + 50.0
        pos = _pos(entry=entry, entry_t=0.0)
        side, px, reason = decide_strategy(
            "MS1x2_PROT_MLB",
            pos,
            None,
            _metrics(),
            _flow(),
            bb,
            ba,
            mid,
            now=30.0,
        )
        self.assertTrue(reason.startswith("TP"), reason)
        self.assertEqual(side, "SELL")
        self.assertEqual(px, ba)

    def test_age91_ret_minus1_is_max_hold_cross(self) -> None:
        entry = 10_000_000.0
        mid = entry * (1.0 - 1.0 / 1e4)
        bb, ba = mid - 50.0, mid + 50.0
        pos = _pos(entry=entry, entry_t=0.0)
        _side, _px, reason = decide_strategy(
            "VR1_PROT",
            pos,
            None,
            _metrics(),
            _flow(),
            bb,
            ba,
            mid,
            now=MAX_HOLD_S + 1.0,
        )
        self.assertTrue(reason.startswith("MAX_HOLD_CROSS"), reason)

    def test_prot_warned_age91_not_resting_lock(self) -> None:
        entry = 10_000_000.0
        mid = entry  # flat
        bb, ba = mid - 50.0, mid + 50.0
        pos = _pos(entry=entry, entry_t=0.0)
        pos.adverse_warned = True
        pos.adverse_warn_t = 1.0
        _side, _px, reason = decide_strategy(
            "MS1x2_PROT",
            pos,
            None,
            _metrics(),
            _flow(),
            bb,
            ba,
            mid,
            now=MAX_HOLD_S + 1.0,
        )
        self.assertTrue(reason.startswith("MAX_HOLD_CROSS"), reason)
        self.assertNotEqual(reason, "PROT_RESTING_LOCK")

    def test_cross_slip_max_hold_is_minus_1_5(self) -> None:
        slip = CrossExitSlip()
        self.assertEqual(slip.slip_bp("MAX_HOLD_CROSS (ret=+2.00bp age=91.0s)"), -1.5)
        self.assertEqual(slip.family("MAX_HOLD_CROSS (ret=+2.00bp age=91.0s)"), "DEFAULT_CROSS")
        self.assertEqual(slip.slip_bp("PROT_CAP_EXIT (ret=-3.6)"), -1.5)
        self.assertEqual(slip.family("PROT_CAP_EXIT (ret=-3.6)"), "PROT")


if __name__ == "__main__":
    unittest.main()
