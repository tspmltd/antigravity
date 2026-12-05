# -*- coding: utf-8 -*-
"""Tests for proverb_v4 features + 1200s horizon."""
from __future__ import annotations

import unittest

import numpy as np

from scripts.research.tape_feature_lab.features import compute_all_features, list_plugins
from scripts.research.tape_feature_lab.features._util import apply_event_cooldown
from scripts.research.tape_feature_lab.features.proverb_v4 import (
    COOLDOWN_S,
    W_10M,
    W_10S,
    W_1M,
    W_30M,
    W_30S,
    W_5M,
    W_60S,
    compute_proverb_v4,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.schema import assert_no_leak_feature_name
from scripts.research.tape_feature_lab.stage1_ic import (
    HORIZONS_S,
    _horizon_steps,
    forward_ret_bp,
)

FEATURE_KEYS = (
    "overheat_stall_rev_10m",
    "book_absorb_rev",
    "multi_tf_trend_agree",
)


def _base_chunk(n: int = 15000, seed: int = 7) -> TapeChunk:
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
        path="synth_v4",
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


class TestProverbV4(unittest.TestCase):
    def test_plugin_registered(self) -> None:
        self.assertIn("proverb_v4", list_plugins())

    def test_names_leak_free(self) -> None:
        for k in FEATURE_KEYS:
            assert_no_leak_feature_name(k)

    def test_horizons_include_1200(self) -> None:
        self.assertIn(1200, HORIZONS_S)
        self.assertEqual(HORIZONS_S[-1], 1200)
        steps = _horizon_steps(1200)
        self.assertEqual(steps, 6000)  # 1200 / 0.2
        mid = np.linspace(100.0, 101.0, 7000)
        fwd = forward_ret_bp(mid, steps)
        self.assertTrue(np.all(np.isnan(fwd[-steps:])))
        self.assertTrue(np.any(np.isfinite(fwd[:-steps])))

    def test_idle_zero(self) -> None:
        chunk = _base_chunk(5000)
        out = compute_proverb_v4(chunk)
        for k in FEATURE_KEYS:
            self.assertEqual(out[k].shape[0], chunk.n)
            self.assertEqual(int(np.count_nonzero(out[k])), 0)

    def test_cooldown_ge_60(self) -> None:
        self.assertGreaterEqual(COOLDOWN_S, 60.0)
        raw = np.zeros(400)
        raw[10] = 1.0
        raw[50] = -1.0
        raw[320] = 1.0
        wall = 1_700_000_000_000 + np.arange(400) * 200
        out = apply_event_cooldown(raw, wall, COOLDOWN_S)
        self.assertEqual(out[10], 1.0)
        self.assertEqual(out[50], 0.0)
        self.assertEqual(out[320], 1.0)

    def test_overheat_15_25bp_retired(self) -> None:
        chunk = _base_chunk(2000)
        out = compute_proverb_v4(chunk)
        self.assertNotIn("overheat_stall_rev_15bp", out)
        self.assertNotIn("overheat_stall_rev_25bp", out)

    def test_overheat_10m_fires(self) -> None:
        n = W_10M + W_5M + W_30S + 400
        chunk = _base_chunk(n)
        i0 = W_10M + W_5M + 20
        base = float(chunk.mid[i0 - W_5M])
        chunk.mid[i0 - W_5M : i0] = base * (1.0 + np.linspace(0, 0.0025, W_5M))
        chunk.mid[i0:] = chunk.mid[i0 - 1]
        chunk.print_buy_qty[:] = 0.05
        chunk.print_sell_qty[:] = 0.05
        j0 = i0 + W_30S
        chunk.print_buy_qty[j0 : j0 + W_10S] = 0.001
        chunk.print_sell_qty[j0 : j0 + W_10S] = 0.02
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_proverb_v4(chunk)
        self.assertGreater(int(np.count_nonzero(out["overheat_stall_rev_10m"] < 0)), 0)
        self.assertTrue(np.all(np.isin(out["overheat_stall_rev_10m"], [-1.0, 0.0, 1.0])))

    def test_multi_tf_fire(self) -> None:
        n = W_30M + W_5M + 500
        chunk = _base_chunk(n)
        i0 = W_30M + W_5M + 30
        rng = np.random.default_rng(0)
        base = float(chunk.mid[0])
        chunk.mid[:] = base + np.cumsum(rng.normal(0, 0.5, size=n))
        surge = np.cumsum(rng.normal(0, 40.0, size=W_60S))
        drift = np.linspace(0, 8000, W_5M + W_60S)
        chunk.mid[i0 - W_5M : i0] = chunk.mid[i0 - W_5M] + drift[:W_5M]
        chunk.mid[i0 : i0 + W_60S] = chunk.mid[i0 - 1] + surge + (
            drift[W_5M:] - drift[W_5M - 1]
        )
        chunk.mid[i0 + W_60S :] = chunk.mid[i0 + W_60S - 1]
        chunk.spread_bp[:] = 1.0
        chunk.print_buy_qty[i0 : i0 + W_60S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_60S] = 0.01
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_proverb_v4(chunk)
        self.assertNotIn("session_surge_flow", out)
        self.assertGreater(int(np.count_nonzero(out["multi_tf_trend_agree"] > 0)), 0)

    def test_book_absorb_rev_fires(self) -> None:
        n = W_5M + W_30S + 400
        chunk = _base_chunk(n)
        i0 = W_5M + W_30S + 20
        chunk.bid_depth5[: i0 - W_30S] = 0.05
        chunk.bid_depth5[i0 - W_30S : i0 + 1] = 0.05 * 1.5  # +50%
        chunk.ask_depth5[:] = 0.05
        chunk.mid[:] = 10_000_000.0  # held
        chunk.print_buy_qty[:] = 0.01
        chunk.print_sell_qty[:] = 0.01
        # sell attack over last 30s
        chunk.print_sell_qty[i0 - W_30S : i0] = 0.2
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_proverb_v4(chunk)
        self.assertGreater(int(np.count_nonzero(out["book_absorb_rev"] > 0)), 0)

    def test_causal_prefix(self) -> None:
        n = W_30M + W_5M + 800
        chunk = _base_chunk(n)
        i0 = W_30M + W_5M + 40
        chunk.mid[i0 - W_5M : i0 + W_60S] = chunk.mid[i0 - W_5M] + np.linspace(
            0, 12000, W_5M + W_60S
        )
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.01
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        full = compute_proverb_v4(chunk)
        cut = i0 + W_10S + 50
        prefix = compute_proverb_v4(_slice_chunk(chunk, cut))
        for k in FEATURE_KEYS:
            np.testing.assert_array_equal(full[k][:cut], prefix[k])

    def test_compute_all_includes(self) -> None:
        chunk = _base_chunk(4000)
        feats = compute_all_features(chunk)
        for k in FEATURE_KEYS:
            self.assertIn(k, feats)


if __name__ == "__main__":
    unittest.main()
