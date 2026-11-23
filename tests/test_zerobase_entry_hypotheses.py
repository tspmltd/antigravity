#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Smoke tests for zero-base entry simulators. WIRE=NO."""
import unittest

import numpy as np

from scripts.research.eval_zerobase_entry_hypotheses_offline import (
    FORBIDDEN_PREFIXES,
    _trend_signal_at,
    metrics,
    simulate_h1_deep_maker,
    Trade,
)


class TestZeroBase(unittest.TestCase):
    def test_forbidden_prefixes(self):
        self.assertIn("fwd_", FORBIDDEN_PREFIXES)
        self.assertIn("label_", FORBIDDEN_PREFIXES)

    def test_h1_fills_on_dip(self):
        # mid drops 5bp then reverts — deep -2.5 should fill and TP
        n = 40
        mid = np.full(n, 10_000_000.0)
        for i in range(5, 12):
            mid[i] = 10_000_000.0 * (1.0 - 0.0005)  # -5bp
        for i in range(12, n):
            mid[i] = 10_000_000.0 * (1.0 + 0.00005)
        bb = mid * (1.0 - 0.00008)
        ba = mid * (1.0 + 0.00008)
        t = np.arange(n, dtype=float) * 3.0
        trades = simulate_h1_deep_maker(
            mid, bb, ba, t, depth_bp=2.5, tp_bp=1.5, stop_bp=-5.0,
            max_hold_sec=60.0, cooldown_sec=1.0, i0=0, i1=n,
        )
        self.assertGreaterEqual(len(trades), 1)
        self.assertTrue(any(t.side == 1 for t in trades))

    def test_trend_signal_thresholds(self):
        mid = np.linspace(10_000_000.0, 10_000_000.0 + 800.0, 25)
        d, s, _r = _trend_signal_at(mid, 24, lookback=20, thr_jpy=400.0)
        self.assertEqual(d, "up")
        self.assertGreater(s, 0.0)

    def test_metrics_dd(self):
        ts = [
            Trade("x", 1, 0, 1, 1.0, 1.0, 2.0, "TP", {}),
            Trade("x", 1, 0, 1, 1.0, 1.0, -5.0, "SL", {}),
            Trade("x", 1, 0, 1, 1.0, 1.0, 1.0, "TP", {}),
        ]
        m = metrics(ts)
        self.assertEqual(m["n"], 3)
        self.assertLess(m["max_dd_bp"], 0.0)


if __name__ == "__main__":
    unittest.main()
