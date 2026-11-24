# -*- coding: utf-8 -*-
"""Unit tests for tape_feature_lab Stage2 (ledger never touched unless write_ledger)."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.stage2_strategy import (
    FORCE_CROSS_SLIP_BP,
    PROFILE_MAKER_PATIENT,
    PROFILE_TAKER_ENTRY_MAKER_EXIT,
    QUOTE_HOLD_S,
    TP_BP,
    SL_BP,
    _adverse_cross_px,
    evaluate_hypothesis,
    oos_gate,
    run_stage2,
    select_stage1_passers,
    simulate_feature_strategy,
)


def _synth_chunk(n: int = 600, seed: int = 1, *, thin: bool = True) -> TapeChunk:
    rng = np.random.default_rng(seed)
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = 10_000_000.0 + np.cumsum(rng.normal(0, 30, size=n))
    depth = 0.001 if thin else 0.2
    buy_q = np.full(n, 0.05)
    sell_q = np.full(n, 0.05)
    return TapeChunk(
        wall_ms=wall,
        mid=mid.astype(np.float64),
        bb=mid - 50,
        ba=mid + 50,
        bb_sz=np.full(n, depth),
        ba_sz=np.full(n, depth),
        spread_bp=np.full(n, 1.0),
        micro_skew_bp=rng.normal(0, 0.3, size=n),
        bid_depth5=np.full(n, depth),
        ask_depth5=np.full(n, depth),
        print_buy_qty=buy_q,
        print_sell_qty=sell_q,
        print_buy_n=np.ones(n),
        print_sell_n=np.ones(n),
        path="synth",
        n=n,
    )


def _trend_up_chunk(n: int = 800) -> TapeChunk:
    """Strong uptrend so TP is reachable; dense prints for maker fills."""
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = 10_000_000.0 + np.arange(n) * 80.0  # ~0.8bp/tick → ~+8bp in ~10 ticks
    return TapeChunk(
        wall_ms=wall,
        mid=mid.astype(np.float64),
        bb=mid - 50,
        ba=mid + 50,
        bb_sz=np.full(n, 0.001),
        ba_sz=np.full(n, 0.001),
        spread_bp=np.full(n, 1.0),
        micro_skew_bp=np.zeros(n),
        bid_depth5=np.full(n, 0.001),
        ask_depth5=np.full(n, 0.001),
        print_buy_qty=np.full(n, 0.05),
        print_sell_qty=np.full(n, 0.05),
        print_buy_n=np.ones(n),
        print_sell_n=np.ones(n),
        path="trend_up",
        n=n,
    )


def _crash_chunk(n: int = 400) -> TapeChunk:
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = 10_000_000.0 - np.arange(n) * 200.0  # fast drop → SL
    return TapeChunk(
        wall_ms=wall,
        mid=mid.astype(np.float64),
        bb=mid - 50,
        ba=mid + 50,
        bb_sz=np.full(n, 0.001),
        ba_sz=np.full(n, 0.001),
        spread_bp=np.full(n, 1.0),
        micro_skew_bp=np.zeros(n),
        bid_depth5=np.full(n, 0.001),
        ask_depth5=np.full(n, 0.001),
        print_buy_qty=np.full(n, 0.05),
        print_sell_qty=np.full(n, 0.05),
        print_buy_n=np.ones(n),
        print_sell_n=np.ones(n),
        path="crash",
        n=n,
    )


class TestTapeFeatureLabStage2(unittest.TestCase):
    def test_adverse_cross_embeds_force_slip(self) -> None:
        mid = 10_000_000.0
        buy_exit = _adverse_cross_px("BUY", mid, FORCE_CROSS_SLIP_BP)
        sell_exit = _adverse_cross_px("SELL", mid, FORCE_CROSS_SLIP_BP)
        self.assertLess(buy_exit, mid)
        self.assertGreater(sell_exit, mid)
        buy_bp = (buy_exit - mid) / mid * 1e4
        self.assertAlmostEqual(buy_bp, FORCE_CROSS_SLIP_BP, places=6)

    def test_oos_gate_rejects_n_lt_30(self) -> None:
        sc = {
            "N": 29,
            "median_bp": 1.0,
            "leave_top3_net_bp": 5.0,
            "PF": 2.0,
        }
        self.assertFalse(oos_gate(sc, 0.01))

    def test_oos_gate_rejects_nonpositive_median(self) -> None:
        sc = {
            "N": 40,
            "median_bp": 0.0,
            "leave_top3_net_bp": 5.0,
            "PF": 2.0,
        }
        self.assertFalse(oos_gate(sc, 0.01))
        sc["median_bp"] = -0.1
        self.assertFalse(oos_gate(sc, 0.01))

    def test_single_position_no_overlap_both_profiles(self) -> None:
        chunk = _synth_chunk(800)
        feat = np.ones(chunk.n, dtype=np.float64)
        for profile in (PROFILE_MAKER_PATIENT, PROFILE_TAKER_ENTRY_MAKER_EXIT):
            trades = simulate_feature_strategy(
                chunk, feat, horizon_s=2, profile=profile
            )
            for a, b in zip(trades, trades[1:]):
                self.assertGreaterEqual(b.entry_t, a.exit_t - 1e-9)

    def test_horizon_force_cross_exit(self) -> None:
        chunk = _synth_chunk(400)
        feat = np.ones(chunk.n, dtype=np.float64)
        # tiny TP so we don't TP first; use huge TP via kw
        trades = simulate_feature_strategy(
            chunk,
            feat,
            horizon_s=1,
            profile=PROFILE_TAKER_ENTRY_MAKER_EXIT,
            tp_bp=1e9,
            sl_bp=-1e9,
            maker_exit_lead_s=0.0,  # no early maker arm → hard cross at horizon
        )
        horizon_exits = [t for t in trades if t.exit_kind == "HORIZON_FORCE_CROSS"]
        self.assertGreater(len(horizon_exits), 0)
        for t in horizon_exits:
            self.assertGreaterEqual(t.hold_s, 1.0 - 1e-6)
            # exit worse than entry for BUY by ~cross (entry already paid +1.5)
            self.assertLess(t.exit_px, t.entry_px)

    def test_tp_uses_maker_path_not_force_cross(self) -> None:
        """TP must not emit TP_FORCE_CROSS; maker exit or hold until other exit."""
        chunk = _trend_up_chunk(600)
        feat = np.zeros(chunk.n)
        feat[5] = 1.0  # one long signal
        for profile in (PROFILE_MAKER_PATIENT, PROFILE_TAKER_ENTRY_MAKER_EXIT):
            trades = simulate_feature_strategy(
                chunk,
                feat,
                horizon_s=120,
                profile=profile,
                tp_bp=8.0,
                sl_bp=-50.0,
            )
            kinds = {t.exit_kind for t in trades}
            self.assertNotIn("TP_FORCE_CROSS", kinds)
            # If a TP-ish exit happened it must be maker
            for t in trades:
                if "TP" in t.exit_kind:
                    self.assertIn(t.exit_kind, ("TP_MAKER_EXIT",))

    def test_sl_always_force_cross(self) -> None:
        chunk = _crash_chunk(300)
        feat = np.zeros(chunk.n)
        feat[2] = 1.0  # long into crash
        trades = simulate_feature_strategy(
            chunk,
            feat,
            horizon_s=120,
            profile=PROFILE_TAKER_ENTRY_MAKER_EXIT,
            tp_bp=1e9,
            sl_bp=-10.0,
            maker_exit_lead_s=0.0,
        )
        self.assertGreater(len(trades), 0)
        sl = [t for t in trades if t.exit_kind == "SL_FORCE_CROSS"]
        self.assertGreater(len(sl), 0)
        for t in sl:
            # forced adverse vs mid path: exit below entry for long
            self.assertLess(t.exit_px, t.entry_px)
            self.assertLess(t.pnl_bp, 0.0)

    def test_taker_entry_pays_cross_cost(self) -> None:
        chunk = _synth_chunk(200)
        feat = np.zeros(chunk.n)
        feat[10] = 1.0
        trades = simulate_feature_strategy(
            chunk,
            feat,
            horizon_s=5,
            profile=PROFILE_TAKER_ENTRY_MAKER_EXIT,
            tp_bp=1e9,
            sl_bp=-1e9,
            maker_exit_lead_s=0.0,
        )
        self.assertGreater(len(trades), 0)
        t = trades[0]
        mid0 = float(chunk.mid[10])
        # BUY entry should be above mid by ~1.5bp
        self.assertGreater(t.entry_px, mid0)
        entry_bp = (t.entry_px - mid0) / mid0 * 1e4
        self.assertAlmostEqual(entry_bp, abs(FORCE_CROSS_SLIP_BP), places=4)

    def test_maker_patient_and_taker_profiles_both_run(self) -> None:
        chunk = _synth_chunk(500)
        feat = np.sign(np.sin(np.arange(chunk.n) / 11.0))
        feat[feat == 0] = 1.0
        a = simulate_feature_strategy(
            chunk, feat, horizon_s=3, profile=PROFILE_MAKER_PATIENT
        )
        b = simulate_feature_strategy(
            chunk, feat, horizon_s=3, profile=PROFILE_TAKER_ENTRY_MAKER_EXIT
        )
        # taker entry should produce >= maker fills typically
        self.assertGreaterEqual(len(b), 1)
        self.assertTrue(all(t.profile == PROFILE_MAKER_PATIENT for t in a))
        self.assertTrue(all(t.profile == PROFILE_TAKER_ENTRY_MAKER_EXIT for t in b))

    def test_defaults_tp_sl_not_self_destruct(self) -> None:
        # 72h sensitivity pass defaults (user_gate + eng_gate)
        self.assertEqual(TP_BP, 8.0)
        self.assertEqual(SL_BP, -20.0)
        self.assertEqual(QUOTE_HOLD_S, 60.0)
        self.assertEqual(FORCE_CROSS_SLIP_BP, -1.5)

    def test_select_passers_cap(self) -> None:
        report = {
            "results": [
                {
                    "feature": "a",
                    "any_oos_pass": True,
                    "horizons": [
                        {
                            "horizon_s": 60,
                            "OOS_pass": True,
                            "OOS": {"leave_top3_net_bp": 10.0},
                        }
                    ],
                },
                {
                    "feature": "b",
                    "any_oos_pass": True,
                    "horizons": [
                        {
                            "horizon_s": 30,
                            "OOS_pass": True,
                            "OOS": {"leave_top3_net_bp": 3.0},
                        }
                    ],
                },
                {
                    "feature": "c",
                    "any_oos_pass": True,
                    "horizons": [
                        {
                            "horizon_s": 10,
                            "OOS_pass": True,
                            "OOS": {"leave_top3_net_bp": 1.0},
                        }
                    ],
                },
            ]
        }
        got = select_stage1_passers(report, max_hyps=2)
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0]["feature"], "a")

    def test_run_stage2_skip_when_no_passers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            report = run_stage2(
                stage1_report={"results": [], "n_passed": 0},
                hours=0.1,
                out_dir=out,
                update_queue=False,
                write_ledger=False,
                chunk=_synth_chunk(50),
            )
            self.assertTrue(report["skipped"])
            self.assertTrue(Path(report["scorecard_path"]).exists())

    def test_run_stage2_emits_both_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            stage1 = {
                "run_id": "testrun",
                "n_passed": 1,
                "results": [
                    {
                        "feature": "print_imbalance_1s",
                        "any_oos_pass": True,
                        "horizons": [
                            {
                                "horizon_s": 10,
                                "OOS_pass": True,
                                "OOS": {"leave_top3_net_bp": 1.0},
                            }
                        ],
                    }
                ],
            }
            report = run_stage2(
                stage1_report=stage1,
                hours=0.1,
                out_dir=td_path,
                update_queue=False,
                write_ledger=False,
                max_hyps=1,
                chunk=_synth_chunk(300),
            )
            profiles = {r.get("profile") for r in report["results"]}
            self.assertIn(PROFILE_MAKER_PATIENT, profiles)
            self.assertIn(PROFILE_TAKER_ENTRY_MAKER_EXIT, profiles)
            for r in report["results"]:
                self.assertIn("WR", r["IS"])
                self.assertIn("WR", r["OOS"])
                self.assertIn("exit_kinds_is", r)
                self.assertIn("exit_kinds_oos", r)
                self.assertIn("exit_reason_is", r)
                self.assertIn("exit_reason_oos", r)
                self.assertIn("p_pnl", r)
                self.assertEqual(r["p_pnl"], r["p_value"])
                self.assertEqual(r["quote_hold_s"], QUOTE_HOLD_S)
                self.assertEqual(r["tp_bp"], TP_BP)
                self.assertEqual(r["sl_bp"], SL_BP)

    def test_dry_run_does_not_append_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ledger = td_path / "experiment_ledger.jsonl"
            ledger.write_text('{"seed":1}\n', encoding="utf-8")
            before = hashlib.sha256(ledger.read_bytes()).hexdigest()
            stage1 = {
                "run_id": "testrun",
                "n_passed": 1,
                "results": [
                    {
                        "feature": "print_imbalance_1s",
                        "any_oos_pass": True,
                        "horizons": [
                            {
                                "horizon_s": 10,
                                "OOS_pass": True,
                                "OOS": {"leave_top3_net_bp": 1.0},
                            }
                        ],
                    }
                ],
            }
            run_stage2(
                stage1_report=stage1,
                hours=0.1,
                out_dir=td_path,
                update_queue=False,
                ledger_path=ledger,
                write_ledger=False,
                max_hyps=1,
                chunk=_synth_chunk(200),
            )
            after = hashlib.sha256(ledger.read_bytes()).hexdigest()
            self.assertEqual(before, after)

    def test_runner_dry_run_flag(self) -> None:
        from scripts.research.tape_feature_lab.runner import main

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ledger = td_path / "experiment_ledger.jsonl"
            ledger.write_text("", encoding="utf-8")
            before = hashlib.sha256(ledger.read_bytes()).hexdigest()
            s1 = {
                "run_id": "r1",
                "n_passed": 0,
                "results": [],
                "scorecard_path": str(td_path / "stage1_scorecard_r1.json"),
            }
            (td_path / "stage1_scorecard_r1.json").write_text(
                json.dumps(s1), encoding="utf-8"
            )
            rc = main(
                [
                    "--stage",
                    "stage2",
                    "--stage1-scorecard",
                    str(td_path / "stage1_scorecard_r1.json"),
                    "--out-dir",
                    str(td_path),
                    "--ledger",
                    str(ledger),
                    "--dry-run",
                    "--no-queue-update",
                    "--hours",
                    "0.1",
                ]
            )
            self.assertEqual(rc, 0)
            after = hashlib.sha256(ledger.read_bytes()).hexdigest()
            self.assertEqual(before, after)

    def test_evaluate_hypothesis_records_is_oos(self) -> None:
        chunk = _synth_chunk(500)
        feat = np.sign(np.sin(np.arange(chunk.n) / 7.0))
        feat[feat == 0] = 1.0
        for profile in (PROFILE_MAKER_PATIENT, PROFILE_TAKER_ENTRY_MAKER_EXIT):
            ev = evaluate_hypothesis(
                chunk, "synth_feat", feat, horizon_s=2, profile=profile
            )
            self.assertIn("IS", ev)
            self.assertIn("OOS", ev)
            self.assertIn("p_value", ev)
            self.assertIn("p_pnl", ev)
            self.assertEqual(ev["p_pnl"], ev["p_value"])
            for key in (
                "N",
                "WR",
                "median_bp",
                "leave_top3_net_bp",
                "PF",
                "maxDD",
                "sum_bp",
            ):
                self.assertIn(key, ev["IS"])
                self.assertIn(key, ev["OOS"])
            self.assertIn("exit_reason_is", ev)
            self.assertIn("exit_reason_oos", ev)
            self.assertIn("OOS_pass", ev)
            self.assertEqual(ev["profile"], profile)
            if int(ev["OOS"]["N"] or 0) < 30:
                self.assertFalse(ev["OOS_pass"])


if __name__ == "__main__":
    unittest.main()
