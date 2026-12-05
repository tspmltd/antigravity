#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shadow Pull + MS2 Active Pull (safety valves) tests."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from antigravity.quant_pipeline.ms_queue_observe import (
    ACTIVE_PULL,
    KEEP_RESTING,
    RESTING_OFI_INVERT,
    SHADOW_PULL,
    SHADOW_PULL_OFI_MAX,
    MsQueueObserve,
    is_resting_toxic,
)


class TestMsQueueObserve(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.rows = []

        def _append(path, row):
            self.rows.append((str(path), dict(row)))

        self.obs = MsQueueObserve(
            lane="TEST_MS",
            append_fn=_append,
            shadow_path=self.tmp / "shadow_pull.jsonl",
            audit_path=self.tmp / "audit.jsonl",
            iso_fn=lambda: "TS",
            log_fn=lambda _m: None,
        )

    def test_shadow_pull_records_but_does_not_claim_cancel(self):
        self.obs.on_post_buy(
            now=100.0,
            px=1.0,
            working_id="W1",
            m={"recent_ofi": 0.05, "wobi": 0.4, "spread_bp": 2.0},
        )
        fired = self.obs.on_resting_tick(
            now=105.0,
            m={"recent_ofi": -0.02, "wobi": 0.1},
            quote_side="buy",
        )
        self.assertTrue(fired)
        self.assertEqual(self.obs.shadow_events, 1)
        self.assertFalse(
            self.obs.on_resting_tick(
                now=106.0,
                m={"recent_ofi": -0.05, "wobi": 0.0},
                quote_side="buy",
            )
        )
        shadow_rows = [r for _p, r in self.rows if r.get("event") == "SHADOW_PULL"]
        self.assertEqual(len(shadow_rows), 2)
        self.assertTrue(all(r["observe_only"] for r in shadow_rows))
        self.assertTrue(all(r["would_cancel"] for r in shadow_rows))
        self.assertTrue(all(not r["did_cancel"] for r in shadow_rows))
        self.assertEqual(shadow_rows[0]["rule"], f"ofi<={SHADOW_PULL_OFI_MAX}")

    def test_post_and_fill_features_are_separated(self):
        self.obs.on_post_buy(
            now=1.0,
            px=100.0,
            working_id="W2",
            m={"recent_ofi": 0.08, "wobi": 0.55, "spread_bp": 1.8},
        )
        self.obs.on_resting_tick(
            now=4.0, m={"recent_ofi": -0.01, "wobi": 0.2}, quote_side="buy"
        )
        fields = self.obs.on_fill_buy(
            now=5.0, m={"recent_ofi": -0.03, "wobi": 0.05, "spread_bp": 2.2}
        )
        self.assertEqual(fields["post_ofi"], 0.08)
        self.assertEqual(fields["post_wobi"], 0.55)
        self.assertEqual(fields["fill_ofi"], -0.03)
        self.assertEqual(fields["fill_wobi"], 0.05)
        self.assertAlmostEqual(fields["d_ofi"], -0.11, places=4)
        self.assertTrue(fields["shadow_pulled"])
        self.assertEqual(fields["queue_wait_s"], 4.0)
        frozen = self.obs.consume_filled_ledger_fields()
        self.assertEqual(frozen["post_ofi"], 0.08)
        self.assertEqual(frozen["fill_ofi"], -0.03)
        self.assertEqual(self.obs.consume_filled_ledger_fields(), {})

    def test_positive_ofi_does_not_shadow_pull(self):
        self.obs.on_post_buy(
            now=1.0, px=1.0, working_id="W3", m={"recent_ofi": 0.1, "wobi": 0.5}
        )
        self.assertFalse(
            self.obs.on_resting_tick(
                now=2.0, m={"recent_ofi": 0.01, "wobi": 0.4}, quote_side="buy"
            )
        )
        self.assertEqual(self.obs.shadow_events, 0)

    def test_cancel_clears_open_episode_without_fill_fields(self):
        self.obs.on_post_buy(
            now=1.0, px=1.0, working_id="W4", m={"recent_ofi": 0.1, "wobi": 0.5}
        )
        self.obs.on_resting_tick(
            now=2.0, m={"recent_ofi": -0.02, "wobi": 0.1}, quote_side="buy"
        )
        self.obs.on_cancel_clear(why="edge_invert")
        self.assertEqual(self.obs.consume_filled_ledger_fields(), {})
        self.assertFalse(self.obs.active())


class TestMs2ActivePullSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.rows: list = []

        def _append(path, row):
            self.rows.append((str(path), dict(row)))

        self.obs = MsQueueObserve(
            lane="MS2_WOBI_HONEST",
            active_pull=True,
            append_fn=_append,
            shadow_path=self.tmp / "shadow_pull.jsonl",
            audit_path=self.tmp / "audit.jsonl",
            iso_fn=lambda: "TS",
            log_fn=lambda _m: None,
        )

    def test_protect_window_keeps_mild_toxic(self):
        self.obs.on_post_buy(
            now=10.0, px=1.0, working_id="A1", m={"recent_ofi": 0.1, "wobi": 0.5}
        )
        # wait=1s, ofi=-0.05 (> -0.20) → keep
        d = self.obs.evaluate_resting_order(
            now=11.0, m={"recent_ofi": -0.05, "wobi": 0.2}, quote_side="buy"
        )
        self.assertEqual(d, KEEP_RESTING)
        self.assertEqual(self.obs.active_pull_events, 0)

    def test_protect_window_allows_extreme_toxic(self):
        self.obs.on_post_buy(
            now=10.0, px=1.0, working_id="A2", m={"recent_ofi": 0.1, "wobi": 0.5}
        )
        d = self.obs.evaluate_resting_order(
            now=11.5, m={"recent_ofi": -0.25, "wobi": 0.0}, quote_side="buy"
        )
        self.assertEqual(d, ACTIVE_PULL)
        self.assertEqual(self.obs.active_pull_events, 1)
        rows = [r for _p, r in self.rows if r.get("event") == RESTING_OFI_INVERT]
        self.assertEqual(len(rows), 2)  # shadow_path + audit
        self.assertTrue(all(r["did_cancel"] for r in rows))
        self.assertTrue(all(not r["observe_only"] for r in rows))

    def test_after_protect_ofi_le0_active_pulls(self):
        self.obs.on_post_buy(
            now=10.0, px=1.0, working_id="A3", m={"recent_ofi": 0.1, "wobi": 0.5}
        )
        d = self.obs.evaluate_resting_order(
            now=13.0, m={"recent_ofi": -0.01, "wobi": 0.1}, quote_side="buy"
        )
        self.assertEqual(d, ACTIVE_PULL)
        self.assertTrue(self.obs._ep.active_pulled)  # type: ignore[union-attr]
        self.assertEqual(self.obs._ep.active_pull_reason, RESTING_OFI_INVERT)  # type: ignore[union-attr]

    def test_is_resting_toxic_helper(self):
        self.assertFalse(is_resting_toxic(ofi=-0.05, wait_s=1.0, apply_protect=True))
        self.assertTrue(is_resting_toxic(ofi=-0.25, wait_s=1.0, apply_protect=True))
        self.assertTrue(is_resting_toxic(ofi=-0.01, wait_s=3.0, apply_protect=True))
        # Shadow (no protect): mild negative fires immediately.
        self.assertTrue(is_resting_toxic(ofi=-0.01, wait_s=0.5, apply_protect=False))

    def test_ms1_shadow_mode_unchanged_mild_early(self):
        obs = MsQueueObserve(
            lane="MS1",
            active_pull=False,
            append_fn=lambda _p, r: self.rows.append(("x", r)),
            shadow_path=self.tmp / "s.jsonl",
            audit_path=self.tmp / "a.jsonl",
            iso_fn=lambda: "TS",
            log_fn=lambda _m: None,
        )
        obs.on_post_buy(
            now=1.0, px=1.0, working_id="S1", m={"recent_ofi": 0.1, "wobi": 0.4}
        )
        d = obs.evaluate_resting_order(
            now=2.0, m={"recent_ofi": -0.01, "wobi": 0.1}, quote_side="buy"
        )
        self.assertEqual(d, SHADOW_PULL)


if __name__ == "__main__":
    unittest.main()
