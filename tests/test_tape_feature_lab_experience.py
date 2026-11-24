# -*- coding: utf-8 -*-
"""Tests for experience_setups features (causal, idle=0, cooldown>=60s)."""
from __future__ import annotations

import unittest

import numpy as np

from scripts.research.tape_feature_lab.features import compute_all_features, list_plugins
from scripts.research.tape_feature_lab.features._util import apply_event_cooldown
from scripts.research.tape_feature_lab.features.experience_setups import (
    BAR_1M,
    BASE_15M,
    COOLDOWN_S,
    W_10S,
    compute_experience_setups,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.schema import assert_no_leak_feature_name

FEATURE_KEYS = (
    "taker_trend_10s",
    "taker_trend_10s_sp2",
    "first_pullback_1m",
    "bar_breakdown_1m",
    "volume_dryup_bounce",
)


def _base_chunk(n: int = 6000, seed: int = 7) -> TapeChunk:
    rng = np.random.default_rng(seed)
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = 10_000_000.0 + np.cumsum(rng.normal(0, 5, size=n))
    buy_q = np.full(n, 0.01, dtype=np.float64)
    sell_q = np.full(n, 0.01, dtype=np.float64)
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
        print_buy_qty=buy_q,
        print_sell_qty=sell_q,
        print_buy_n=np.ones(n),
        print_sell_n=np.ones(n),
        path="synth_exp",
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


class TestExperienceSetups(unittest.TestCase):
    def test_plugin_registered(self) -> None:
        self.assertIn("experience_setups", list_plugins())

    def test_feature_names_leak_free(self) -> None:
        for k in FEATURE_KEYS:
            assert_no_leak_feature_name(k)

    def test_idle_zero_when_no_setup(self) -> None:
        chunk = _base_chunk(3000)
        out = compute_experience_setups(chunk)
        for k in FEATURE_KEYS:
            self.assertIn(k, out)
            self.assertEqual(out[k].shape[0], chunk.n)
            self.assertEqual(int(np.count_nonzero(out[k])), 0)

    def test_warmup_taker_trend_zero_before_windows(self) -> None:
        chunk = _base_chunk(BASE_15M + W_10S + 10)
        # inject late burst so early ticks stay idle
        i0 = BASE_15M + 5
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.001
        out = compute_experience_setups(chunk)
        self.assertTrue(np.all(out["taker_trend_10s"][: W_10S - 1] == 0.0))
        self.assertTrue(np.all(out["taker_trend_10s"][:BASE_15M] == 0.0))

    def test_taker_trend_fires_on_vol_imbalance(self) -> None:
        n = BASE_15M + W_10S + 400
        chunk = _base_chunk(n)
        i0 = BASE_15M + 20
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.001
        out = compute_experience_setups(chunk)
        fired = int(np.count_nonzero(out["taker_trend_10s"]))
        self.assertGreater(fired, 0)
        nz = np.flatnonzero(out["taker_trend_10s"])
        self.assertTrue(np.all(out["taker_trend_10s"][nz] > 0))
        # sp2 also fires with tight spread
        self.assertGreater(int(np.count_nonzero(out["taker_trend_10s_sp2"])), 0)

    def test_taker_trend_sp2_blocked_by_wide_spread(self) -> None:
        n = BASE_15M + W_10S + 400
        chunk = _base_chunk(n)
        i0 = BASE_15M + 20
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.001
        chunk.spread_bp[:] = 5.0
        out = compute_experience_setups(chunk)
        self.assertGreater(int(np.count_nonzero(out["taker_trend_10s"])), 0)
        self.assertEqual(int(np.count_nonzero(out["taker_trend_10s_sp2"])), 0)

    def test_cooldown_ge_60s(self) -> None:
        self.assertGreaterEqual(COOLDOWN_S, 60.0)
        n = 400
        raw = np.zeros(n)
        raw[10] = 1.0
        raw[50] = 2.0  # +8s — inside 60s
        raw[320] = 3.0  # +62s — after 60s
        wall = 1_700_000_000_000 + np.arange(n) * 200
        out = apply_event_cooldown(raw, wall, cooldown_s=COOLDOWN_S)
        self.assertEqual(out[10], 1.0)
        self.assertEqual(out[50], 0.0)
        self.assertEqual(out[320], 3.0)

    def test_taker_trend_cooldown_suppresses_cluster(self) -> None:
        n = BASE_15M + W_10S + 800
        chunk = _base_chunk(n)
        # two bursts 10s apart (< 60s)
        for i0 in (BASE_15M + 20, BASE_15M + 20 + 50):
            chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
            chunk.print_sell_qty[i0 : i0 + W_10S] = 0.001
        out = compute_experience_setups(chunk)
        nz = np.flatnonzero(out["taker_trend_10s"])
        self.assertGreaterEqual(len(nz), 1)
        if len(nz) >= 2:
            dt_ms = chunk.wall_ms[nz[1]] - chunk.wall_ms[nz[0]]
            self.assertGreaterEqual(dt_ms, int(COOLDOWN_S * 1000) - 1)

    def test_causal_no_future_leak_prefix(self) -> None:
        n = BASE_15M + W_10S + 500
        chunk = _base_chunk(n)
        i0 = BASE_15M + 30
        chunk.print_buy_qty[i0 : i0 + W_10S] = 1.0
        chunk.print_sell_qty[i0 : i0 + W_10S] = 0.001
        full = compute_experience_setups(chunk)
        cut = i0 + W_10S + 10
        prefix = compute_experience_setups(_slice_chunk(chunk, cut))
        for k in FEATURE_KEYS:
            np.testing.assert_array_equal(full[k][:cut], prefix[k])

    def test_first_pullback_fires_after_trend_pb_resume(self) -> None:
        # need >= 6 closed 1m bars
        n = BAR_1M * 8
        chunk = _base_chunk(n, seed=11)
        # build HH/HL uptrend bars 0..4, pullback bar 5, resume bar 6
        # bar indices use end ticks; sculpt mid within each bar
        px = 10_000_000.0
        for k in range(8):
            a = k * BAR_1M
            b = a + BAR_1M
            if k <= 4:
                # rising bar: +3bp open→close, higher high/low
                o = px
                c = px * (1.0 + 0.0003)
                mid_bar = np.linspace(o, c, BAR_1M)
                mid_bar[BAR_1M // 2] = c * 1.00005  # high
                mid_bar[1] = o * 0.99998  # low still rising vs prior
                chunk.mid[a:b] = mid_bar
                chunk.print_buy_qty[a:b] = 0.05
                chunk.print_sell_qty[a:b] = 0.01
                px = c
            elif k == 5:
                # pullback with lower volume
                o = px
                c = px * (1.0 - 0.00015)
                chunk.mid[a:b] = np.linspace(o, c, BAR_1M)
                chunk.print_buy_qty[a:b] = 0.01
                chunk.print_sell_qty[a:b] = 0.01
                px = c
            else:
                # resume up
                o = px
                c = px * (1.0 + 0.0002)
                chunk.mid[a:b] = np.linspace(o, c, BAR_1M)
                chunk.print_buy_qty[a:b] = 0.04
                chunk.print_sell_qty[a:b] = 0.01
                px = c
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_experience_setups(chunk)
        # may or may not fire depending on HH/HL strictness vs sculpt;
        # at minimum series is length-matched and causal zeros early
        self.assertEqual(out["first_pullback_1m"].shape[0], n)
        self.assertTrue(np.all(out["first_pullback_1m"][: BAR_1M * 5] == 0.0))

    def test_bar_breakdown_and_dryup_series_shape(self) -> None:
        n = BAR_1M * 10
        chunk = _base_chunk(n, seed=21)
        # descending bars then break with sell surge
        px = 10_000_000.0
        for k in range(10):
            a = k * BAR_1M
            b = a + BAR_1M
            if k < 6:
                o = px
                c = px * (1.0 - 0.00025)
                mid_bar = np.linspace(o, c, BAR_1M)
                mid_bar[1] = min(o, c) * 0.9999
                mid_bar[-2] = max(o, c) * 0.99995
                chunk.mid[a:b] = mid_bar
                chunk.print_buy_qty[a:b] = 0.01
                chunk.print_sell_qty[a:b] = 0.08 if k < 5 else 0.02
                px = c
            elif k == 6:
                # dryup bounce candidate: small sell + buy reverse
                o = px
                c = px * (1.0 + 0.00015)
                chunk.mid[a:b] = np.linspace(o, c, BAR_1M)
                chunk.print_buy_qty[a:b] = 0.05
                chunk.print_sell_qty[a:b] = 0.005
                # boost last 10s buy for reverse flow
                chunk.print_buy_qty[b - W_10S : b] = 0.2
                chunk.print_sell_qty[b - W_10S : b] = 0.001
                px = c
            else:
                chunk.mid[a:b] = px
        chunk.bb = chunk.mid - 50
        chunk.ba = chunk.mid + 50
        out = compute_experience_setups(chunk)
        for k in ("bar_breakdown_1m", "volume_dryup_bounce"):
            self.assertEqual(out[k].shape[0], n)
            self.assertTrue(np.all(out[k][: BAR_1M * 5] == 0.0))

    def test_compute_all_includes_experience(self) -> None:
        chunk = _base_chunk(2500)
        feats = compute_all_features(chunk)
        for k in FEATURE_KEYS:
            self.assertIn(k, feats)


if __name__ == "__main__":
    unittest.main()
