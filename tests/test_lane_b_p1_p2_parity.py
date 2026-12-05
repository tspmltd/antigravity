#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline replay: LaneBMakerEngine P1+P2 M1 == research simulate (stress/parity v2).

SHADOW governance only. WIRE=NO LIVE=OFF AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
ENABLE_REAL_TRADING = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
    and ENABLE_REAL_TRADING is False
), "GOVERNANCE_VIOLATION"

import unittest
from typing import Any, Dict, List, Tuple

import numpy as np

from scripts.portfolio_runtime.lane_b_maker import (
    ALWAYS_DEFENSIVE_SKEW_DEFAULT,
    ENABLE_LEGACY_LANE_B,
    ENABLE_REAL_TRADING as LB_ERT,
    P1_HS_BP,
    P1_T_UNWIND,
    P1_TP_BP,
    P1_U_TH,
    P2_HS_BP,
    P2_STRETCH,
    P2_TP_BP,
    QUOTE_SKEW_TICK_JPY,
    SID_P1,
    SID_P2,
    SKEW_REASON_ALWAYS,
    SKEW_REASON_SPREAD,
    LaneBMakerEngine,
    build_ms1_edge,
    build_ofi_wobi,
    build_stretch_and_dry,
    build_vr1_edge,
    parity_checklist,
)
from scripts.research.factor_decomposition_bt import TRAIN_FRAC
from scripts.research.hybrid_taker_maker_bt import load_bars
from scripts.research import csr_winners_v2_reaudit as csr
from scripts.research.p1_p2_stress_and_parity_v2 import simulate_stressed


def _research_m1_trades(
    bar: Dict[str, Any], feats: Dict[str, Any], i0: int, i1: int, c_taker: float = 1.25
) -> Tuple[List[Any], List[Any]]:
    flow = feats["F3_FLOW"]
    e1 = feats["ms1_edge"]
    e2 = csr.vr1_edge(feats, P2_STRETCH)
    s1 = simulate_stressed(
        bar=bar,
        edge=e1,
        flow=flow,
        i0=i0,
        i1=i1,
        c_taker=c_taker,
        hs_bp=P1_HS_BP,
        t_unwind=P1_T_UNWIND,
        u_th=P1_U_TH,
        tp_bp=P1_TP_BP,
        latency_bars=1,
        entry_mode="maker",
    )
    s2 = simulate_stressed(
        bar=bar,
        edge=e2,
        flow=flow,
        i0=i0,
        i1=i1,
        c_taker=c_taker,
        hs_bp=P2_HS_BP,
        t_unwind=None,
        u_th=P1_U_TH,
        tp_bp=P2_TP_BP,
        latency_bars=1,
        entry_mode="maker",
    )
    return list(s1.trades), list(s2.trades)


def _kind_family(k: str) -> str:
    k = str(k)
    if k in ("FLATTEN_HARD",):
        return "FLATTEN_HARD"
    if k in ("SOFT_60S_TAKER", "SOFT_FALLBACK_TAKER"):
        return "SOFT_60S_TAKER"
    if k in ("CSR521_SOFT",):
        return "CSR521_SOFT"
    if k in ("TP",):
        return "TP"
    if k in ("FLATTEN_SOFT", "EDGE_GONE", "MAX_HOLD", "L0_EARLY_ADVERSE"):
        return "FLATTEN_SOFT"
    return k


class TestLaneBP1P2Parity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        assert ENABLE_LEGACY_LANE_B is False
        assert LB_ERT is False
        cls.bar = load_bars()
        n = len(cls.bar["ts"])
        cls.split = int(n * TRAIN_FRAC)
        # Slice: last 20% of train + first 20% of OOS (~30h) for speed, still multi-hour
        span = max(3600, n // 10)
        cls.i0 = max(0, cls.split - span // 2)
        cls.i1 = min(n, cls.split + span // 2)
        from scripts.research.factor_decomposition_bt import compute_factors

        fac = compute_factors(cls.bar)
        feats = csr.build_package_features(cls.bar, fac)
        feats.pop("_cancel_spike_note", None)
        feats.pop("_meta_cancel_spike", None)
        cls.feats = feats

    def test_00_parity_checklist_6_of_6(self) -> None:
        rows = parity_checklist()
        self.assertEqual(len(rows), 6)
        self.assertTrue(all(r["status"] == "MATCH" for r in rows))

    def test_01_replay_trade_count_and_pnl_vs_research(self) -> None:
        eng = LaneBMakerEngine()
        lb = eng.replay_m1_bars(self.bar, i0=self.i0, i1=self.i1, c_taker=1.25)
        r1, r2 = _research_m1_trades(self.bar, self.feats, self.i0, self.i1, 1.25)
        lb1 = [t for t in lb if t.strategy_id == SID_P1]
        lb2 = [t for t in lb if t.strategy_id == SID_P2]

        self.assertEqual(len(lb1), len(r1), f"P1 N lane_b={len(lb1)} research={len(r1)}")
        self.assertEqual(len(lb2), len(r2), f"P2 N lane_b={len(lb2)} research={len(r2)}")

        def cmp_slot(name: str, a_list, b_list) -> None:
            # a=lane_b ReplayTrade, b=research TradeRec (no entry_ts)
            a_nets = np.asarray([t.net_bp for t in a_list], dtype=np.float64)
            b_nets = np.asarray([t.net_bp for t in b_list], dtype=np.float64)
            self.assertEqual(len(a_nets), len(b_nets))
            if len(a_nets) == 0:
                return
            np.testing.assert_allclose(
                a_nets, b_nets, rtol=0, atol=1e-9, err_msg=f"{name} net_bp mismatch"
            )
            for i, (a, b) in enumerate(zip(a_list, b_list)):
                self.assertAlmostEqual(a.hold_s, b.hold_s, places=9, msg=f"{name}[{i}] hold")
                self.assertAlmostEqual(a.net_bp, b.net_bp, places=9, msg=f"{name}[{i}] net")
                self.assertEqual(bool(a.maker_exit), bool(b.maker_exit), msg=f"{name}[{i}] maker")

        cmp_slot("P1", lb1, r1)
        cmp_slot("P2", lb2, r2)

        sum_lb = float(sum(t.net_bp for t in lb))
        sum_r = float(sum(t.net_bp for t in r1) + sum(t.net_bp for t in r2))
        self.assertAlmostEqual(sum_lb, sum_r, places=6)

    def test_02_exit_reason_families_present(self) -> None:
        eng = LaneBMakerEngine()
        # Full tape OOS slice for richer exit mix
        n = len(self.bar["ts"])
        lb = eng.replay_m1_bars(self.bar, i0=self.split, i1=n, c_taker=1.25)
        r1, r2 = _research_m1_trades(self.bar, self.feats, self.split, n, 1.25)
        self.assertEqual(len([t for t in lb if t.strategy_id == SID_P1]), len(r1))
        self.assertEqual(len([t for t in lb if t.strategy_id == SID_P2]), len(r2))

        kinds_lb = {_kind_family(t.exit_kind) for t in lb}
        kinds_r = {_kind_family(t.exit_kind) for t in (r1 + r2)}
        # Research collapses soft triggers to FLATTEN_SOFT; lane_b may label TP/CSR521
        # Hard + soft-fallback must agree when present in research
        if any(t.exit_kind == "FLATTEN_HARD" for t in (r1 + r2)):
            self.assertIn("FLATTEN_HARD", kinds_lb)
        if any(t.exit_kind == "SOFT_FALLBACK_TAKER" for t in (r1 + r2)):
            self.assertIn("SOFT_60S_TAKER", kinds_lb)
        self.assertTrue(len(kinds_lb) >= 1)
        self.assertTrue(len(kinds_r) >= 1)

    def test_03_full_oos_pnl_parity(self) -> None:
        """Full OOS window — exact M1 net sum + N vs research."""
        n = len(self.bar["ts"])
        eng = LaneBMakerEngine()
        lb = eng.replay_m1_bars(self.bar, i0=self.split, i1=n, c_taker=1.25)
        r1, r2 = _research_m1_trades(self.bar, self.feats, self.split, n, 1.25)
        self.assertEqual(len(lb), len(r1) + len(r2))
        sum_lb = round(float(sum(t.net_bp for t in lb)), 6)
        sum_r = round(float(sum(t.net_bp for t in r1) + sum(t.net_bp for t in r2)), 6)
        self.assertEqual(sum_lb, sum_r)
        # Per-trade net vector (order by strategy then appearance)
        lb1 = [t.net_bp for t in lb if t.strategy_id == SID_P1]
        lb2 = [t.net_bp for t in lb if t.strategy_id == SID_P2]
        np.testing.assert_allclose(lb1, [t.net_bp for t in r1], atol=1e-9)
        np.testing.assert_allclose(lb2, [t.net_bp for t in r2], atol=1e-9)

    def test_04_100ms_subtick_stream_oos_parity_and_exit_logging(self) -> None:
        """10×100ms sub-ticks/bar → 1s eval must match OOS M1 (343 / +927.2823bp).

        Also asserts FILL_EXIT rows are produced even when no new quote intent fires.
        """
        n = len(self.bar["ts"])
        i0, i1 = self.split, n
        ofi, wobi, fac = build_ofi_wobi(self.bar)
        stretch, dry = build_stretch_and_dry(self.bar)
        cancel = np.zeros(n)
        ms1 = build_ms1_edge(
            ofi=ofi,
            wobi=wobi,
            spread_bp=self.bar["spread_bp"],
            cancel_spike=cancel,
            ts=self.bar["ts"],
        )
        vr1 = build_vr1_edge(
            stretch_bp=stretch,
            ofi=ofi,
            wobi=wobi,
            spread_bp=self.bar["spread_bp"],
            dry10=dry,
            stretch_th=P2_STRETCH,
        )
        flow = fac.F3_FLOW

        eng = LaneBMakerEngine()
        exits: List[Dict[str, Any]] = []
        exit_without_intent = 0
        for i in range(i0, i1):
            ts = float(self.bar["ts"][i])
            buy = float(self.bar["buy"][i])
            sell = float(self.bar["sell"][i])
            tip = {
                "recent_ofi": float(ofi[i]),
                "wobi": float(wobi[i]),
                "spread_bp": float(self.bar["spread_bp"][i]),
                "stretch_bp": float(stretch[i]),
                "dry10": float(dry[i]),
                "f3_flow": float(flow[i]),
                "edge_p1": float(ms1[i]),
                "edge_p2": float(vr1[i]),
                "cancel_spike_no_taker": 0.0,
            }
            for k in range(10):
                res = eng.step(
                    tip,
                    now=ts + k * 0.1,
                    bb=float(self.bar["bb"][i]),
                    ba=float(self.bar["ba"][i]),
                    mid=float(self.bar["mid"][i]),
                    print_buy=buy / 10.0,
                    print_sell=sell / 10.0,
                    tf_paused=False,
                )
                if res.exits:
                    exits.extend(res.exits)
                    if not res.intents:
                        exit_without_intent += len(res.exits)

        # Flush final open 1s bucket
        tip_last = {
            "recent_ofi": float(ofi[i1 - 1]),
            "wobi": float(wobi[i1 - 1]),
            "spread_bp": float(self.bar["spread_bp"][i1 - 1]),
            "stretch_bp": float(stretch[i1 - 1]),
            "dry10": float(dry[i1 - 1]),
            "f3_flow": float(flow[i1 - 1]),
            "edge_p1": float(ms1[i1 - 1]),
            "edge_p2": float(vr1[i1 - 1]),
            "cancel_spike_no_taker": 0.0,
        }
        res = eng.step(
            tip_last,
            now=float(self.bar["ts"][i1 - 1]) + 1.0,
            bb=float(self.bar["bb"][i1 - 1]),
            ba=float(self.bar["ba"][i1 - 1]),
            mid=float(self.bar["mid"][i1 - 1]),
            print_buy=0.0,
            print_sell=0.0,
        )
        if res.exits:
            exits.extend(res.exits)
            if not res.intents:
                exit_without_intent += len(res.exits)

        r1, r2 = _research_m1_trades(self.bar, self.feats, i0, i1, 1.25)
        self.assertEqual(len(exits), len(r1) + len(r2))
        self.assertEqual(len(exits), 343)
        sum_bp = round(float(sum(e["pnl_bp"] for e in exits)), 4)
        sum_r = round(float(sum(t.net_bp for t in r1) + sum(t.net_bp for t in r2)), 4)
        self.assertEqual(sum_bp, sum_r)
        self.assertEqual(sum_bp, 927.2823)

        hours = (float(self.bar["ts"][i1 - 1]) - float(self.bar["ts"][i0])) / 3600.0
        rate = len(exits) / hours if hours > 0 else 0.0
        self.assertGreater(rate, 5.0)
        self.assertLess(rate, 6.5)

        # Per-slot exact match vs research TradeRec (chronological within slot)
        e1 = [e for e in exits if e["strategy_id"] == SID_P1]
        e2 = [e for e in exits if e["strategy_id"] == SID_P2]
        self.assertEqual(len(e1), len(r1))
        self.assertEqual(len(e2), len(r2))
        np.testing.assert_allclose([e["pnl_bp"] for e in e1], [t.net_bp for t in r1], atol=1e-9)
        np.testing.assert_allclose([e["pnl_bp"] for e in e2], [t.net_bp for t in r2], atol=1e-9)
        def _soft_bucket(k: str) -> str:
            f = _kind_family(k)
            # research simulate_stressed collapses TP/CSR/EDGE/MAX → FLATTEN_SOFT
            if f in ("TP", "CSR521_SOFT", "FLATTEN_SOFT"):
                return "SOFT"
            return f

        for name, ee, rr in (("P1", e1, r1), ("P2", e2, r2)):
            for i, (a, b) in enumerate(zip(ee, rr)):
                self.assertEqual(
                    _soft_bucket(a["exit_reason"]),
                    _soft_bucket(b.exit_kind),
                    msg=f"{name}[{i}] exit_reason {a['exit_reason']} vs {b.exit_kind}",
                )
                self.assertEqual(bool(a["maker_exit"]), bool(b.maker_exit), msg=f"{name}[{i}] maker")
                self.assertAlmostEqual(a["hold_sec"], b.hold_s, places=9, msg=f"{name}[{i}] hold")
                for key in (
                    "strategy_id",
                    "side",
                    "entry_px",
                    "exit_px",
                    "hold_sec",
                    "exit_reason",
                    "pnl_bp",
                ):
                    self.assertIn(key, a)

        self.assertGreaterEqual(exit_without_intent, 1, "need FILL_EXIT with empty intents")
        kinds = {e["exit_reason"] for e in exits}
        self.assertTrue(len(kinds) >= 1)

    def test_05_research_ofi_wobi_and_telemetry_fields(self) -> None:
        """1s ofi/wobi match research formulas; FILL_* carry micro telemetry."""
        eng = LaneBMakerEngine()
        # Construct known print history: 10s all buy → wobi=1, last bar ofi=1
        tip = {
            "spread_bp": 1.5,
            "book_replenish_ratio": 1.0,
            "cancel_spike_no_taker": 0.0,
        }
        for sec in range(2000, 2010):
            for k in range(10):
                eng.step(
                    tip,
                    now=float(sec) + k * 0.1,
                    bb=8_000_000.0,
                    ba=8_000_020.0,
                    mid=8_000_010.0,
                    print_buy=0.02,
                    print_sell=0.0,
                )
        eng.step(
            tip,
            now=2010.0,
            bb=8_000_000.0,
            ba=8_000_020.0,
            mid=8_000_010.0,
            print_buy=0.0,
            print_sell=0.0,
        )
        micro = eng.micro_telemetry()
        self.assertAlmostEqual(eng._ofi_1s(0.02, 0.0), 1.0, places=9)
        self.assertAlmostEqual(eng._ofi_1s(0.0, 0.02), -1.0, places=9)
        self.assertAlmostEqual(micro["wobi_1s"], 1.0, places=9)
        self.assertIn("ofi_1s", micro)
        self.assertIn("skew_applied", micro)
        # tip.wobi (skew-blend) must not override research wobi_1s
        tip_bad = {
            "spread_bp": 1.5,
            "wobi": -0.99,
            "recent_ofi": -0.99,
            "book_replenish_ratio": 1.0,
            "cancel_spike_no_taker": 0.0,
        }
        eng.step(
            tip_bad,
            now=2011.0,
            bb=8_000_000.0,
            ba=8_000_020.0,
            mid=8_000_010.0,
            print_buy=0.05,
            print_sell=0.0,
        )
        # finalize 2010
        # bucket 2010 was opened with zero prints at flush; open 2011 with buy
        # After rolling to 2011, micro reflects finalized 2010 or current; ensure
        # wobi_1s stays print-based (>=0 with buy-heavy hist), not tip wobi=-0.99
        self.assertNotAlmostEqual(eng.micro_telemetry()["wobi_1s"], -0.99, places=2)

    def test_06_l0_early_adverse_and_skew(self) -> None:
        eng = LaneBMakerEngine()
        slot = eng._slots[SID_P1]
        slot.pos = 1.0
        slot.entry_px = 9_000_000.0
        slot.entry_t = 3000.0
        eng._bucket_open = True
        eng._sec_id = 3004
        eng._parity_lock = False
        tip = {
            "spread_bp": 3.0,  # triggers skew
            "book_replenish_ratio": 0.05,
            "cancel_spike_no_taker": 0.0,
        }
        for sec in range(2990, 3005):
            eng._push_sec_mid(sec, 9_000_000.0, 0.01)
            eng._push_print_hist(sec, 0.0, 0.02)
            eng._push_replenish(sec, 0.05)
        mid = 9_000_000.0 * (1.0 - 3.0 / 1e4)
        eng._bucket_buy = 0.0
        eng._bucket_sell = 0.02
        eng._bucket_mid = mid
        eng._bucket_bb = mid - 10.0
        eng._bucket_ba = mid + 10.0
        eng._bucket_tip = tip
        eng._bucket_tf_paused = False
        res = eng.step(
            tip,
            now=3005.0,
            bb=mid - 10.0,
            ba=mid + 10.0,
            mid=mid,
            print_buy=0.0,
            print_sell=0.02,
        )
        self.assertTrue(any("L0_EARLY_ADVERSE" in a for a in res.actions))
        self.assertTrue(slot.exit_quoting)
        self.assertEqual(slot.exit_kind_soft, "L0_EARLY_ADVERSE")
        self.assertTrue(eng._skew_applied)
        self.assertEqual(eng._skew_ticks, 1)
        self.assertIn(SKEW_REASON_SPREAD, eng._skew_reason)

    def test_07_conditional_skew_default_no_always(self) -> None:
        """Default always_defensive_skew=False; tight book → BBO (no always skew)."""
        self.assertFalse(ALWAYS_DEFENSIVE_SKEW_DEFAULT)
        eng = LaneBMakerEngine()
        self.assertFalse(eng.always_defensive_skew)
        tip = {
            "spread_bp": 1.5,
            "book_replenish_ratio": 1.0,
            "cancel_spike_no_taker": 0.0,
            "ofi_1s": 1.0,
            "wobi_1s": 0.5,
        }
        bb, ba = 9_000_000.0, 9_000_020.0
        for sec in range(4000, 4012):
            eng.step(
                tip,
                now=float(sec),
                bb=bb,
                ba=ba,
                mid=9_000_010.0,
                print_buy=0.05,
                print_sell=0.0,
            )
        micro = eng.micro_telemetry()
        self.assertFalse(micro["skew_applied"])
        self.assertEqual(micro["skew_ticks"], 0)
        # edge_p* freezes skew
        eng_p = LaneBMakerEngine(always_defensive_skew=True)
        for sec in range(5000, 5004):
            eng_p.step(
                {**tip, "edge_p1": 1.0, "edge_p2": 0.0, "f3_flow": 1.0},
                now=float(sec),
                bb=bb,
                ba=ba,
                mid=9_000_010.0,
                print_buy=0.0,
                print_sell=0.02,
            )
        self.assertFalse(eng_p._skew_applied)

    def test_08_skewed_quote_no_endless_repeg_and_fills_after_latency(self) -> None:
        """Sticky skew on static book → 0 repegs; BBO quote fills after LATENCY_BARS=1."""
        from scripts.portfolio_runtime.lane_b_maker import LATENCY_BARS

        eng = LaneBMakerEngine(always_defensive_skew=False)
        # Force skew at post via wide spread, then flip micro to tight (sticky ticks)
        tip_wide = {
            "spread_bp": 3.0,
            "book_replenish_ratio": 1.0,
            "cancel_spike_no_taker": 0.0,
            "edge_p1": 1.0,  # will lock parity — use without edge for live skew
            "edge_p2": 0.0,
            "f3_flow": 1.0,
        }
        # Parity lock disables skew — use ofi/wobi path instead
        tip_signal = {
            "spread_bp": 3.0,
            "book_replenish_ratio": 0.05,
            "cancel_spike_no_taker": 0.0,
            "ofi_1s": 1.0,
            "wobi_1s": 0.5,
        }
        bb, ba = 9_000_000.0, 9_000_030.0
        # Warm replenish hist so P10 can trigger + seed prints for wobi
        for sec in range(8000, 8065):
            eng._push_replenish(sec, 0.05 if sec % 10 == 0 else 0.9)
            eng._push_print_hist(sec, 0.05, 0.0)
        # Open quoting under skew conditions
        for sec in range(8065, 8070):
            eng.step(
                tip_signal,
                now=float(sec),
                bb=bb,
                ba=ba,
                mid=9_000_015.0,
                print_buy=0.05,
                print_sell=0.0,
            )
        slot = eng._slots[SID_P1]
        # If not yet quoting/filled, inject edge via tip without parity keys
        if not slot.quoting and slot.pos == 0.0:
            # Manually open a skewed quote
            eng._skew_ticks = 1
            eng._skew_applied = True
            slot.quoting = True
            slot.quote_side = 1.0
            slot.quote_skew_ticks = 1
            slot.quote_px = bb - QUOTE_SKEW_TICK_JPY
            slot.entry_i = 8070
            slot.q_left = 0.011 - 0.001
            slot.repeg_count_trade = 0
        # Static book for many bars — skew sticky → target unchanged → no repeg
        tip_tight = {
            "spread_bp": 1.5,
            "book_replenish_ratio": 1.0,
            "cancel_spike_no_taker": 0.0,
            "ofi_1s": 1.0,
            "wobi_1s": 0.5,
        }
        # Keep quoting: need edge sticky — inject via edge_p1 would clear skew state on eng
        # but sticky quote_skew_ticks remains.
        repeg_before = eng.metrics.lane_b_repeg_count
        entry_i0 = slot.entry_i
        for sec in range(int(slot.entry_i) + 1, int(slot.entry_i) + 8):
            # Drive slot.advance with sticky edge via eng step without edge_p*
            # Ensure slot still quoting with same skew
            if slot.pos != 0.0:
                break
            slot.advance(
                sec_id=sec,
                now=float(sec),
                bb=bb,
                ba=ba,
                mid=9_000_015.0,
                buy=0.0,
                sell=0.0,  # no fill yet
                edge=1.0,
                flow=1.0,
                out=__import__(
                    "scripts.portfolio_runtime.lane_b_maker", fromlist=["LaneBStepResult"]
                ).LaneBStepResult(),
                eng=eng,
            )
        self.assertEqual(slot.entry_i, entry_i0)  # latency clock not reset
        self.assertEqual(eng.metrics.lane_b_repeg_count, repeg_before)  # no endless repeg
        self.assertEqual(slot.quote_skew_ticks, 1)
        self.assertAlmostEqual(slot.quote_px, bb - QUOTE_SKEW_TICK_JPY, places=6)

        # BBO (unskewed) quote fills after LATENCY_BARS
        eng2 = LaneBMakerEngine(always_defensive_skew=False)
        tip_bbo = {
            "spread_bp": 1.5,
            "book_replenish_ratio": 1.0,
            "cancel_spike_no_taker": 0.0,
            "ofi_1s": 1.0,
            "wobi_1s": 0.5,
        }
        bb2, ba2 = 8_000_000.0, 8_000_015.0
        for sec in range(9000, 9010):
            eng2._push_print_hist(sec, 0.05, 0.0)
        slot2 = eng2._slots[SID_P1]
        slot2.quoting = True
        slot2.quote_side = 1.0
        slot2.quote_skew_ticks = 0
        slot2.quote_px = bb2
        slot2.entry_i = 9010
        slot2.q_left = 0.0  # queue already cleared
        out = __import__(
            "scripts.portfolio_runtime.lane_b_maker", fromlist=["LaneBStepResult"]
        ).LaneBStepResult()
        # Before latency: no fill
        slot2.advance(
            sec_id=9010,
            now=9010.0,
            bb=bb2,
            ba=ba2,
            mid=8_000_007.0,
            buy=0.0,
            sell=0.05,
            edge=1.0,
            flow=1.0,
            out=out,
            eng=eng2,
        )
        self.assertEqual(slot2.pos, 0.0)
        self.assertTrue(slot2.quoting)
        # After LATENCY_BARS: fill on sell print at bid
        out2 = __import__(
            "scripts.portfolio_runtime.lane_b_maker", fromlist=["LaneBStepResult"]
        ).LaneBStepResult()
        slot2.advance(
            sec_id=9010 + int(LATENCY_BARS),
            now=float(9010 + int(LATENCY_BARS)),
            bb=bb2,
            ba=ba2,
            mid=8_000_007.0,
            buy=0.0,
            sell=0.05,
            edge=1.0,
            flow=1.0,
            out=out2,
            eng=eng2,
        )
        self.assertEqual(slot2.pos, 1.0)
        self.assertTrue(any("FILL_ENTRY" in a for a in out2.actions))
        self.assertEqual(LATENCY_BARS, 1)


if __name__ == "__main__":
    unittest.main()
