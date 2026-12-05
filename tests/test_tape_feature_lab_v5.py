# -*- coding: utf-8 -*-
"""Tests for micro_alpha_v5 features (causal, idle=0, cooldown>=60s)."""
from __future__ import annotations

import unittest

import numpy as np

from scripts.research.tape_feature_lab.features import compute_all_features, list_plugins
from scripts.research.tape_feature_lab.features._util import apply_event_cooldown
from scripts.research.tape_feature_lab.features.micro_alpha_v5 import (
    BAR_1M,
    COOLDOWN_S,
    W_10S,
    W_15M,
    W_1M,
    W_30M,
    W_5S,
    compute_micro_alpha_v5,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk, WHALE_SIZE_BTC
from scripts.research.tape_feature_lab.schema import assert_no_leak_feature_name

FEATURE_KEYS = (
    "whale_flow_10s",
    "vacuum_snapback",
    "pv_divergence_1m",
)


def _base_chunk(n: int = 20000, seed: int = 11) -> TapeChunk:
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
        path="synth_v5",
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


class TestMicroAlphaV5(unittest.TestCase):
    def test_plugin_registered(self) -> None:
        self.assertIn("micro_alpha_v5", list_plugins())

    def test_names_leak_free(self) -> None:
        for k in FEATURE_KEYS:
            assert_no_leak_feature_name(k)

    def test_idle_zero(self) -> None:
        chunk = _base_chunk(5000)
        out = compute_micro_alpha_v5(chunk)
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

    def test_whale_flow_fires(self) -> None:
        n = W_30M + W_10S + 200
        chunk = _base_chunk(n)
        i0 = W_30M + 20
        # two+ whale buys in 10s window
        chunk.whale_buy_qty[i0 : i0 + 5] = WHALE_SIZE_BTC
        chunk.whale_buy_n[i0 : i0 + 5] = 1.0
        chunk.whale_sell_qty[:] = 0.0
        chunk.whale_sell_n[:] = 0.0
        out = compute_micro_alpha_v5(chunk)
        self.assertGreater(int(np.count_nonzero(out["whale_flow_10s"] > 0)), 0)
        self.assertTrue(np.all(np.isin(out["whale_flow_10s"], [-1.0, 0.0, 1.0])))

    def test_vwap_dev_rev_retired(self) -> None:
        chunk = _base_chunk(5000)
        out = compute_micro_alpha_v5(chunk)
        self.assertNotIn("vwap_dev_rev", out)
        feats = compute_all_features(chunk)
        self.assertNotIn("vwap_dev_rev", feats)

    def test_vacuum_snapback_fires(self) -> None:
        n = 2000
        chunk = _base_chunk(n)
        i0 = 800
        # spread vacuum + up shock, then shrink + sell flow dry
        chunk.spread_bp[:] = 1.0
        chunk.spread_bp[i0 - W_5S : i0] = 4.0
        chunk.mid[i0 - 15 : i0] = chunk.mid[i0 - 15] * (1.0 + np.linspace(0, 0.0008, 15))
        chunk.mid[i0:] = chunk.mid[i0 - 1]
        chunk.spread_bp[i0 : i0 + 20] = np.linspace(3.5, 1.0, 20)
        chunk.print_buy_qty[i0 - 20 : i0] = 0.5
        chunk.print_sell_qty[i0 - 20 : i0] = 0.5
        chunk.print_buy_qty[i0 : i0 + 10] = 0.01
        chunk.print_sell_qty[i0 : i0 + 10] = 0.2
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_micro_alpha_v5(chunk)
        self.assertGreater(int(np.count_nonzero(out["vacuum_snapback"] != 0)), 0)

    def test_pv_divergence_fires(self) -> None:
        n = BAR_1M * 8 + 500
        chunk = _base_chunk(n)
        # 7 strictly rising 1m closes; early bars heavy vol, last two light
        base = float(chunk.mid[0])
        levels = [1.0000, 1.0005, 1.0010, 1.0016, 1.0022, 1.0028, 1.0035]
        for b, lv in enumerate(levels):
            s = b * BAR_1M
            e = (b + 1) * BAR_1M if b + 1 < len(levels) else n
            chunk.mid[s:e] = base * lv
            if b < 4:
                chunk.print_buy_qty[s:e] = 0.2
                chunk.print_sell_qty[s:e] = 0.2
            else:
                chunk.print_buy_qty[s:e] = 0.04
                chunk.print_sell_qty[s:e] = 0.04
        end = 7 * BAR_1M - 1
        chunk.print_buy_qty[end - W_10S : end + 1] = 0.01
        chunk.print_sell_qty[end - W_10S : end + 1] = 1.0
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_micro_alpha_v5(chunk)
        self.assertGreater(int(np.count_nonzero(out["pv_divergence_1m"] < 0)), 0)

    def test_causal_prefix(self) -> None:
        n = W_15M + W_1M + 800
        chunk = _base_chunk(n)
        i0 = W_15M + 100
        chunk.whale_buy_qty[i0 : i0 + 4] = WHALE_SIZE_BTC
        chunk.whale_buy_n[i0 : i0 + 4] = 1.0
        chunk.mid[i0:] = chunk.mid[i0 - 1] * 1.002
        chunk.print_sell_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_buy_qty[i0 : i0 + W_10S] = 0.01
        chunk.print_notional[:] = chunk.mid * (
            chunk.print_buy_qty + chunk.print_sell_qty
        )
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        full = compute_micro_alpha_v5(chunk)
        cut = i0 + W_10S + 80
        prefix = compute_micro_alpha_v5(_slice_chunk(chunk, cut))
        for k in FEATURE_KEYS:
            np.testing.assert_array_equal(full[k][:cut], prefix[k])

    def test_compute_all_includes(self) -> None:
        chunk = _base_chunk(4000)
        feats = compute_all_features(chunk)
        for k in FEATURE_KEYS:
            self.assertIn(k, feats)


if __name__ == "__main__":
    unittest.main()
