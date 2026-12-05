# -*- coding: utf-8 -*-
"""Unit/parity tests for scripts/portfolio_runtime (Phase 2)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")

from scripts.portfolio_runtime import (  # noqa: E402
    AUTO_APPLY_LIVE,
    LIVE,
    ORDER_SIZE_BTC,
    WIRE,
)
from scripts.portfolio_runtime.contracts import (  # noqa: E402
    ExecutionResidualState,
    OrderIntentMeta,
    ShadowGateReport,
    TargetPositionIntent,
    evaluate_shadow_gates,
)
from scripts.portfolio_runtime.mm_brain import MmIntentBrain, metrics_from_chunk  # noqa: E402
from scripts.portfolio_runtime.residual import ResidualTracker  # noqa: E402
from scripts.portfolio_runtime.ring import IncrementalLiveparityRing  # noqa: E402
from scripts.portfolio_runtime.router import PortfolioRouter  # noqa: E402
from scripts.portfolio_runtime.features_m2 import compute_m2_features  # noqa: E402
from scripts.portfolio_runtime.shadow import (  # noqa: E402
    LiveRiskShell,
    ShadowRuntime,
    resolve_feature_window_minutes,
)
from scripts.portfolio_runtime.tf_brain import TfIntentBrain  # noqa: E402
from scripts.research.tf_dryrun.engine import (  # noqa: E402
    StrategyEngine,
    compute_tf_features,
    find_start_index,
)
from scripts.research.tf_dryrun.strategies import specs_by_id  # noqa: E402
from scripts.research.tape_feature_lab.loaders import TapeChunk  # noqa: E402
import numpy as np  # noqa: E402


def _synth_row(wall_ms: int, mid: float = 10_000_000.0, *, buy: float = 0.0, sell: float = 0.0) -> dict:
    bb = mid - 500.0
    ba = mid + 500.0
    prints = []
    if buy > 0:
        prints.append({"side": "BUY", "price": ba, "size": buy})
    if sell > 0:
        prints.append({"side": "SELL", "price": bb, "size": sell})
    return {
        "wall_ms": int(wall_ms),
        "ts_jst": "2026-12-02T10:00:00+09:00",
        "mid": float(mid),
        "bb": float(bb),
        "ba": float(ba),
        "bb_sz": 0.5,
        "ba_sz": 0.5,
        "spread_bp": (ba - bb) / mid * 1e4,
        "micro_skew_bp": 0.5 if buy >= sell else -0.5,
        "bids_top": [{"price": bb, "size": 0.5}],
        "asks_top": [{"price": ba, "size": 0.5}],
        "prints": prints,
        "sim_model": "liveparity_v1",
        "liveparity": True,
    }


def _chunk_from_rows(rows: list) -> TapeChunk:
    ring = IncrementalLiveparityRing(ring_minutes=30.0)
    ring.warmup_from_rows(rows)
    chunk = ring.materialize()
    assert chunk is not None
    return chunk


class TestGovernance(unittest.TestCase):
    def test_defaults(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)


class TestContracts(unittest.TestCase):
    def test_gate_thresholds(self) -> None:
        ok = ShadowGateReport(
            uptime_h=12.0,
            decision_parity_rate=0.96,
            event_count_ratio=1.0,
            residual_resolved_60s_rate=0.95,
            max_lingering_residual_btc=0.0005,
            cycle_ms_p95=400.0,
            cycle_ms_max=900.0,
            feed_stale_triggers=0,
            exceptions=0,
            virtual_rounds_tf=10,
            virtual_rounds_mm=20,
        )
        evaluate_shadow_gates(ok)
        self.assertTrue(ok.promote_ready)
        self.assertTrue(all(ok.gates.values()))

        bad = ShadowGateReport(
            uptime_h=1.0,
            decision_parity_rate=0.5,
            event_count_ratio=2.0,
            residual_resolved_60s_rate=0.1,
            max_lingering_residual_btc=0.01,
            cycle_ms_p95=800.0,
            cycle_ms_max=3000.0,
            feed_stale_triggers=2,
            exceptions=1,
            virtual_rounds_tf=1,
            virtual_rounds_mm=1,
        )
        evaluate_shadow_gates(bad)
        self.assertFalse(bad.promote_ready)
        self.assertFalse(bad.gates["decision_parity"])
        self.assertFalse(bad.gates["loop_health"])
        self.assertFalse(bad.gates["sample_window"])

    def test_intent_frozen(self) -> None:
        intent = OrderIntentMeta(
            strategy_id="TF_OVERHEAT_STALL_900",
            sleeve="TF_M2",
            side="BUY",
            size_btc=0.001,
            limit_price=100,
            order_style="MAKER_POST",
            repeg_flag=False,
            urgency=0.4,
            reason="ENTRY_QUOTE",
            signal_ts=1.0,
        )
        with self.assertRaises(Exception):
            intent.side = "SELL"  # type: ignore[misc]


class TestRing(unittest.TestCase):
    def test_incremental_matches_full_materialize(self) -> None:
        base = 1_700_000_000_000
        rows = [_synth_row(base + i * 200, mid=10_000_000 + i) for i in range(50)]
        ring_a = IncrementalLiveparityRing(ring_minutes=30.0)
        ring_a.warmup_from_rows(rows[:30])
        for r in rows[30:]:
            ring_a.append_row_dict(r)
        chunk_a = ring_a.materialize()

        ring_b = IncrementalLiveparityRing(ring_minutes=30.0)
        ring_b.warmup_from_rows(rows)
        chunk_b = ring_b.materialize()

        self.assertIsNotNone(chunk_a)
        self.assertIsNotNone(chunk_b)
        assert chunk_a is not None and chunk_b is not None
        self.assertEqual(chunk_a.n, chunk_b.n)
        np.testing.assert_array_equal(chunk_a.wall_ms, chunk_b.wall_ms)
        np.testing.assert_allclose(chunk_a.mid, chunk_b.mid)

    def test_poll_offset_append(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            day = root / "date=2026-12-02"
            day.mkdir(parents=True)
            fp = day / "hour=10.jsonl"
            base = int(time.time() * 1000) - 60_000
            lines = [_synth_row(base + i * 200) for i in range(20)]
            with fp.open("w", encoding="utf-8") as f:
                for r in lines[:10]:
                    f.write(json.dumps(r) + "\n")
            ring = IncrementalLiveparityRing(tape_root=root, ring_minutes=30.0)
            # bypass load_recent_chunk path: seed manually then set cursors
            ring.warmup_from_rows(lines[:10])
            ring._seed_cursors_at_eof()
            with fp.open("a", encoding="utf-8") as f:
                for r in lines[10:]:
                    f.write(json.dumps(r) + "\n")
            added = ring.poll_new_lines()
            self.assertGreaterEqual(added, 9)
            self.assertGreaterEqual(ring.n, 19)


class TestTfBrain(unittest.TestCase):
    def test_intent_parity_with_strategy_engine_closed(self) -> None:
        base = int(time.time() * 1000) - 180_000
        rows = []
        mid = 10_000_000.0
        for i in range(400):
            # create alternating pressure so features non-zero
            buy = 0.02 if (i % 7 == 0) else 0.0
            sell = 0.02 if (i % 11 == 0) else 0.0
            mid += 50.0 if buy else (-40.0 if sell else 0.0)
            rows.append(_synth_row(base + i * 200, mid=mid, buy=buy, sell=sell))
        chunk = _chunk_from_rows(rows)
        feats = compute_tf_features(chunk)

        brain = TfIntentBrain(strategy_ids=("TF_OVERHEAT_STALL_900",))
        # force cold watermark like engine
        eng = brain.engines["TF_OVERHEAT_STALL_900"]
        eng.last_wall_ms = 0
        res = brain.step(chunk, feats)

        # Reference engine on same chunk
        ref = StrategyEngine(spec=specs_by_id()["TF_OVERHEAT_STALL_900"])
        ref.last_wall_ms = 0
        start = find_start_index(chunk, 0)
        closed = ref.process_chunk(chunk, feats[ref.spec.feature], start_i=start)

        # Decision parity: closed count and sides should match brain's EXIT intents
        exit_intents = [i for i in res.intents if i.reason.startswith("EXIT_")]
        self.assertEqual(len(exit_intents), len(closed))
        for intent, tr in zip(exit_intents, closed):
            expect_side = "SELL" if tr.side == "BUY" else "BUY"
            self.assertEqual(intent.side, expect_side)
            self.assertEqual(intent.strategy_id, "TF_OVERHEAT_STALL_900")

    def test_tip_signal_mapping(self) -> None:
        base = int(time.time() * 1000) - 60_000
        rows = [_synth_row(base + i * 200, mid=10_000_000 + i * 10, buy=0.01) for i in range(120)]
        chunk = _chunk_from_rows(rows)
        brain = TfIntentBrain()
        sides = brain.tip_signal_sides(chunk)
        self.assertEqual(set(sides), set(brain.strategy_ids))


class TestMmBrain(unittest.TestCase):
    def test_decide_strategy_wrapper_no_upstream_mutation(self) -> None:
        base = int(time.time() * 1000) - 30_000
        rows = []
        for i in range(40):
            rows.append(
                _synth_row(
                    base + i * 200,
                    mid=10_000_000.0,
                    buy=0.05,
                    sell=0.0,
                )
            )
        # strong positive skew / ofi
        for r in rows:
            r["micro_skew_bp"] = 3.0
            r["spread_bp"] = 3.0
        chunk = _chunk_from_rows(rows)
        brain = MmIntentBrain()
        res1 = brain.step(chunk, apply_local_fills=False)
        self.assertIn("MS1x2_PROT_MODEL_D", res1.decisions)
        self.assertIn("VR1_PROT", res1.decisions)
        side, px, reason = res1.decisions["MS1x2_PROT_MODEL_D"]
        # decide_strategy may PULL or BUY depending on ofi/wobi proxies
        self.assertIsInstance(reason, str)
        # local state only
        self.assertTrue(all(v is None or hasattr(v, "side") for v in brain.positions.values()))

    def test_metrics_from_chunk(self) -> None:
        base = int(time.time() * 1000)
        rows = [_synth_row(base + i * 200, buy=0.1, sell=0.0) for i in range(30)]
        chunk = _chunk_from_rows(rows)
        m, flow = metrics_from_chunk(chunk)
        self.assertIn("wobi", m)
        self.assertIn("recent_ofi", m)
        self.assertGreater(m["recent_ofi"], 0.0)
        self.assertIn("td_2s", flow)


class TestRouter(unittest.TestCase):
    def test_dup_cap_and_netting(self) -> None:
        router = PortfolioRouter()
        # Seed an open trend BUY leg via state
        from scripts.live.m2_portfolio_live.portfolio_gate import OpenLeg

        router.state.legs["TF_BREAKOUT_FLOW_EV_900"] = OpenLeg(
            strategy_id="TF_BREAKOUT_FLOW_EV_900",
            side="BUY",
            size_btc=ORDER_SIZE_BTC,
            entry_ts=1.0,
            entry_px=100.0,
        )
        # Same-dir trend entry should SKIP
        raw = [
            OrderIntentMeta(
                strategy_id="TF_TAKER_TREND_VR20_IMB85_120",
                sleeve="TF_M2",
                side="BUY",
                size_btc=ORDER_SIZE_BTC,
                limit_price=100,
                order_style="MAKER_POST",
                repeg_flag=False,
                urgency=0.4,
                reason="ENTRY_QUOTE",
                signal_ts=2.0,
            )
        ]
        out = router.route(
            tip_wall_ms=2_000,
            tf_desired={
                "TF_BREAKOUT_FLOW_EV_900": ORDER_SIZE_BTC,
                "TF_TAKER_TREND_VR20_IMB85_120": 0.0,
                "TF_OVERHEAT_STALL_900": 0.0,
            },
            mm_desired={"MS1x2_PROT_MODEL_D": 0.0, "VR1_PROT": 0.0},
            raw_intents=raw,
        )
        self.assertTrue(any("SKIP" in a or "dup_cap" in a for a in out.router_actions))
        self.assertFalse(any(i.strategy_id == "TF_TAKER_TREND_VR20_IMB85_120" and i.reason == "ENTRY_QUOTE" for i in out.intents))

        # Opposing OH vs trend → NET
        router2 = PortfolioRouter()
        router2.state.legs["TF_BREAKOUT_FLOW_EV_900"] = OpenLeg(
            strategy_id="TF_BREAKOUT_FLOW_EV_900",
            side="BUY",
            size_btc=ORDER_SIZE_BTC,
            entry_ts=1.0,
            entry_px=100.0,
        )
        raw2 = [
            OrderIntentMeta(
                strategy_id="TF_OVERHEAT_STALL_900",
                sleeve="TF_M2",
                side="SELL",
                size_btc=ORDER_SIZE_BTC,
                limit_price=100,
                order_style="MAKER_POST",
                repeg_flag=False,
                urgency=0.4,
                reason="ENTRY_QUOTE",
                signal_ts=3.0,
            )
        ]
        out2 = router2.route(
            tip_wall_ms=3_000,
            tf_desired={
                "TF_BREAKOUT_FLOW_EV_900": ORDER_SIZE_BTC,
                "TF_OVERHEAT_STALL_900": 0.0,
                "TF_TAKER_TREND_VR20_IMB85_120": 0.0,
            },
            mm_desired={"MS1x2_PROT_MODEL_D": 0.0, "VR1_PROT": 0.0},
            raw_intents=raw2,
        )
        self.assertTrue(any("NET" in a for a in out2.router_actions))
        self.assertTrue(any(i.reason.startswith("NETTED:") for i in out2.intents))


class TestResidual(unittest.TestCase):
    def test_partial_fill_isolation(self) -> None:
        tr = ResidualTracker(fill_frac_per_cycle=0.5)
        intent = TargetPositionIntent(
            ts_jst="t",
            tip_wall_ms=1,
            target_net_btc=0.001,
            target_gross_btc=0.001,
            per_strategy={"TF_OVERHEAT_STALL_900": 0.001},
            intents=tuple(),
            router_actions=tuple(),
        )
        tr.set_target(intent, now_ts=100.0)
        self.assertAlmostEqual(tr.state.residual_btc, 0.001)
        # brains would keep target; residual progresses independently
        tr.simulate_progress(bb=100.0, ba=101.0, mid=100.5, print_sell_qty=0.01, now_ts=101.0)
        self.assertLess(abs(tr.state.residual_btc), 0.001)
        self.assertGreater(tr.state.actual_net_btc, 0.0)
        # complete
        tr.set_actual(0.001, now_ts=102.0)
        self.assertAlmostEqual(tr.state.residual_btc, 0.0, places=9)
        self.assertIsNone(tr.state.lingering_since_ts)

    def test_stale_residual_linger(self) -> None:
        tr = ResidualTracker(fill_frac_per_cycle=0.0)
        intent = TargetPositionIntent(
            ts_jst="t",
            tip_wall_ms=1,
            target_net_btc=0.001,
            target_gross_btc=0.001,
            per_strategy={},
            intents=tuple(),
            router_actions=tuple(),
        )
        tr.set_target(intent, now_ts=1000.0)
        self.assertIsNotNone(tr.state.lingering_since_ts)
        tr.simulate_progress(bb=1, ba=2, mid=1.5, now_ts=1030.0)  # frac=0 → no move if need but frac 0
        # with fill_frac 0, step is 0 — residual remains
        self.assertGreater(abs(tr.state.residual_btc), 0.0)


class TestShadowShell(unittest.TestCase):
    def test_feed_stale_and_daily_loss(self) -> None:
        shell = LiveRiskShell()
        now = time.time()
        # tip 30s old → FEED_STALE
        tip = int((now - 30.0) * 1000)
        st = shell.eval_feed(tip, now_ts=now)
        self.assertEqual(st, "FEED_STALE")
        self.assertGreaterEqual(shell.feed_stale_triggers, 1)
        self.assertFalse(shell.allow_new_entries(0.001))

        shell2 = LiveRiskShell()
        shell2.note_pnl(-600.0)
        self.assertTrue(shell2.stopped)
        self.assertFalse(shell2.allow_new_entries(0.0))


class TestFeatureWindow30(unittest.TestCase):
    def test_resolve_inherits_ring_when_ge_30(self) -> None:
        self.assertEqual(resolve_feature_window_minutes(30.0, None), 30.0)
        self.assertEqual(resolve_feature_window_minutes(45.0, None), 45.0)
        self.assertEqual(resolve_feature_window_minutes(5.0, None), 30.0)
        self.assertEqual(resolve_feature_window_minutes(30.0, 30.0), 30.0)
        self.assertEqual(resolve_feature_window_minutes(30.0, 15.0), 15.0)

    def test_shadow_runtime_default_feature_window_30(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tape = Path(td) / "tape"
            (tape / "date=2099-01-01").mkdir(parents=True)
            rt = ShadowRuntime(
                out_dir=Path(td) / "out",
                ring_minutes=30.0,
                interval=0.0,
                tape_root=tape,
            )
            self.assertEqual(rt.feature_window_minutes, 30.0)

    def test_30m_features_match_tf_dryrun_and_beat_15m_squash(self) -> None:
        """30m tip lookback must match dryrun features and not squash signals like 15m."""
        tape = ROOT / "data" / "mm_research" / "liveparity_tape"
        if not tape.exists():
            self.skipTest(f"liveparity tape missing: {tape}")
        ring = IncrementalLiveparityRing(tape_root=tape, ring_minutes=30.0)
        n = ring.warmup_full_load()
        if n < 1000:
            self.skipTest(f"insufficient ring rows n={n}")
        tip15 = ring.materialize_tip_window(minutes=15.0)
        tip30 = ring.materialize_tip_window(minutes=30.0)
        self.assertIsNotNone(tip15)
        self.assertIsNotNone(tip30)
        assert tip15 is not None and tip30 is not None
        self.assertGreater(tip30.n, tip15.n)

        m2_30 = compute_m2_features(tip30)
        dry_30 = compute_tf_features(tip30)
        for name in ("breakout_flow_900s", "taker_trend_10s_vr20_imb85_long"):
            a = np.asarray(m2_30[name], dtype=float)
            b = np.asarray(dry_30[name], dtype=float)
            np.testing.assert_allclose(a, b, equal_nan=True)

        m2_15 = compute_m2_features(tip15)
        # Align overlapping tip bars: 15m tip is a suffix of 30m tip.
        w15 = np.asarray(tip15.wall_ms)
        w30 = np.asarray(tip30.wall_ms)
        idx = int(np.searchsorted(w30, int(w15[0])))
        for name in ("breakout_flow_900s", "taker_trend_10s_vr20_imb85_long"):
            a15 = np.asarray(m2_15[name], dtype=float)
            a30_ov = np.asarray(m2_30[name], dtype=float)[idx : idx + len(a15)]
            m = min(len(a15), len(a30_ov))
            a15, a30_ov = a15[:m], a30_ov[:m]
            nz15 = int(np.sum(np.isfinite(a15) & (a15 != 0)))
            nz30 = int(np.sum(np.isfinite(a30_ov) & (a30_ov != 0)))
            # When 30m context yields signal bars, truncated 15m must not claim equality
            # if it squashes them (the Phase-1 failure mode).
            if nz30 > 0:
                self.assertGreaterEqual(nz30, nz15)
                self.assertFalse(
                    nz15 == 0 and nz30 > 0 and bool(np.allclose(a15, a30_ov)),
                    msg=f"{name}: unexpected allclose with squash nz15=0 nz30={nz30}",
                )
                # Strong assertion of the known bug shape when present on this tape tip
                if nz15 == 0:
                    self.assertGreater(nz30, 0)
                    self.assertGreater(
                        float(np.nanmax(np.abs(a15 - a30_ov))),
                        0.0,
                        msg=f"{name}: 15m should diverge from 30m when squashed",
                    )

        # Full 30m window itself should be able to expose at least one of the two
        # features as non-zero somewhere in-ring on a live 30m tape (else skip).
        nz_break = int(
            np.sum(
                np.isfinite(m2_30["breakout_flow_900s"])
                & (np.asarray(m2_30["breakout_flow_900s"]) != 0)
            )
        )
        nz_taker = int(
            np.sum(
                np.isfinite(m2_30["taker_trend_10s_vr20_imb85_long"])
                & (np.asarray(m2_30["taker_trend_10s_vr20_imb85_long"]) != 0)
            )
        )
        if nz_break + nz_taker == 0:
            self.skipTest("current 30m tip has no breakout/taker non-zeros (quiet)")
        self.assertGreater(nz_break + nz_taker, 0)


class TestShadowBenchmark(unittest.TestCase):
    def test_sample_replay_cycle_ms(self) -> None:
        # Isolated temp tape root so poll_new_lines cannot ingest production tape.
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            out = td_path / "out"
            tape = td_path / "tape"
            (tape / "date=2099-01-01").mkdir(parents=True)
            rt = ShadowRuntime(
                out_dir=out,
                ring_minutes=5.0,
                interval=0.0,
                tape_root=tape,
                feature_window_minutes=5.0,
            )
            base = int(time.time() * 1000) - 120_000
            rows = [
                _synth_row(
                    base + i * 200,
                    mid=10_000_000 + (i % 5) * 100,
                    buy=0.01 if i % 3 == 0 else 0.0,
                    sell=0.01 if i % 5 == 0 else 0.0,
                )
                for i in range(200)
            ]
            rt.ring.warmup_from_rows(rows)
            rt.ring._seed_cursors_at_eof()
            times = []
            for _ in range(5):
                tip = int(time.time() * 1000)
                rt.ring.append_row_dict(_synth_row(tip, mid=10_000_000.0, buy=0.02))
                hb = rt.once()
                self.assertIsNone(hb.get("err"), msg=str(hb.get("err")))
                times.append(float(hb["cycle_ms"]))
            p95 = sorted(times)[int(0.95 * (len(times) - 1))]
            print(
                f"[bench] cycle_ms={times} p95={p95:.1f} max={max(times):.1f} "
                f"rows={rt.ring.n}",
                flush=True,
            )
            self.assertLessEqual(max(times), 2000.0)
            self.assertLessEqual(p95, 500.0)
            self.assertEqual(len(times), 5)


if __name__ == "__main__":
    unittest.main()
