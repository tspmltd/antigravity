# -*- coding: utf-8 -*-
"""Tests for event-fired features + extended horizons (no ledger writes)."""
from __future__ import annotations

import unittest

import numpy as np

from scripts.research.tape_feature_lab.features import compute_all_features, list_plugins
from scripts.research.tape_feature_lab.features._util import apply_event_cooldown
from scripts.research.tape_feature_lab.features.book_sweep import compute_book_sweep
from scripts.research.tape_feature_lab.features.breakout_flow import compute_breakout_flow
from scripts.research.tape_feature_lab.features.flow_burst import compute_flow_burst
from scripts.research.tape_feature_lab.features.regime_flow import compute_regime_flow
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.schema import assert_no_leak_feature_name
from scripts.research.tape_feature_lab.stage1_ic import (
    HORIZONS_S,
    _horizon_steps,
    evaluate_feature_horizon,
    forward_ret_bp,
)


def _synth(
    n: int = 5000,
    seed: int = 42,
    *,
    burst_at: int | None = None,
    breakout: bool = False,
) -> TapeChunk:
    rng = np.random.default_rng(seed)
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = 10_000_000.0 + np.cumsum(rng.normal(0, 20, size=n))
    if breakout and n > 400:
        mid[350:] = mid[349] + 5000.0 + np.arange(n - 350) * 2.0
    buy_q = np.abs(rng.normal(0.005, 0.002, size=n))
    sell_q = np.abs(rng.normal(0.005, 0.002, size=n))
    buy_n = rng.integers(0, 2, size=n).astype(np.float64)
    sell_n = rng.integers(0, 2, size=n).astype(np.float64)
    if burst_at is not None and 0 <= burst_at < n - 20:
        # one-sided print burst
        buy_q[burst_at : burst_at + 15] = 0.5
        buy_n[burst_at : burst_at + 15] = 20.0
        sell_q[burst_at : burst_at + 15] = 0.001
        sell_n[burst_at : burst_at + 15] = 0.0
        mid[burst_at : burst_at + 15] = mid[burst_at - 1] + np.arange(15) * 200.0
    spread = np.full(n, 1.2)
    skew = rng.normal(0, 0.3, size=n)
    if burst_at is not None and 0 <= burst_at < n - 20:
        skew[burst_at : burst_at + 15] = 1.0
    return TapeChunk(
        wall_ms=wall,
        mid=mid.astype(np.float64),
        bb=mid - 50,
        ba=mid + 50,
        bb_sz=np.full(n, 0.01),
        ba_sz=np.full(n, 0.01),
        spread_bp=spread,
        micro_skew_bp=skew,
        bid_depth5=np.full(n, 0.05),
        ask_depth5=np.full(n, 0.05),
        print_buy_qty=buy_q,
        print_sell_qty=sell_q,
        print_buy_n=buy_n,
        print_sell_n=sell_n,
        path="synth",
        n=n,
    )


class TestEventFeatures(unittest.TestCase):
    def test_plugins_include_four_families(self) -> None:
        names = list_plugins()
        for p in ("flow_burst", "breakout_flow", "regime_flow", "book_sweep"):
            self.assertIn(p, names)

    def test_new_feature_names_leak_free_and_idle_zero(self) -> None:
        chunk = _synth(2000)
        feats = compute_all_features(chunk)
        keys = [
            k
            for k in feats
            if k.startswith(
                ("flow_burst_", "breakout_flow_", "regime_flow_", "book_sweep_")
            )
        ]
        self.assertGreaterEqual(len(keys), 4)
        for k in keys:
            assert_no_leak_feature_name(k)
            arr = feats[k]
            self.assertEqual(arr.shape[0], chunk.n)
            # mostly idle zeros
            self.assertGreaterEqual(float(np.mean(arr == 0.0)), 0.5)

    def test_cooldown_suppresses_repeats(self) -> None:
        n = 250
        raw = np.zeros(n)
        raw[10] = 1.0
        raw[12] = 2.0  # +0.4s — inside 30s cooldown
        raw[200] = 3.0  # +38s — after 30s cooldown
        wall = 1_700_000_000_000 + np.arange(n) * 200
        out = apply_event_cooldown(raw, wall, cooldown_s=30.0)
        self.assertEqual(out[10], 1.0)
        self.assertEqual(out[12], 0.0)
        self.assertEqual(out[200], 3.0)

    def test_flow_burst_fires_on_synthetic_burst(self) -> None:
        chunk = _synth(2500, burst_at=1800)
        out = compute_flow_burst(chunk)
        fired = sum(int(np.count_nonzero(v)) for v in out.values())
        self.assertGreater(fired, 0)

    def test_breakout_flow_causal_no_lookahead_keys(self) -> None:
        chunk = _synth(2000, breakout=True)
        out = compute_breakout_flow(chunk)
        for k, v in out.items():
            assert_no_leak_feature_name(k)
            # values only depend on past: first 300 ticks of 60s range must be 0
            self.assertTrue(np.all(v[:300] == 0.0))

    def test_regime_flow_idle_when_wide_spread(self) -> None:
        chunk = _synth(2000)
        chunk.spread_bp[:] = 5.0  # above 2.0 gate
        out = compute_regime_flow(chunk)
        for v in out.values():
            self.assertEqual(int(np.count_nonzero(v)), 0)

    def test_book_sweep_returns_series(self) -> None:
        chunk = _synth(2000, burst_at=1600)
        # force pierce + depth drop
        i = 1600
        chunk.ba[i - 1] = chunk.mid[i - 1] + 10
        chunk.mid[i : i + 10] = chunk.ba[i - 1] + 50
        chunk.ask_depth5[i : i + 10] = 0.01
        chunk.ask_depth5[i - 1] = 0.2
        chunk.micro_skew_bp[i : i + 10] = 1.0
        out = compute_book_sweep(chunk)
        self.assertIn("book_sweep_3s", out)
        self.assertEqual(out["book_sweep_3s"].shape[0], chunk.n)

    def test_horizons_include_600_900(self) -> None:
        self.assertEqual(HORIZONS_S[-3:], (600, 900, 1200))
        self.assertEqual(_horizon_steps(600), 3000)
        self.assertEqual(_horizon_steps(900), 4500)

    def test_forward_ret_600s_length(self) -> None:
        mid = np.linspace(100.0, 101.0, 5000)
        fwd = forward_ret_bp(mid, _horizon_steps(600))
        self.assertEqual(fwd.shape[0], 5000)
        # last 3000 bars cannot have complete 600s forward
        self.assertTrue(np.all(np.isnan(fwd[-3000:])))
        self.assertTrue(np.isfinite(fwd[0]))

    def test_long_horizon_gate_still_strict(self) -> None:
        n = 100
        feat = np.ones(n)
        mid = 1000.0 + np.arange(n, dtype=np.float64)
        wall = np.arange(n, dtype=np.int64) * 200
        ev = evaluate_feature_horizon(feat, mid, wall, horizon_s=900)
        self.assertFalse(ev["OOS_pass"])
        self.assertLess(ev["OOS"]["N"] or 0, 30)


if __name__ == "__main__":
    unittest.main()
