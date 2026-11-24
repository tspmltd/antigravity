# -*- coding: utf-8 -*-
"""Tests for trend_pullback_v2 features (causal, idle=0, cooldown>=60s)."""
from __future__ import annotations

import unittest

import numpy as np

from scripts.research.tape_feature_lab.features import compute_all_features, list_plugins
from scripts.research.tape_feature_lab.features._util import apply_event_cooldown
from scripts.research.tape_feature_lab.features.trend_pullback_v2 import (
    BASE_15M,
    COOLDOWN_S,
    W_10S,
    compute_trend_pullback_v2,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.schema import assert_no_leak_feature_name

FEATURE_KEYS = (
    "taker_trend_10s_vr25_imb80",
    "taker_trend_15s_vr25_imb80",
    "taker_trend_10s_vr20_imb85",
    "surge_pullback_10s",
    "surge_pullback_20s",
    "flow_accel_10s",
    "spread_heal_flow_10s",
)


def _base_chunk(n: int = 6000, seed: int = 3) -> TapeChunk:
    rng = np.random.default_rng(seed)
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = 10_000_000.0 + np.cumsum(rng.normal(0, 5, size=n))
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
        path="synth_v2",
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


class TestTrendPullbackV2(unittest.TestCase):
    def test_plugin_registered(self) -> None:
        self.assertIn("trend_pullback_v2", list_plugins())

    def test_feature_names_leak_free(self) -> None:
        for k in FEATURE_KEYS:
            assert_no_leak_feature_name(k)

    def test_idle_zero_when_quiet(self) -> None:
        chunk = _base_chunk(2500)
        out = compute_trend_pullback_v2(chunk)
        for k in FEATURE_KEYS:
            self.assertIn(k, out)
            self.assertEqual(out[k].shape[0], chunk.n)
            self.assertEqual(int(np.count_nonzero(out[k])), 0)

    def test_cooldown_ge_60s(self) -> None:
        self.assertGreaterEqual(COOLDOWN_S, 60.0)
        n = 400
        raw = np.zeros(n)
        raw[10] = 1.0
        raw[50] = 2.0
        raw[320] = 3.0
        wall = 1_700_000_000_000 + np.arange(n) * 200
        out = apply_event_cooldown(raw, wall, cooldown_s=COOLDOWN_S)
        self.assertEqual(out[10], 1.0)
        self.assertEqual(out[50], 0.0)
        self.assertEqual(out[320], 3.0)

    def test_relaxed_taker_fires(self) -> None:
        n = BASE_15M + W_10S + 400
        chunk = _base_chunk(n)
        i0 = BASE_15M + 20
        chunk.print_buy_qty[i0 : i0 + W_10S] = 0.8
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.001
        out = compute_trend_pullback_v2(chunk)
        self.assertGreater(int(np.count_nonzero(out["taker_trend_10s_vr25_imb80"])), 0)
        self.assertGreater(int(np.count_nonzero(out["taker_trend_10s_vr20_imb85"])), 0)
        nz = np.flatnonzero(out["taker_trend_10s_vr25_imb80"])
        self.assertTrue(np.all(out["taker_trend_10s_vr25_imb80"][nz] > 0))

    def test_flow_accel_fires(self) -> None:
        n = BASE_15M + W_10S * 3 + 200
        chunk = _base_chunk(n)
        # quiet prior 10s then accelerated burst
        i_prior = BASE_15M + 10
        chunk.print_buy_qty[i_prior : i_prior + W_10S] = 0.02
        chunk.print_sell_qty[i_prior : i_prior + W_10S] = 0.02
        i0 = i_prior + W_10S
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.001
        out = compute_trend_pullback_v2(chunk)
        self.assertGreater(int(np.count_nonzero(out["flow_accel_10s"])), 0)
        self.assertTrue(np.all(out["flow_accel_10s"][: W_10S * 2 - 1] == 0.0))

    def test_spread_heal_fires(self) -> None:
        n = 2000
        chunk = _base_chunk(n)
        # widen then heal with directional flow
        chunk.spread_bp[100:140] = 3.5
        chunk.spread_bp[140:] = 1.5
        i0 = 150
        chunk.print_buy_qty[i0 : i0 + 25] = 0.5
        chunk.print_sell_qty[i0 : i0 + 25] = 0.001
        out = compute_trend_pullback_v2(chunk)
        self.assertGreater(int(np.count_nonzero(out["spread_heal_flow_10s"])), 0)
        self.assertTrue(np.all(out["spread_heal_flow_10s"][:50] == 0.0))

    def test_surge_pullback_series_shape_and_early_zero(self) -> None:
        n = BASE_15M + 800
        chunk = _base_chunk(n)
        # surge then slight mid pullback
        i0 = BASE_15M + 50
        chunk.print_buy_qty[i0 : i0 + 75] = 1.0
        chunk.print_sell_qty[i0 : i0 + 75] = 0.001
        # after surge, dip mid 2bp over ~10s
        j0 = i0 + 100
        px = float(chunk.mid[j0 - 1])
        chunk.mid[j0 : j0 + 50] = px * (1.0 - np.linspace(0, 0.00025, 50))
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        chunk.print_buy_qty[j0 : j0 + 50] = 0.01
        chunk.print_sell_qty[j0 : j0 + 50] = 0.02
        out = compute_trend_pullback_v2(chunk)
        for k in ("surge_pullback_10s", "surge_pullback_20s"):
            self.assertEqual(out[k].shape[0], n)
            self.assertTrue(np.all(out[k][: BASE_15M] == 0.0))

    def test_causal_prefix_match(self) -> None:
        n = BASE_15M + W_10S + 300
        chunk = _base_chunk(n)
        i0 = BASE_15M + 30
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.001
        full = compute_trend_pullback_v2(chunk)
        cut = i0 + W_10S + 20
        prefix = compute_trend_pullback_v2(_slice_chunk(chunk, cut))
        for k in FEATURE_KEYS:
            np.testing.assert_array_equal(full[k][:cut], prefix[k])

    def test_compute_all_includes_v2(self) -> None:
        chunk = _base_chunk(2200)
        feats = compute_all_features(chunk)
        for k in FEATURE_KEYS:
            self.assertIn(k, feats)


if __name__ == "__main__":
    unittest.main()
