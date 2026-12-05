# -*- coding: utf-8 -*-
"""Tests for proverb_setups features (causal, idle=0, cooldown>=60s)."""
from __future__ import annotations

import unittest

import numpy as np

from scripts.research.tape_feature_lab.features import compute_all_features, list_plugins
from scripts.research.tape_feature_lab.features._util import apply_event_cooldown
from scripts.research.tape_feature_lab.features.proverb_setups import (
    BASE_15M,
    COOLDOWN_S,
    W_10S,
    W_180S,
    W_30M,
    W_30S,
    W_5M,
    W_60S,
    compute_proverb_setups,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.schema import assert_no_leak_feature_name

FEATURE_KEYS = (
    "squeeze_breakout_5m",
    "squeeze_breakout_15m",
    "er_filtered_flow_long",
    "er_filtered_flow_sym",
    "high_base_reaccel_long",
    "overheat_stall_rev",
    "overheat_stall_rev_short",
)
LONG_ONLY = ("er_filtered_flow_long", "high_base_reaccel_long")
SHORT_ONLY = ("overheat_stall_rev_short",)


def _base_chunk(n: int = 12000, seed: int = 5) -> TapeChunk:
    rng = np.random.default_rng(seed)
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = 10_000_000.0 + np.cumsum(rng.normal(0, 2, size=n))
    return TapeChunk(
        wall_ms=wall,
        mid=mid.astype(np.float64),
        bb=mid - 50,
        ba=mid + 50,
        bb_sz=np.full(n, 0.01),
        ba_sz=np.full(n, 0.01),
        spread_bp=np.full(n, 1.0),
        micro_skew_bp=np.zeros(n),
        bid_depth5=np.full(n, 0.05),
        ask_depth5=np.full(n, 0.05),
        print_buy_qty=np.full(n, 0.01),
        print_sell_qty=np.full(n, 0.01),
        print_buy_n=np.ones(n),
        print_sell_n=np.ones(n),
        path="synth_proverb",
        n=n,
    )


def _slice_chunk(chunk: TapeChunk, n: int) -> TapeChunk:
    return TapeChunk(
        wall_ms=chunk.wall_ms[:n].copy(),
        mid=chunk.mid[:n].copy(),
        bb=chunk.bb[:n].copy(),
        ba=chunk.ba[:n].copy(),
        bb_sz=chunk.bb_sz[:n].copy(),
        ba_sz=chunk.ba_sz[:n].copy(),
        spread_bp=chunk.spread_bp[:n].copy(),
        micro_skew_bp=chunk.micro_skew_bp[:n].copy(),
        bid_depth5=chunk.bid_depth5[:n].copy(),
        ask_depth5=chunk.ask_depth5[:n].copy(),
        print_buy_qty=chunk.print_buy_qty[:n].copy(),
        print_sell_qty=chunk.print_sell_qty[:n].copy(),
        print_buy_n=chunk.print_buy_n[:n].copy(),
        print_sell_n=chunk.print_sell_n[:n].copy(),
        path=chunk.path,
        n=n,
    )


class TestProverbSetups(unittest.TestCase):
    def test_plugin_registered(self) -> None:
        self.assertIn("proverb_setups", list_plugins())

    def test_names_leak_free(self) -> None:
        for k in FEATURE_KEYS:
            assert_no_leak_feature_name(k)

    def test_idle_zero(self) -> None:
        chunk = _base_chunk(4000)
        out = compute_proverb_setups(chunk)
        for k in FEATURE_KEYS:
            self.assertEqual(out[k].shape[0], chunk.n)
            self.assertEqual(int(np.count_nonzero(out[k])), 0)

    def test_cooldown_ge_60(self) -> None:
        self.assertGreaterEqual(COOLDOWN_S, 60.0)
        raw = np.zeros(400)
        raw[10] = 1.0
        raw[50] = 1.0
        raw[320] = 1.0
        wall = 1_700_000_000_000 + np.arange(400) * 200
        out = apply_event_cooldown(raw, wall, COOLDOWN_S)
        self.assertEqual(out[10], 1.0)
        self.assertEqual(out[50], 0.0)
        self.assertEqual(out[320], 1.0)

    def test_er_filtered_flow_fires(self) -> None:
        n = BASE_15M + W_180S + 400
        chunk = _base_chunk(n)
        # strong directional mid path for ER through the buy window
        i0 = BASE_15M + W_180S + 20
        ramp0 = i0 - W_60S
        end = i0 + W_10S
        chunk.mid[ramp0:end] = chunk.mid[ramp0] + np.linspace(0, 10000, end - ramp0)
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        chunk.spread_bp[:] = 1.0
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.01
        out = compute_proverb_setups(chunk)
        self.assertGreater(int(np.count_nonzero(out["er_filtered_flow_sym"])), 0)
        self.assertGreater(int(np.count_nonzero(out["er_filtered_flow_long"])), 0)
        self.assertTrue(np.all(out["er_filtered_flow_long"] >= 0.0))
        nz = np.flatnonzero(out["er_filtered_flow_long"])
        self.assertTrue(np.all(out["er_filtered_flow_long"][nz] > 0))

    def test_high_base_reaccel_long_only(self) -> None:
        n = BASE_15M + W_5M + W_60S + 400
        chunk = _base_chunk(n)
        i_rise = BASE_15M + W_5M + 10
        # +8bp rise over 5m ending near i_rise
        base = float(chunk.mid[i_rise - W_5M])
        chunk.mid[i_rise - W_5M : i_rise] = base * (
            1.0 + np.linspace(0, 0.0008, W_5M)
        )
        # shallow hold through signal (keep flat so pull stays <= 3bp)
        hold0 = i_rise
        chunk.mid[hold0:] = chunk.mid[hold0 - 1]
        j0 = hold0 + W_60S
        chunk.print_buy_qty[j0 : j0 + W_10S] = 1.0
        chunk.print_sell_qty[j0 : j0 + W_10S] = 0.01
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_proverb_setups(chunk)
        arr = out["high_base_reaccel_long"]
        self.assertTrue(np.all(arr >= 0.0))
        self.assertGreater(int(np.count_nonzero(arr)), 0)

    def test_squeeze_breakout_shape(self) -> None:
        # large enough for 30m reference + 5m squeeze
        n = W_30M + W_5M + 800
        chunk = _base_chunk(n, seed=7)
        # early: wide range via noise already present; late: flatten then break up
        flat0 = W_30M + 50
        flat1 = flat0 + W_5M
        px = float(chunk.mid[flat0])
        chunk.mid[flat0:flat1] = px + np.linspace(0, 20, flat1 - flat0)  # tiny range
        # breakout tick
        br = flat1 + 5
        chunk.mid[br:] = px + 5000.0
        chunk.print_buy_qty[br : br + W_10S] = 1.0
        chunk.print_sell_qty[br : br + W_10S] = 0.01
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_proverb_setups(chunk)
        self.assertEqual(out["squeeze_breakout_5m"].shape[0], n)
        self.assertEqual(out["squeeze_breakout_15m"].shape[0], n)
        # may or may not fire depending on ref; at least finite zeros/nonzeros
        self.assertTrue(np.all(np.isfinite(out["squeeze_breakout_5m"])))

    def test_overheat_stall_rev_fires(self) -> None:
        n = BASE_15M + W_5M + W_30S + 500
        chunk = _base_chunk(n)
        i0 = BASE_15M + W_5M + 20
        base = float(chunk.mid[i0 - W_5M])
        # +25bp run then flat stall (keep flat so ret30≈0)
        chunk.mid[i0 - W_5M : i0] = base * (1.0 + np.linspace(0, 0.0025, W_5M))
        chunk.mid[i0:] = chunk.mid[i0 - 1]
        # elevated baseline volume then dry + sell dominance
        chunk.print_buy_qty[:] = 0.05
        chunk.print_sell_qty[:] = 0.05
        j0 = i0 + W_30S
        chunk.print_buy_qty[j0 : j0 + W_10S] = 0.001
        chunk.print_sell_qty[j0 : j0 + W_10S] = 0.02
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_proverb_setups(chunk)
        arr = out["overheat_stall_rev"]
        self.assertTrue(np.all(np.isin(arr, [-1.0, 0.0, 1.0])))
        # expect short reverse fire
        self.assertGreater(int(np.count_nonzero(arr < 0)), 0)
        short = out["overheat_stall_rev_short"]
        self.assertTrue(np.all(short <= 0.0))
        self.assertTrue(np.all(np.isin(short, [-1.0, 0.0])))
        self.assertGreater(int(np.count_nonzero(short < 0)), 0)

    def test_overheat_stall_rev_short_never_long(self) -> None:
        n = BASE_15M + W_5M + W_30S + 500
        chunk = _base_chunk(n)
        i0 = BASE_15M + W_5M + 20
        base = float(chunk.mid[i0 - W_5M])
        # down-move then stall → long reverse candidate on symmetric feature
        chunk.mid[i0 - W_5M : i0] = base * (1.0 - np.linspace(0, 0.0025, W_5M))
        chunk.mid[i0:] = chunk.mid[i0 - 1]
        chunk.print_buy_qty[:] = 0.05
        chunk.print_sell_qty[:] = 0.05
        j0 = i0 + W_30S
        chunk.print_buy_qty[j0 : j0 + W_10S] = 0.02
        chunk.print_sell_qty[j0 : j0 + W_10S] = 0.001
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_proverb_setups(chunk)
        sym = out["overheat_stall_rev"]
        short = out["overheat_stall_rev_short"]
        self.assertTrue(np.all(short <= 0.0))
        self.assertEqual(int(np.count_nonzero(short > 0)), 0)
        # if symmetric fires long, short-only stays 0 there
        long_idx = np.flatnonzero(sym > 0)
        if long_idx.size:
            self.assertTrue(np.all(short[long_idx] == 0.0))

    def test_causal_prefix(self) -> None:
        n = BASE_15M + W_60S + 300
        chunk = _base_chunk(n)
        i0 = BASE_15M + W_60S + 30
        chunk.mid[i0 - W_60S : i0] = chunk.mid[i0 - W_60S] + np.linspace(
            0, 6000, W_60S
        )
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.01
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        full = compute_proverb_setups(chunk)
        cut = i0 + W_10S + 20
        prefix = compute_proverb_setups(_slice_chunk(chunk, cut))
        for k in FEATURE_KEYS:
            np.testing.assert_array_equal(full[k][:cut], prefix[k])

    def test_compute_all_includes(self) -> None:
        chunk = _base_chunk(3500)
        feats = compute_all_features(chunk)
        for k in FEATURE_KEYS:
            self.assertIn(k, feats)

    def test_long_only_keys_non_negative(self) -> None:
        chunk = _base_chunk(5000)
        # inject both buy and sell bursts
        i0 = BASE_15M + 100
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.01
        j0 = i0 + 400
        chunk.print_buy_qty[j0 : j0 + W_10S] = 0.01
        chunk.print_sell_qty[j0 : j0 + W_10S] = 1.0
        out = compute_proverb_setups(chunk)
        for k in LONG_ONLY:
            self.assertTrue(np.all(out[k] >= 0.0), msg=k)
        for k in SHORT_ONLY:
            self.assertTrue(np.all(out[k] <= 0.0), msg=k)


if __name__ == "__main__":
    unittest.main()
