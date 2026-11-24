# -*- coding: utf-8 -*-
"""Unit tests for tape_feature_lab Stage1 (no experiment_ledger writes)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from scripts.research.tape_feature_lab.features import compute_all_features, list_plugins
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.queue_io import QueueItem, read_queue, upsert_queue_item
from scripts.research.tape_feature_lab.schema import (
    TapeSchemaError,
    assert_no_leak_feature_name,
    validate_tape_row,
)
from scripts.research.tape_feature_lab.stage1_ic import (
    evaluate_feature_horizon,
    score_pnls,
    time_split_mask,
    virtual_trade_pnls,
)


def _synth_chunk(n: int = 400, seed: int = 0) -> TapeChunk:
    rng = np.random.default_rng(seed)
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = 10_000_000.0 + np.cumsum(rng.normal(0, 50, size=n))
    return TapeChunk(
        wall_ms=wall,
        mid=mid.astype(np.float64),
        bb=mid - 100,
        ba=mid + 100,
        bb_sz=np.full(n, 0.01),
        ba_sz=np.full(n, 0.01),
        spread_bp=np.full(n, 1.5),
        micro_skew_bp=rng.normal(0, 0.5, size=n),
        bid_depth5=np.abs(rng.normal(0.2, 0.05, size=n)),
        ask_depth5=np.abs(rng.normal(0.2, 0.05, size=n)),
        print_buy_qty=np.abs(rng.normal(0.01, 0.005, size=n)),
        print_sell_qty=np.abs(rng.normal(0.01, 0.005, size=n)),
        print_buy_n=rng.integers(0, 3, size=n).astype(np.float64),
        print_sell_n=rng.integers(0, 3, size=n).astype(np.float64),
        path="synth",
        n=n,
    )


class TestTapeFeatureLabStage1(unittest.TestCase):
    def test_schema_fail_loud_missing_key(self) -> None:
        row = {
            "wall_ms": 1,
            "ts_jst": "2026-11-24T00:00:00+09:00",
            "bb": 1.0,
            "ba": 2.0,
            "mid": 1.5,
            "bb_sz": 0.1,
            "ba_sz": 0.1,
            "spread_bp": 1.0,
            # micro_skew_bp missing
            "bids_top": [{"price": 1.0, "size": 0.1}] * 5,
            "asks_top": [{"price": 2.0, "size": 0.1}] * 5,
            "prints": [],
        }
        with self.assertRaises(TapeSchemaError):
            validate_tape_row(row)

    def test_schema_ok_minimal(self) -> None:
        row = {
            "wall_ms": 1795208400164,
            "ts_jst": "2026-11-21T06:00:00.164597+09:00",
            "bb": 100.0,
            "ba": 101.0,
            "mid": 100.5,
            "bb_sz": 0.1,
            "ba_sz": 0.2,
            "spread_bp": 1.0,
            "micro_skew_bp": 0.1,
            "bids_top": [{"price": 100.0, "size": 0.1}] * 5,
            "asks_top": [{"price": 101.0, "size": 0.1}] * 5,
            "prints": [{"side": "BUY", "price": 101.0, "size": 0.01}],
        }
        out = validate_tape_row(row)
        self.assertEqual(out["prints"][0]["side"], "BUY")

    def test_leak_feature_name_rejected(self) -> None:
        with self.assertRaises(TapeSchemaError):
            assert_no_leak_feature_name("fwd_max_drop_bp_2s")
        with self.assertRaises(TapeSchemaError):
            assert_no_leak_feature_name("label_hardstop_proxy")
        with self.assertRaises(TapeSchemaError):
            assert_no_leak_feature_name("future_ret")

    def test_plugins_registered_and_leak_free(self) -> None:
        names = list_plugins()
        self.assertGreaterEqual(len(names), 5)
        chunk = _synth_chunk(80)
        feats = compute_all_features(chunk)
        self.assertGreaterEqual(len(feats), 5)
        for k in feats:
            assert_no_leak_feature_name(k)
            self.assertEqual(feats[k].shape[0], chunk.n)

    def test_time_split_no_leakage(self) -> None:
        wall = np.arange(100, dtype=np.int64) * 200
        is_m, oos_m = time_split_mask(wall)
        if is_m.any() and oos_m.any():
            self.assertLess(int(wall[is_m].max()), int(wall[oos_m].min()))

    def test_n_lt_30_never_pass(self) -> None:
        n = 40
        feat = np.ones(n)
        mid = 1000.0 + np.arange(n, dtype=np.float64)
        wall = np.arange(n, dtype=np.int64) * 200
        # tiny window → few OOS samples with forward horizon
        ev = evaluate_feature_horizon(feat, mid, wall, horizon_s=300)
        # With n=40 and 300s horizon (~1500 steps) forward is empty → N=0 → not pass
        self.assertFalse(ev["OOS_pass"])
        self.assertLess(ev["OOS"]["N"], 30)

    def test_score_pnls_full_fields(self) -> None:
        sc = score_pnls([1.0, 2.0, -0.5, 3.0, -1.0])
        for k in ("N", "median_bp", "leave_top3_net_bp", "PF", "maxDD", "sum_bp"):
            self.assertIn(k, sc)
        self.assertEqual(sc["N"], 5)

    def test_virtual_trade_applies_cost(self) -> None:
        feat = np.array([1.0, -1.0, 1.0])
        fwd = np.array([2.0, 2.0, 2.0])
        pnl = virtual_trade_pnls(feat, fwd, cost_bp=-1.5)
        # side=+1 → 2-1.5=0.5; side=-1 → -2-1.5=-3.5
        self.assertAlmostEqual(float(pnl[0]), 0.5)
        self.assertAlmostEqual(float(pnl[1]), -3.5)

    def test_queue_upsert_only_queue_section(self) -> None:
        text = """# Research Backlog — Tape Feature Discovery Queue

Updated: 2026-11-24T00:00:00+09:00

## Queue

## Next
1. keep-me

## Frozen locks
- lock-a
"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "research_backlog.md"
            p.write_text(text, encoding="utf-8")
            upsert_queue_item(
                QueueItem(id="TF_TEST", status="fail", feat="x", note="n"),
                backlog_path=p,
            )
            body = p.read_text(encoding="utf-8")
            self.assertIn("## Next", body)
            self.assertIn("1. keep-me", body)
            self.assertIn("## Frozen locks", body)
            self.assertIn("lock-a", body)
            qs = read_queue(p)
            self.assertEqual(len(qs), 1)
            self.assertEqual(qs[0].id, "TF_TEST")
            self.assertEqual(qs[0].status, "fail")

    def test_runner_stage2_requires_scorecard(self) -> None:
        from scripts.research.tape_feature_lab.runner import main

        rc = main(["--stage", "stage2", "--hours", "1", "--no-queue-update", "--dry-run"])
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
