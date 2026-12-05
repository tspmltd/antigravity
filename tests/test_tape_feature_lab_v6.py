# -*- coding: utf-8 -*-
"""Tests for micro_alpha_v6 features (causal, idle=0, cooldown>=60s, long-only)."""
from __future__ import annotations

import unittest

import numpy as np

from scripts.research.tape_feature_lab.features import compute_all_features, list_plugins
from scripts.research.tape_feature_lab.features._util import apply_event_cooldown
from scripts.research.tape_feature_lab.features.micro_alpha_v6 import (
    BAR_1M,
    BB_N,
    COOLDOWN_S,
    RSI_N,
    W_10S,
    W_15M,
    W_15S,
    W_1M,
    W_30S,
    W_60S,
    compute_micro_alpha_v6,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.schema import assert_no_leak_feature_name

FEATURE_KEYS = (
    "bollinger_band_reentry",
    "rsi_extreme_stall",
    "vwap_overheat_combo",
    "spread_compression_break_long",
)


def _base_chunk(n: int = 20000, seed: int = 17) -> TapeChunk:
    rng = np.random.default_rng(seed)
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = 10_000_000.0 + np.cumsum(rng.normal(0, 2, size=n))
    qty = np.full(n, 0.01)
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
        print_buy_qty=qty.copy(),
        print_sell_qty=qty.copy(),
        print_buy_n=np.ones(n),
        print_sell_n=np.ones(n),
        path="synth_v6",
        n=n,
        whale_buy_qty=np.zeros(n),
        whale_sell_qty=np.zeros(n),
        whale_buy_n=np.zeros(n),
        whale_sell_n=np.zeros(n),
        print_notional=mid * (2.0 * qty),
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
        whale_buy_qty=None if chunk.whale_buy_qty is None else chunk.whale_buy_qty[:n].copy(),
        whale_sell_qty=None if chunk.whale_sell_qty is None else chunk.whale_sell_qty[:n].copy(),
        whale_buy_n=None if chunk.whale_buy_n is None else chunk.whale_buy_n[:n].copy(),
        whale_sell_n=None if chunk.whale_sell_n is None else chunk.whale_sell_n[:n].copy(),
        print_notional=None if chunk.print_notional is None else chunk.print_notional[:n].copy(),
    )


class TestMicroAlphaV6(unittest.TestCase):
    def test_plugin_registered(self) -> None:
        self.assertIn("micro_alpha_v6", list_plugins())

    def test_names_leak_free(self) -> None:
        for k in FEATURE_KEYS:
            assert_no_leak_feature_name(k)

    def test_idle_zero(self) -> None:
        chunk = _base_chunk(5000)
        out = compute_micro_alpha_v6(chunk)
        for k in FEATURE_KEYS:
            self.assertEqual(out[k].shape[0], chunk.n)
            self.assertEqual(int(np.count_nonzero(out[k])), 0)

    def test_cooldown_ge_60(self) -> None:
        self.assertGreaterEqual(COOLDOWN_S, 60.0)
        raw = np.zeros(400)
        raw[10] = 1.0
        raw[40] = -1.0
        raw[320] = 1.0
        wall = 1_700_000_000_000 + np.arange(400) * 200
        out = apply_event_cooldown(raw, wall, COOLDOWN_S)
        self.assertEqual(out[10], 1.0)
        self.assertEqual(out[40], 0.0)
        self.assertEqual(out[320], 1.0)

    def test_bollinger_band_reentry_fires(self) -> None:
        n = BAR_1M * (BB_N + 5) + W_60S + 200
        chunk = _base_chunk(n)
        base = 10_000_000.0
        # mild oscillation so STD20 > 0, then pierce upper, reenter with sell flow
        for b in range(BB_N + 2):
            s = b * BAR_1M
            e = s + BAR_1M
            chunk.mid[s:e] = base * (1.0 + 0.0003 * ((-1) ** b))
        pierce = BAR_1M * (BB_N + 2)
        chunk.mid[pierce : pierce + W_30S] = base * 1.008
        reenter = pierce + W_30S + 10
        chunk.mid[reenter:] = base * 1.0002
        chunk.print_buy_qty[reenter : reenter + W_15S] = 0.01
        chunk.print_sell_qty[reenter : reenter + W_15S] = 1.0
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        chunk.print_notional[:] = chunk.mid * (
            chunk.print_buy_qty + chunk.print_sell_qty
        )
        out = compute_micro_alpha_v6(chunk)
        self.assertGreater(int(np.count_nonzero(out["bollinger_band_reentry"] < 0)), 0)

    def test_rsi_extreme_stall_fires(self) -> None:
        n = BAR_1M * (RSI_N + 12) + W_30S + 200
        chunk = _base_chunk(n)
        base = 10_000_000.0
        # strong up bars → RSI high, then stall + sell flow
        for b in range(RSI_N + 10):
            s = b * BAR_1M
            e = s + BAR_1M
            chunk.mid[s:e] = base * (1.0 + 0.003 * (b + 1))
        end = (RSI_N + 10) * BAR_1M
        # stall: flat / slight pullback, no new highs
        chunk.mid[end:] = chunk.mid[end - 1] * 0.9995
        chunk.print_buy_qty[end : end + W_30S] = 0.01
        chunk.print_sell_qty[end : end + W_30S] = 1.0
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_micro_alpha_v6(chunk)
        self.assertGreater(int(np.count_nonzero(out["rsi_extreme_stall"] < 0)), 0)

    def test_vwap_overheat_combo_fires(self) -> None:
        n = W_15M + W_30S + 400
        chunk = _base_chunk(n)
        base = 10_000_000.0
        chunk.mid[:] = base
        chunk.print_buy_qty[:] = 0.05
        chunk.print_sell_qty[:] = 0.05
        chunk.print_notional[:] = base * 0.1
        i0 = W_15M + 20
        # +20bp overheat, then stall + sell flow
        chunk.mid[i0 : i0 + W_30S] = base * 1.0025
        stall = i0 + W_30S
        chunk.mid[stall:] = base * 1.0020  # no new high
        chunk.print_buy_qty[stall : stall + W_30S] = 0.01
        chunk.print_sell_qty[stall : stall + W_30S] = 1.0
        chunk.print_notional[:] = chunk.mid * (
            chunk.print_buy_qty + chunk.print_sell_qty
        )
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_micro_alpha_v6(chunk)
        self.assertGreater(int(np.count_nonzero(out["vwap_overheat_combo"] < 0)), 0)

    def test_spread_compression_break_long_fires_long_only(self) -> None:
        n = W_15M + W_10S + 200
        chunk = _base_chunk(n)
        chunk.spread_bp[:] = 0.5
        chunk.print_buy_qty[:] = 0.02
        chunk.print_sell_qty[:] = 0.02
        i0 = W_15M + 30
        chunk.print_buy_qty[i0 : i0 + W_10S] = 2.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.1
        chunk.print_notional[:] = chunk.mid * (
            chunk.print_buy_qty + chunk.print_sell_qty
        )
        out = compute_micro_alpha_v6(chunk)
        arr = out["spread_compression_break_long"]
        self.assertGreater(int(np.count_nonzero(arr > 0)), 0)
        self.assertEqual(int(np.count_nonzero(arr < 0)), 0)
        self.assertTrue(np.all(arr >= 0.0))

    def test_causal_prefix(self) -> None:
        n = W_15M + BAR_1M * (BB_N + 3) + 500
        chunk = _base_chunk(n)
        i0 = W_15M + 100
        chunk.mid[i0:] = chunk.mid[i0 - 1] * 1.002
        chunk.spread_bp[i0:] = 0.5
        chunk.print_buy_qty[i0 : i0 + W_10S] = 2.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.1
        chunk.print_notional[:] = chunk.mid * (
            chunk.print_buy_qty + chunk.print_sell_qty
        )
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        full = compute_micro_alpha_v6(chunk)
        cut = i0 + W_10S + 80
        prefix = compute_micro_alpha_v6(_slice_chunk(chunk, cut))
        for k in FEATURE_KEYS:
            np.testing.assert_array_equal(full[k][:cut], prefix[k])

    def test_compute_all_includes(self) -> None:
        chunk = _base_chunk(4000)
        feats = compute_all_features(chunk)
        for k in FEATURE_KEYS:
            self.assertIn(k, feats)


if __name__ == "__main__":
    unittest.main()
