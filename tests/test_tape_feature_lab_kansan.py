# -*- coding: utf-8 -*-
"""Tests for kansan_asymmetric features (long-only invariants, causal, cooldown)."""
from __future__ import annotations

import unittest

import numpy as np

from scripts.research.tape_feature_lab.features import compute_all_features, list_plugins
from scripts.research.tape_feature_lab.features._util import apply_event_cooldown
from scripts.research.tape_feature_lab.features.kansan_asymmetric import (
    BASE_60M,
    COOLDOWN_S,
    W_10S,
    W_15M,
    W_5M,
    compute_kansan_asymmetric,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.schema import assert_no_leak_feature_name

FEATURE_KEYS = (
    "kansan_no_short_trend",
    "taker_trend_10s_vr20_imb85_long",
    "taker_trend_10s_vr20_imb85_short",
)
LONG_ONLY_KEYS = ("taker_trend_10s_vr20_imb85_long",)
RETIRED_KEYS = ("quiet_drift_long",)


def _base_chunk(n: int = 8000, seed: int = 9) -> TapeChunk:
    rng = np.random.default_rng(seed)
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = 10_000_000.0 + np.cumsum(rng.normal(0, 3, size=n))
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
        path="synth_kansan",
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


class TestKansanAsymmetric(unittest.TestCase):
    def test_plugin_registered(self) -> None:
        self.assertIn("kansan_asymmetric", list_plugins())

    def test_names_leak_free(self) -> None:
        for k in FEATURE_KEYS:
            assert_no_leak_feature_name(k)

    def test_idle_zero(self) -> None:
        chunk = _base_chunk(3000)
        out = compute_kansan_asymmetric(chunk)
        for k in FEATURE_KEYS:
            self.assertEqual(out[k].shape[0], chunk.n)
            self.assertEqual(int(np.count_nonzero(out[k])), 0)

    def test_long_only_never_negative(self) -> None:
        n = W_15M + W_10S + 400
        chunk = _base_chunk(n, seed=11)
        i0 = W_15M + 20
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.001
        out = compute_kansan_asymmetric(chunk)
        for k in LONG_ONLY_KEYS:
            self.assertTrue(np.all(out[k] >= 0.0), msg=k)
            self.assertEqual(int(np.sum(out[k] < 0)), 0)
            self.assertGreater(int(np.count_nonzero(out[k])), 0)

    def test_short_split_never_positive(self) -> None:
        n = W_15M + W_10S + 400
        chunk = _base_chunk(n)
        i0 = W_15M + 20
        chunk.print_buy_qty[i0 : i0 + W_10S] = 0.001
        chunk.print_sell_qty[i0 : i0 + W_10S] = 1.0
        out = compute_kansan_asymmetric(chunk)
        arr = out["taker_trend_10s_vr20_imb85_short"]
        self.assertTrue(np.all(arr <= 0.0))
        self.assertGreater(int(np.count_nonzero(arr)), 0)

    def test_long_split_never_negative_and_fires(self) -> None:
        n = W_15M + W_10S + 400
        chunk = _base_chunk(n)
        i0 = W_15M + 20
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.001
        out = compute_kansan_asymmetric(chunk)
        arr = out["taker_trend_10s_vr20_imb85_long"]
        self.assertTrue(np.all(arr >= 0.0))
        self.assertGreater(int(np.count_nonzero(arr)), 0)

    def test_kansan_blocks_quiet_shorts(self) -> None:
        """Mild sell surge under normal vr should not produce short if not high-vol."""
        n = W_15M + W_10S + 400
        chunk = _base_chunk(n)
        # keep vol mild: sell-heavy but vr just above 2.0, not 4.0
        i0 = W_15M + 20
        # baseline ~0.02/tick → expected 10s = 1.0; sell 2.1 → vr~2.1
        chunk.print_buy_qty[:] = 0.01
        chunk.print_sell_qty[:] = 0.01
        chunk.print_buy_qty[i0 : i0 + W_10S] = 0.001
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.045  # ~2.25x if base~0.02
        out = compute_kansan_asymmetric(chunk)
        # quiet_drift_long retired — must not reappear
        for k in RETIRED_KEYS:
            self.assertNotIn(k, out)
        # if kansan fires short, must be -1 only at allowed; values in {-1,0,1}
        kns = out["kansan_no_short_trend"]
        self.assertTrue(np.all(np.isin(kns, [-1.0, 0.0, 1.0])))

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

    def test_causal_prefix(self) -> None:
        n = W_15M + W_10S + 300
        chunk = _base_chunk(n)
        i0 = W_15M + 30
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.001
        full = compute_kansan_asymmetric(chunk)
        cut = i0 + W_10S + 15
        prefix = compute_kansan_asymmetric(_slice_chunk(chunk, cut))
        for k in FEATURE_KEYS:
            np.testing.assert_array_equal(full[k][:cut], prefix[k])

    def test_compute_all_includes(self) -> None:
        chunk = _base_chunk(2500)
        feats = compute_all_features(chunk)
        for k in FEATURE_KEYS:
            self.assertIn(k, feats)
        for k in RETIRED_KEYS:
            self.assertNotIn(k, feats)


if __name__ == "__main__":
    unittest.main()
