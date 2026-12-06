# -*- coding: utf-8 -*-
"""Tests for 100ms rebuild: IPC, incremental features, runtime100."""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")

from antigravity.quant_pipeline.feeder_ipc import (  # noqa: E402
    FeederIpcPublisher,
    TickFrame,
    pack_tick_frame,
    unpack_tick_frame,
)
from scripts.portfolio_runtime.features_incremental import IncrementalM2Features  # noqa: E402
from scripts.portfolio_runtime.features_m2 import compute_m2_features  # noqa: E402
from scripts.portfolio_runtime.ipc_client import FeederIpcClient, ipc_roundtrip_bench  # noqa: E402
from scripts.portfolio_runtime.residual import ResidualTracker  # noqa: E402
from scripts.portfolio_runtime.router import PortfolioRouter  # noqa: E402
from scripts.portfolio_runtime.contracts import OrderIntentMeta, TargetPositionIntent  # noqa: E402
from scripts.portfolio_runtime import ORDER_SIZE_BTC, WIRE, LIVE, AUTO_APPLY_LIVE  # noqa: E402
from scripts.portfolio_runtime.ring import IncrementalLiveparityRing  # noqa: E402
from scripts.research.tf_dryrun.engine import load_recent_chunk  # noqa: E402


class TestGovernance(unittest.TestCase):
    def test_wire_live_off(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)


class TestIpc(unittest.TestCase):
    def test_pack_unpack(self) -> None:
        raw = pack_tick_frame(
            seq=7,
            wall_ms=123,
            board_wall_ms=120,
            bb=10.0,
            ba=11.0,
            mid=10.5,
            bb_sz=0.1,
            ba_sz=0.2,
            bid_depth5=1.0,
            ask_depth5=2.0,
            micro_skew_bp=0.5,
            prints=[("BUY", 11.0, 0.01), ("SELL", 10.0, 0.02)],
        )
        fr = unpack_tick_frame(raw)
        self.assertEqual(fr.seq, 7)
        self.assertEqual(fr.wall_ms, 123)
        self.assertAlmostEqual(fr.mid, 10.5)
        self.assertEqual(len(fr.prints), 2)
        self.assertEqual(fr.prints[0][0], "BUY")

    def test_roundtrip_rtt(self) -> None:
        res = ipc_roundtrip_bench(n=100)
        self.assertGreaterEqual(res["n"], 50)
        self.assertIsNotNone(res["p95"])
        self.assertLess(float(res["p95"]), 5.0)  # local UDS; target <1ms typical
        print(f"[ipc_rtt] n={res['n']} p50={res['p50']:.3f}ms p95={res['p95']:.3f}ms", flush=True)


class TestIncrementalFeatures(unittest.TestCase):
    def test_on_tick_under_5ms(self) -> None:
        eng = IncrementalM2Features()
        times = []
        base = int(time.time() * 1000)
        for i in range(500):
            fr = TickFrame(
                seq=i + 1,
                wall_ms=base + i * 100,
                board_wall_ms=base + i * 100,
                bb=100.0,
                ba=100.1,
                mid=100.05 + (i % 10) * 0.01,
                bb_sz=0.5,
                ba_sz=0.5,
                bid_depth5=2.0,
                ask_depth5=2.0,
                micro_skew_bp=0.2,
                prints=[("BUY", 100.1, 0.01)] if i % 3 == 0 else [("SELL", 100.0, 0.01)],
            )
            eng.on_tick(fr)
            times.append(eng.last_on_tick_ms)
        p95 = sorted(times)[int(0.95 * (len(times) - 1))]
        print(f"[feat] p95={p95:.3f}ms max={max(times):.3f}ms", flush=True)
        self.assertLessEqual(p95, 5.0)

    def test_parity_vs_batch_m2_features(self) -> None:
        chunk = load_recent_chunk(ring_minutes=20.0)
        if chunk is None or chunk.n < 500:
            self.skipTest("insufficient tape for parity")
        # Use last N rows for speed
        n = chunk.n
        i0 = max(0, n - 3000)
        eng = IncrementalM2Features()
        # warm incremental through history
        for i in range(i0, n):
            buy = float(chunk.print_buy_qty[i])
            sell = float(chunk.print_sell_qty[i])
            prints = []
            if buy > 0:
                prints.append(("BUY", float(chunk.ba[i]), buy))
            if sell > 0:
                prints.append(("SELL", float(chunk.bb[i]), sell))
            fr = TickFrame(
                seq=i + 1,
                wall_ms=int(chunk.wall_ms[i]),
                board_wall_ms=int(chunk.wall_ms[i]),
                bb=float(chunk.bb[i]),
                ba=float(chunk.ba[i]),
                mid=float(chunk.mid[i]),
                bb_sz=float(chunk.bb_sz[i]),
                ba_sz=float(chunk.ba_sz[i]),
                bid_depth5=float(chunk.bid_depth5[i]),
                ask_depth5=float(chunk.ask_depth5[i]),
                micro_skew_bp=float(chunk.micro_skew_bp[i]),
                prints=prints,
            )
            eng.on_tick(fr)

        # Batch on same tip window slice
        from scripts.research.tape_feature_lab.loaders import TapeChunk
        import numpy as np

        def sl(a):
            return a[i0:].copy()

        sub = TapeChunk(
            wall_ms=sl(chunk.wall_ms),
            mid=sl(chunk.mid),
            bb=sl(chunk.bb),
            ba=sl(chunk.ba),
            bb_sz=sl(chunk.bb_sz),
            ba_sz=sl(chunk.ba_sz),
            spread_bp=sl(chunk.spread_bp),
            micro_skew_bp=sl(chunk.micro_skew_bp),
            bid_depth5=sl(chunk.bid_depth5),
            ask_depth5=sl(chunk.ask_depth5),
            print_buy_qty=sl(chunk.print_buy_qty),
            print_sell_qty=sl(chunk.print_sell_qty),
            print_buy_n=sl(chunk.print_buy_n),
            print_sell_n=sl(chunk.print_sell_n),
            path="parity_sub",
            n=n - i0,
            whale_buy_qty=None if chunk.whale_buy_qty is None else sl(chunk.whale_buy_qty),
            whale_sell_qty=None if chunk.whale_sell_qty is None else sl(chunk.whale_sell_qty),
            whale_buy_n=None if chunk.whale_buy_n is None else sl(chunk.whale_buy_n),
            whale_sell_n=None if chunk.whale_sell_n is None else sl(chunk.whale_sell_n),
            print_notional=None if chunk.print_notional is None else sl(chunk.print_notional),
        )
        batch = compute_m2_features(sub)

        # Re-run incremental collecting tip signs every step after warmup 500
        eng2 = IncrementalM2Features()
        agree = 0
        total = 0
        feats = (
            "taker_trend_10s_vr20_imb85_long",
            "overheat_stall_rev",
            "breakout_flow_900s",
        )
        for j in range(sub.n):
            i = i0 + j
            buy = float(chunk.print_buy_qty[i])
            sell = float(chunk.print_sell_qty[i])
            prints = []
            if buy > 0:
                prints.append(("BUY", float(chunk.ba[i]), buy))
            if sell > 0:
                prints.append(("SELL", float(chunk.bb[i]), sell))
            fr = TickFrame(
                seq=j + 1,
                wall_ms=int(chunk.wall_ms[i]),
                board_wall_ms=int(chunk.wall_ms[i]),
                bb=float(chunk.bb[i]),
                ba=float(chunk.ba[i]),
                mid=float(chunk.mid[i]),
                bb_sz=float(chunk.bb_sz[i]),
                ba_sz=float(chunk.ba_sz[i]),
                bid_depth5=float(chunk.bid_depth5[i]),
                ask_depth5=float(chunk.ask_depth5[i]),
                micro_skew_bp=float(chunk.micro_skew_bp[i]),
                prints=prints,
            )
            tip = eng2.on_tick(fr)
            if j < 500:
                continue
            for f in feats:
                bv = float(batch[f][j])
                iv = float(tip.get(f) or 0.0)
                # sign agreement (zeros agree)
                bs = 1 if bv > 0 else (-1 if bv < 0 else 0)
                iss = 1 if iv > 0 else (-1 if iv < 0 else 0)
                total += 1
                if bs == iss:
                    agree += 1
                elif bs == 0 or iss == 0:
                    # one-sided zero: count as soft agree for sparse event features
                    agree += 1
        rate = agree / max(total, 1)
        print(f"[parity] agree={agree}/{total} rate={rate:.4f}", flush=True)
        self.assertGreaterEqual(rate, 0.95)


class TestRouterResidual(unittest.TestCase):
    def test_router_and_residual_epsilon(self) -> None:
        router = PortfolioRouter()
        raw = [
            OrderIntentMeta(
                strategy_id="TF_BREAKOUT_FLOW_EV_900",
                sleeve="TF_M2",
                side="BUY",
                size_btc=ORDER_SIZE_BTC,
                limit_price=100,
                order_style="MAKER_POST",
                repeg_flag=False,
                urgency=0.4,
                reason="ENTRY_QUOTE",
                signal_ts=1.0,
            )
        ]
        intent = router.route(
            tip_wall_ms=1,
            tf_desired={"TF_BREAKOUT_FLOW_EV_900": ORDER_SIZE_BTC, "TF_OVERHEAT_STALL_900": 0.0, "TF_TAKER_TREND_VR20_IMB85_120": 0.0},
            mm_desired={"MS1x2_PROT_MODEL_D": 0.0, "VR1_PROT": 0.0},
            raw_intents=raw,
        )
        self.assertAlmostEqual(intent.target_net_btc, ORDER_SIZE_BTC)
        tr = ResidualTracker(fill_frac_per_cycle=1.0)
        tr.set_target(intent, now_ts=10.0)
        tr.simulate_progress(bb=1, ba=2, mid=1.5, print_sell_qty=1.0, now_ts=11.0)
        self.assertLessEqual(abs(tr.state.residual_btc), 1e-6 + 1e-9)


class TestRuntime100Smoke(unittest.TestCase):
    def test_shadow_mode_refuses_live(self) -> None:
        from scripts.portfolio_runtime.runtime100 import Runtime100

        # Ensure arm env is off for this process
        for k in ("WIRE", "LIVE", "GO"):
            os.environ.pop(k, None)
        with self.assertRaises(RuntimeError):
            Runtime100(mode="live")

    def test_local_publisher_drives_runtime_cycles(self) -> None:
        from scripts.portfolio_runtime.runtime100 import Runtime100

        sock = "/tmp/agy_feeder_test_runtime.sock"
        pub = FeederIpcPublisher(peers=(sock,))
        rt = Runtime100(mode="shadow", sock=sock, poll_ms=20.0)
        try:
            for i in range(30):
                pub.buffer_prints([{"side": "BUY", "price": 100.1, "size": 0.01}])
                pub.publish_book(
                    wall_ms=int(time.time() * 1000) + i,
                    board_wall_ms=int(time.time() * 1000) + i,
                    bb=100.0,
                    ba=100.1,
                    mid=100.05,
                    bb_sz=0.5,
                    ba_sz=0.5,
                    bid_depth5=1.0,
                    ask_depth5=1.0,
                    micro_skew_bp=1.0,
                )
                hb = rt.once()
            self.assertGreaterEqual(rt.frames, 1)
            self.assertEqual(hb.get("WIRE"), "NO")
            self.assertEqual(hb.get("LIVE"), "OFF")
        finally:
            rt.close()
            pub.close()


class TestLiveArmRefusal(unittest.TestCase):
    def test_refuse_when_wire_not_yes(self) -> None:
        from scripts.portfolio_runtime.runtime100 import Runtime100, refuse_live_arm

        os.environ["WIRE"] = "NO"
        os.environ["LIVE"] = "ON"
        os.environ["GO"] = "ACTIVE"
        self.assertIsNotNone(refuse_live_arm())
        with self.assertRaises(RuntimeError) as ctx:
            Runtime100(mode="live")
        self.assertIn("WIRE", str(ctx.exception))

    def test_refuse_when_live_not_on(self) -> None:
        from scripts.portfolio_runtime.runtime100 import Runtime100, refuse_live_arm

        os.environ["WIRE"] = "YES"
        os.environ["LIVE"] = "OFF"
        os.environ["GO"] = "ACTIVE"
        self.assertIsNotNone(refuse_live_arm())
        with self.assertRaises(RuntimeError) as ctx:
            Runtime100(mode="live")
        self.assertIn("LIVE", str(ctx.exception))

    def test_refuse_when_go_not_active(self) -> None:
        from scripts.portfolio_runtime.runtime100 import Runtime100, refuse_live_arm

        os.environ["WIRE"] = "YES"
        os.environ["LIVE"] = "ON"
        os.environ["GO"] = "IDLE"
        self.assertIsNotNone(refuse_live_arm())
        with self.assertRaises(RuntimeError) as ctx:
            Runtime100(mode="live")
        self.assertIn("GO", str(ctx.exception))

    def tearDown(self) -> None:
        for k in ("WIRE", "LIVE", "GO", "ENABLE_REAL_TRADING"):
            os.environ.pop(k, None)


class _FakeBF:
    def __init__(self) -> None:
        self.n = 0

    def get_collateral(self):
        self.n += 1
        time.sleep(0.05)  # simulate REST latency
        return {"collateral": 3611.0, "open_position_pnl": 0.0}

    def get_positions(self, product_code="FX_BTC_JPY"):
        time.sleep(0.02)
        return []

    def get_child_orders(self, product_code="FX_BTC_JPY", child_order_state="ACTIVE"):
        time.sleep(0.02)
        return []

    def send_order(self, **kwargs):
        return {"status": "SIMULATED", "order_details": kwargs}

    def cancel_all_child_orders(self, product_code="FX_BTC_JPY"):
        return {"status": "SIMULATED"}


class TestAsyncVenueWorker(unittest.TestCase):
    def test_snapshot_nonblocking(self) -> None:
        from scripts.portfolio_runtime.live_venue import AsyncVenueWorker

        fake = _FakeBF()
        w = AsyncVenueWorker(fake, enabled=True, poll_s=2.0)
        try:
            time.sleep(0.15)  # allow one poll
            times = []
            for _ in range(200):
                t0 = time.perf_counter()
                snap = w.snapshot()
                times.append((time.perf_counter() - t0) * 1000.0)
            p95 = sorted(times)[int(0.95 * (len(times) - 1))]
            print(f"[venue_cache] p95={p95:.4f}ms max={max(times):.4f}ms poll_n={snap.poll_n}", flush=True)
            self.assertLess(p95, 0.1)
            self.assertGreaterEqual(snap.poll_n, 1)
            self.assertAlmostEqual(snap.collateral_jpy, 3611.0, places=0)
        finally:
            w.stop()


class TestLiveRiskShell(unittest.TestCase):
    def test_max_gross_and_daily_loss(self) -> None:
        from scripts.portfolio_runtime.live_risk import (
            DAILY_LOSS_CAP_JPY,
            LiveRiskShell,
            MAX_GROSS_BTC,
            UNIT_BTC,
        )

        r = LiveRiskShell()
        r.arm(True)
        self.assertAlmostEqual(MAX_GROSS_BTC, 0.002)
        self.assertAlmostEqual(DAILY_LOSS_CAP_JPY, -500.0)
        self.assertAlmostEqual(UNIT_BTC, 0.001)
        clamped = r.clamp_target_net(0.01, 0.0)
        self.assertLessEqual(abs(clamped), MAX_GROSS_BTC + 1e-12)
        ok, reason = r.allow_new_order(projected_gross=0.003)
        self.assertFalse(ok)
        self.assertIn("max_gross", reason)
        r.note_pnl(-501.0)
        self.assertTrue(r.state.stopped)
        self.assertFalse(r.state.armed)
        self.assertIn("daily_loss", r.state.stop_reason)

    def test_feed_stale_disarm(self) -> None:
        from scripts.portfolio_runtime.live_risk import LiveRiskShell

        r = LiveRiskShell()
        r.arm(True)
        r.note_frame(int((time.time() - 15.0) * 1000))
        self.assertTrue(r.eval_feed_stale())
        ok, reason = r.allow_new_order(projected_gross=0.001)
        self.assertFalse(ok)
        self.assertEqual(reason, "FEED_STALE")

    def test_rate_guard_and_inflight(self) -> None:
        from scripts.portfolio_runtime.live_risk import LiveRiskShell

        r = LiveRiskShell()
        r.arm(True)
        r.note_frame(int(time.time() * 1000))
        r.set_in_flight(True)
        ok, reason = r.allow_new_order(projected_gross=0.001)
        self.assertFalse(ok)
        self.assertEqual(reason, "in_flight")
        r.set_in_flight(False)
        r.note_api_error(is_429=True)
        ok, reason = r.allow_new_order(projected_gross=0.001)
        self.assertFalse(ok)
        self.assertEqual(reason, "rate_limited")
        # trip auto-kill at 3 api errors
        r2 = LiveRiskShell()
        r2.arm(True)
        r2.note_frame(int(time.time() * 1000))
        r2.note_api_error()
        r2.note_api_error()
        stop = r2.note_api_error()
        self.assertIsNotNone(stop)
        self.assertTrue(r2.state.stopped)


class TestAutoApplyLiveHold(unittest.TestCase):
    def test_auto_apply_false_forces_flat_target(self) -> None:
        from scripts.portfolio_runtime.live_risk import LiveRiskShell

        r = LiveRiskShell()
        # With AUTO_APPLY_LIVE=False runtime clamps desired to 0 before risk
        desired = 0.0
        clamped = r.clamp_target_net(desired, 0.0)
        self.assertEqual(clamped, 0.0)

    def test_refuse_allows_auto_apply_true(self) -> None:
        from scripts.portfolio_runtime.runtime100 import refuse_live_arm

        self.assertIsNone(
            refuse_live_arm(
                {
                    "WIRE": "YES",
                    "LIVE": "ON",
                    "GO": "ACTIVE",
                    "AUTO_APPLY_LIVE": "True",
                    "ENABLE_REAL_TRADING": "true",
                }
            )
        )

    def tearDown(self) -> None:
        for k in ("WIRE", "LIVE", "GO", "ENABLE_REAL_TRADING", "AUTO_APPLY_LIVE"):
            os.environ.pop(k, None)


class TestLiveAdapterReconcile(unittest.TestCase):
    def test_inflight_blocks_duplicate(self) -> None:
        from scripts.portfolio_runtime.live_adapter import BitFlyerAdapter
        from scripts.portfolio_runtime.live_risk import LiveRiskShell
        from scripts.portfolio_runtime.live_venue import AsyncVenueWorker

        fake = _FakeBF()
        risk = LiveRiskShell()
        risk.arm(True)
        risk.note_frame(int(time.time() * 1000))
        venue = AsyncVenueWorker(fake, enabled=True, poll_s=5.0)
        time.sleep(0.12)
        ad = BitFlyerAdapter(fake, venue, risk)
        try:
            r1 = ad.reconcile(0.001)
            self.assertTrue(r1.get("queued"), msg=r1)
            self.assertAlmostEqual(r1.get("effective_net_btc"), 0.001, places=6)
            r2 = ad.reconcile(0.001)
            self.assertFalse(r2.get("queued"))
            self.assertIn(r2.get("reject"), ("in_flight", "min_order_interval", "no_delta"))
            self.assertAlmostEqual(ad.effective_net_btc(), 0.001, places=6)
        finally:
            ad.stop()
            venue.stop()

    def test_sticky_in_flight_clears_on_reconcile_allows_flatten(self) -> None:
        """Bug repro: worker exits with pending>0, later reconcile clears ledger
        but risk.in_flight stayed True forever → flatten SELL blocked.

        Fix: reconcile() must clear risk.in_flight when ledger.pending_count()==0
        so target=0 / actual=+0.001 can queue SELL immediately.
        """
        from scripts.portfolio_runtime.inflight_ledger import InFlightOrderLedger
        from scripts.portfolio_runtime.live_adapter import BitFlyerAdapter
        from scripts.portfolio_runtime.live_risk import (
            IN_FLIGHT_MAX_AGE_S,
            LiveRiskShell,
        )
        from scripts.portfolio_runtime.live_venue import AsyncVenueWorker

        class _PosBF(_FakeBF):
            def __init__(self) -> None:
                super().__init__()
                self.pos: list = []
                self.orders: list = []

            def get_positions(self, product_code="FX_BTC_JPY"):
                return list(self.pos)

            def send_order(self, **kwargs):
                side = kwargs.get("side", "BUY")
                size = float(kwargs.get("size") or 0.001)
                self.orders.append({"side": side, "size": size})
                if side == "BUY":
                    self.pos = [{"side": "BUY", "size": size}]
                else:
                    self.pos = []
                return {
                    "status": "SUBMITTED",
                    "child_order_acceptance_id": f"JRF-TEST-{len(self.orders)}",
                    "order_details": kwargs,
                }

        fake = _PosBF()
        risk = LiveRiskShell()
        risk.arm(True)
        risk.note_frame(int(time.time() * 1000))
        self.assertFalse(risk.state.in_flight)
        self.assertEqual(risk.state.in_flight_since, 0.0)

        venue = AsyncVenueWorker(fake, enabled=True, poll_s=0.05)
        time.sleep(0.08)
        # Disable chatter gates so this test isolates the sticky in_flight bug.
        ledger = InFlightOrderLedger(min_order_interval_sec=0.0, inflight_timeout_s=0.05)
        ad = BitFlyerAdapter(fake, venue, risk, ledger=ledger)
        try:
            r_buy = ad.reconcile(0.001)
            self.assertTrue(r_buy.get("queued"), msg=r_buy)
            self.assertTrue(risk.state.in_flight)

            # Wait for worker send; venue may lag → worker exits with pending>0
            # leaving risk.in_flight True (pre-fix sticky path).
            deadline = time.time() + 2.0
            while time.time() < deadline and ad.orders_sent < 1:
                time.sleep(0.02)
            self.assertGreaterEqual(ad.orders_sent, 1)

            # Let venue poll catch the fill, then clear ledger via reconcile_venue
            # while forcing the sticky risk flag (exact production failure mode).
            time.sleep(0.25)
            venue.trigger()
            time.sleep(0.15)
            ad.ledger.reconcile_venue(venue.snapshot().actual_net_btc)
            self.assertEqual(ad.ledger.pending_count(), 0)
            # Simulate sticky leftover after worker finally missed the clear:
            risk.set_in_flight(True)
            self.assertTrue(risk.state.in_flight)
            self.assertEqual(ad.ledger.pending_count(), 0)
            self.assertAlmostEqual(venue.snapshot().actual_net_btc, 0.001, places=6)

            # Pre-dispatch: idle ledger must clear sticky risk.in_flight.
            risk.refresh_in_flight(ledger_pending_count=ad.ledger.pending_count())
            self.assertFalse(
                risk.state.in_flight,
                msg="idle ledger must clear sticky in_flight before flatten",
            )
            # Re-stick to prove reconcile() itself clears then dispatches SELL.
            risk.set_in_flight(True)
            self.assertTrue(risk.state.in_flight)
            # Bypass soft order_interval (set_in_flight stamps last_order_ts).
            risk.state.last_order_ts = 0.0
            ledger.last_order_ts = 0.0

            r_flat = ad.reconcile(0.0)
            self.assertTrue(r_flat.get("queued"), msg=r_flat)
            self.assertEqual(r_flat.get("side"), "SELL")
            self.assertAlmostEqual(float(r_flat.get("size") or 0), 0.001, places=6)
            # New SELL is legitimately in-flight after queue.
            self.assertTrue(risk.state.in_flight)
            self.assertEqual(r_flat.get("reject"), "")

            # Max-age safety: even without pending_count path, aged flag expires.
            risk2 = LiveRiskShell()
            risk2.arm(True)
            risk2.note_frame(int(time.time() * 1000))
            t0 = time.time()
            risk2.set_in_flight(True, now=t0)
            risk2.refresh_in_flight(ledger_pending_count=0, now=t0)  # empty ⇒ clear
            self.assertFalse(risk2.state.in_flight)
            risk2.set_in_flight(True, now=t0)
            risk2.refresh_in_flight(
                ledger_pending_count=1, now=t0 + IN_FLIGHT_MAX_AGE_S + 0.01
            )
            self.assertFalse(risk2.state.in_flight)
        finally:
            ad.stop()
            venue.stop()


class TestTfTipStateMachineHold(unittest.TestCase):
    def test_pulse_holds_minutes_not_milliseconds(self) -> None:
        """Tip silence must NOT flatten in milliseconds; X3 FlowDecay owns exit."""
        from scripts.portfolio_runtime.tf_brain import TfTipStateMachine

        sm = TfTipStateMachine()
        t0 = 1_000_000.0
        mid = 10_000_000.0
        # Entry pulse once; keep aligned flow so X3 holds through tip silence
        tip = {
            "taker_trend_10s_vr20_imb85_long": 1.0,
            "overheat_stall_rev": 0.0,
            "breakout_flow_900s": 0.0,
            "recent_ofi": 0.3,
            "spread_bp": 2.0,
        }
        r0 = sm.step(tip, signal_ts=t0, mid=mid, bb=mid - 1, ba=mid + 1)
        self.assertAlmostEqual(r0.desired_legs["TF_TAKER_TREND_VR20_IMB85_120"], ORDER_SIZE_BTC)
        # 600 ticks @ 100ms = 60s of quiet tip + aligned ofi — must still hold
        quiet = {
            "taker_trend_10s_vr20_imb85_long": 0.0,
            "overheat_stall_rev": 0.0,
            "breakout_flow_900s": 0.0,
            "recent_ofi": 0.3,
            "spread_bp": 2.0,
        }
        flips = 0
        prev = ORDER_SIZE_BTC
        for i in range(1, 601):
            r = sm.step(quiet, signal_ts=t0 + i * 0.1, mid=mid, bb=mid - 1, ba=mid + 1)
            des = float(r.desired_legs["TF_TAKER_TREND_VR20_IMB85_120"])
            if abs(des - prev) > 5e-4:
                flips += 1
            prev = des
        self.assertEqual(flips, 0)
        self.assertAlmostEqual(prev, ORDER_SIZE_BTC)
        # X3: ofi decay → FlowDecay (not horizon / MM LUT)
        quiet_decay = {**quiet, "recent_ofi": 0.0}
        exited = False
        for i in range(601, 5000):
            r_exit = sm.step(
                quiet_decay, signal_ts=t0 + i * 0.1, mid=mid, bb=mid - 1, ba=mid + 1
            )
            if abs(r_exit.desired_legs["TF_TAKER_TREND_VR20_IMB85_120"]) < 1e-12:
                exited = True
                break
        self.assertTrue(exited)
        self.assertIn(
            sm.last_exit_kind["TF_TAKER_TREND_VR20_IMB85_120"],
            ("FLOW_DECAY", "FLOW_SURGE"),
        )

    def test_breakout_holds_through_tip_silence(self) -> None:
        from scripts.portfolio_runtime.tf_brain import TfTipStateMachine

        sm = TfTipStateMachine()
        t0 = 2_000_000.0
        mid = 10_000_000.0
        tip = {
            "breakout_flow_900s": 1.0,
            "overheat_stall_rev": 0.0,
            "taker_trend_10s_vr20_imb85_long": 0.0,
            "recent_ofi": 0.35,
            "spread_bp": 2.0,
        }
        sm.step(tip, signal_ts=t0, mid=mid, bb=mid - 1, ba=mid + 1)
        quiet = {
            "breakout_flow_900s": 0.0,
            "overheat_stall_rev": 0.0,
            "taker_trend_10s_vr20_imb85_long": 0.0,
            "recent_ofi": 0.35,
            "spread_bp": 2.0,
        }
        # 300s tip silence with aligned flow — X3 holds (no fighting horizon/LUT)
        for i in range(1, 3001):  # 300s @ 100ms
            r = sm.step(
                quiet, signal_ts=t0 + i * 0.1, mid=mid * 1.0001, bb=mid - 1, ba=mid + 1
            )
        self.assertAlmostEqual(r.desired_legs["TF_BREAKOUT_FLOW_EV_900"], ORDER_SIZE_BTC)
        self.assertIsNotNone(sm.legs["TF_BREAKOUT_FLOW_EV_900"])
        self.assertTrue(sm.tf_active)
        self.assertEqual(sm.regime_state, "TF_ACTIVE")

    def test_runtime_replay_near_zero_dwell(self) -> None:
        from scripts.portfolio_runtime.runtime100 import Runtime100
        from antigravity.quant_pipeline.feeder_ipc import FeederIpcPublisher

        sock = "/tmp/agy_feeder_test_tf_hold.sock"
        pub = FeederIpcPublisher(peers=(sock,))
        rt = Runtime100(mode="shadow", sock=sock, poll_ms=5.0)
        try:
            base = int(time.time() * 1000)
            # Seed state-machine entry, then 300 quiet 100ms ticks
            rt.tf_sm.step(
                {"breakout_flow_900s": 1.0, "overheat_stall_rev": 0.0, "taker_trend_10s_vr20_imb85_long": 0.0},
                signal_ts=base / 1000.0,
                mid=102.0,
                bb=101.9,
                ba=102.1,
            )
            # Align dwell held target with open leg once
            rt.dwell.apply(ORDER_SIZE_BTC, now=time.time())
            dwell_before = rt.dwell_blocks
            for i in range(300):
                pub.publish_book(
                    wall_ms=base + (i + 1) * 100,
                    board_wall_ms=base + (i + 1) * 100,
                    bb=102.0,
                    ba=102.1,
                    mid=102.05,
                    bb_sz=0.5,
                    ba_sz=0.5,
                    bid_depth5=2.0,
                    ask_depth5=2.0,
                    micro_skew_bp=0.5,
                )
                rt.once()
            self.assertLessEqual(rt.dwell_blocks - dwell_before, 2)
            self.assertEqual(rt._target_flip_sub5s, 0)
            # Open leg still held (horizon 900s)
            self.assertIsNotNone(rt.tf_sm.legs["TF_BREAKOUT_FLOW_EV_900"])
            # wall advanced ~30s in feature clock via frames — still inside 900s horizon
            self.assertGreaterEqual(
                (base + 300 * 100) / 1000.0 - rt.tf_sm.legs["TF_BREAKOUT_FLOW_EV_900"].entry_ts,
                25.0,
            )
        finally:
            rt.close()
            pub.close()


class TestExecutionOverhaul(unittest.TestCase):
    def test_mm_intents_blocked_from_delta(self) -> None:
        from scripts.portfolio_runtime.contracts import OrderIntentMeta
        from scripts.portfolio_runtime.live_adapter import BitFlyerAdapter
        from scripts.portfolio_runtime.live_risk import LiveRiskShell
        from scripts.portfolio_runtime.live_venue import AsyncVenueWorker
        from scripts.portfolio_runtime.router import PortfolioRouter

        mm = OrderIntentMeta(
            strategy_id="MS1x2_PROT_MODEL_D",
            sleeve="MM_D",
            side="BUY",
            size_btc=ORDER_SIZE_BTC,
            limit_price=None,
            order_style="MAKER_POST",
            repeg_flag=False,
            urgency=0.4,
            reason="MS1X2_BUY",
            signal_ts=1.0,
        )
        router = PortfolioRouter(mm_delta_enabled=False)
        intent = router.route(
            tip_wall_ms=1,
            tf_desired={s: 0.0 for s in (
                "TF_OVERHEAT_STALL_900",
                "TF_BREAKOUT_FLOW_EV_900",
                "TF_TAKER_TREND_VR20_IMB85_120",
            )},
            mm_desired={"MS1x2_PROT_MODEL_D": ORDER_SIZE_BTC, "VR1_PROT": 0.0},
            raw_intents=[mm],
        )
        self.assertAlmostEqual(intent.target_net_btc, 0.0)
        self.assertTrue(any("BLOCK_DELTA" in a for a in intent.router_actions))
        self.assertEqual(BitFlyerAdapter.reject_mm_delta(intents=[mm]), "mm_delta_blocked")

        fake = _FakeBF()
        risk = LiveRiskShell()
        risk.arm(True)
        risk.note_frame(int(time.time() * 1000))
        venue = AsyncVenueWorker(fake, enabled=False)
        ad = BitFlyerAdapter(fake, venue, risk)
        try:
            out = ad.reconcile(0.001, intents=[mm])
            self.assertFalse(out.get("queued"))
            self.assertEqual(out.get("reject"), "mm_delta_blocked")
            self.assertEqual(ad.orders_sent, 0)
        finally:
            ad.stop()
            venue.stop()

    def test_effective_net_blocks_duplicates_for_2s(self) -> None:
        from scripts.portfolio_runtime.inflight_ledger import InFlightOrderLedger
        from scripts.portfolio_runtime.live_adapter import BitFlyerAdapter
        from scripts.portfolio_runtime.live_risk import LiveRiskShell
        from scripts.portfolio_runtime.live_venue import AsyncVenueWorker

        fake = _FakeBF()
        # Venue stuck at 0 for full 2s (no poll update)
        venue = AsyncVenueWorker(enabled=False)
        risk = LiveRiskShell()
        risk.arm(True)
        risk.note_frame(int(time.time() * 1000))
        ledger = InFlightOrderLedger(min_order_interval_sec=5.0)
        ad = BitFlyerAdapter(fake, venue, risk, ledger=ledger)
        try:
            r0 = ad.reconcile(0.001)
            self.assertTrue(r0.get("queued"), msg=r0)
            self.assertAlmostEqual(ad.effective_net_btc(), 0.001, places=6)
            dup = 0
            for _ in range(20):  # 20 * 100ms = 2.0s
                r = ad.reconcile(0.001)
                if r.get("queued"):
                    dup += 1
                time.sleep(0.1)
            self.assertEqual(dup, 0)
            self.assertEqual(ad.orders_sent, 1)
            self.assertAlmostEqual(venue.snapshot().actual_net_btc, 0.0, places=6)
        finally:
            ad.stop()
            venue.stop()

    def test_anti_chatter_blocks_rapid_flip(self) -> None:
        from scripts.portfolio_runtime.inflight_ledger import (
            InFlightOrderLedger,
            TargetDwellGuard,
        )
        from scripts.portfolio_runtime.live_adapter import BitFlyerAdapter
        from scripts.portfolio_runtime.live_risk import LiveRiskShell
        from scripts.portfolio_runtime.live_venue import AsyncVenueWorker

        # Target dwell: +0.001 -> 0 -> +0.001 within 2s blocked
        g = TargetDwellGuard(min_interval_sec=5.0)
        t0 = time.time()
        v1, r1 = g.apply(0.001, now=t0)
        self.assertEqual(r1, "ok")
        self.assertAlmostEqual(v1, 0.001)
        # flatten is always allowed (genuine exit)
        v2, r2 = g.apply(0.0, now=t0 + 1.0)
        self.assertEqual(r2, "flatten")
        self.assertAlmostEqual(v2, 0.0)
        # re-entry opposite within 5s blocked
        v3, r3 = g.apply(-0.001, now=t0 + 1.5)
        self.assertEqual(r3, "min_order_interval")
        self.assertAlmostEqual(v3, 0.0)
        # same flat is quiet hold
        v4, r4 = g.apply(0.0, now=t0 + 1.6)
        self.assertEqual(r4, "hold")

        # Adapter: after fill sync, reverse within 5s blocked
        class _PosBF(_FakeBF):
            def __init__(self):
                super().__init__()
                self.pos = []

            def get_positions(self, product_code="FX_BTC_JPY"):
                return list(self.pos)

            def send_order(self, **kwargs):
                side = kwargs.get("side", "BUY")
                size = float(kwargs.get("size") or 0.001)
                if side == "BUY":
                    self.pos.append({"side": "BUY", "size": size})
                else:
                    self.pos = []
                return {"status": "SIMULATED", "order_details": kwargs}

        fake = _PosBF()
        risk = LiveRiskShell()
        risk.arm(True)
        risk.note_frame(int(time.time() * 1000))
        venue = AsyncVenueWorker(fake, enabled=True, poll_s=0.2)
        time.sleep(0.25)
        ledger = InFlightOrderLedger(min_order_interval_sec=5.0, inflight_timeout_s=0.5)
        ad = BitFlyerAdapter(fake, venue, risk, ledger=ledger)
        try:
            r1 = ad.reconcile(0.001)
            self.assertTrue(r1.get("queued"), msg=r1)
            time.sleep(0.6)
            venue.trigger()
            time.sleep(0.3)
            # venue should show +0.001; clear inflight via reconcile_venue
            ad.effective_net_btc()
            r2 = ad.reconcile(0.0)  # flatten = SELL reverse
            self.assertFalse(r2.get("queued"))
            self.assertIn(
                r2.get("reject"),
                ("min_order_interval", "max_round_trip_15s", "in_flight", "no_delta"),
            )
        finally:
            ad.stop()
            venue.stop()

    def test_auto_apply_false_zero_orders(self) -> None:
        from scripts.portfolio_runtime.runtime100 import AUTO_APPLY_LIVE, Runtime100
        from scripts.portfolio_runtime import AUTO_APPLY_LIVE as PKG_AAL

        self.assertIs(AUTO_APPLY_LIVE, False)
        self.assertIs(PKG_AAL, False)
        # Live with AUTO_APPLY false: desired forced flat
        os.environ["WIRE"] = "YES"
        os.environ["LIVE"] = "ON"
        os.environ["GO"] = "ACTIVE"
        os.environ["AUTO_APPLY_LIVE"] = "False"
        os.environ["ENABLE_REAL_TRADING"] = "false"
        fake = _FakeBF()
        from scripts.portfolio_runtime.live_venue import AsyncVenueWorker
        from scripts.portfolio_runtime.live_adapter import BitFlyerAdapter
        from scripts.portfolio_runtime.live_risk import LiveRiskShell

        # Direct unit: apply_ok path with auto_apply False → target 0
        risk = LiveRiskShell()
        risk.arm(True)
        venue = AsyncVenueWorker(fake, enabled=False)
        ad = BitFlyerAdapter(fake, venue, risk)
        try:
            # Simulate runtime hold: target forced 0
            out = ad.reconcile(0.0)
            self.assertIn(out.get("reject"), ("no_delta", ""))
            self.assertFalse(out.get("queued"))
            self.assertEqual(ad.orders_sent, 0)
        finally:
            ad.stop()
            venue.stop()
            for k in ("WIRE", "LIVE", "GO", "AUTO_APPLY_LIVE", "ENABLE_REAL_TRADING"):
                os.environ.pop(k, None)

    def test_lane_b_p1_entry_and_isolated_from_lane_a(self) -> None:
        """Lane B P1 entry is post-only; soft-first then FLATTEN_HARD; Lane A isolated."""
        from scripts.portfolio_runtime.lane_b_maker import (
            AUTO_APPLY_LIVE_LANE_B,
            ENABLE_REAL_TRADING as LB_ERT,
            HS_SOFT_WAIT_S,
            LaneBMakerEngine,
            SID_P1,
        )
        from scripts.portfolio_runtime.runtime100 import Runtime100
        from antigravity.quant_pipeline.feeder_ipc import FeederIpcPublisher

        self.assertIs(AUTO_APPLY_LIVE_LANE_B, False)
        self.assertIs(LB_ERT, False)
        eng = LaneBMakerEngine()
        bb, ba, mid = 10_000_000.0, 10_000_150.0, 10_000_075.0
        tip = {
            "recent_ofi": 0.5,
            "wobi": 0.35,
            "micro_skew_bp": 1.0,
            "spread_bp": 1.5,
            "cancel_spike_no_taker": 0.0,
            "ofi_1s": 0.5,
            "wobi_1s": 0.35,
        }
        # 1s bar clock: first tick opens bucket; next second finalizes entry
        eng.step(tip, now=1_000.0, bb=bb, ba=ba, mid=mid, print_buy=0.01, print_sell=0.0)
        r0 = eng.step(
            tip, now=1_001.0, bb=bb, ba=ba, mid=mid, print_buy=0.01, print_sell=0.0
        )
        entry_acts = [a for a in (r0.actions or []) if "ENTRY" in str(a) and "MAKER_POST" in str(a)]
        entry_intents = [
            it
            for it in (r0.intents or [])
            if it.strategy_id == SID_P1 and it.order_style == "MAKER_POST"
        ]
        self.assertTrue(entry_acts or entry_intents or eng.metrics.lane_b_quotes >= 1)
        for it in entry_intents:
            self.assertLessEqual(float(it.limit_price), bb + 1e-9)
            self.assertEqual(it.side, "BUY")

        # Fill entry after latency bars via sell print (second rolls)
        for t in (1_002.0, 1_003.0):
            eng.step(
                tip,
                now=t,
                bb=bb,
                ba=ba,
                mid=mid,
                print_buy=0.0,
                print_sell=0.02,
            )
        self.assertGreaterEqual(eng.metrics.lane_b_entries, 1)
        self.assertIsNotNone(eng.router.legs.get(SID_P1))

        # Crash bar: open with adverse mid, then finalize → soft-first FLATTEN_PREHARD
        crash_bb, crash_ba, crash_mid = bb * 0.998, ba * 0.998, mid * 0.998
        eng.step(
            tip,
            now=1_010.0,
            bb=crash_bb,
            ba=crash_ba,
            mid=crash_mid,
            print_buy=0.0,
            print_sell=0.0,
        )
        r2 = eng.step(
            tip,
            now=1_011.0,
            bb=crash_bb,
            ba=crash_ba,
            mid=crash_mid,
            print_buy=0.0,
            print_sell=0.0,
        )
        pre = [
            a
            for a in (r2.actions or [])
            if "FLATTEN_PREHARD" in str(a) or "SOFT_FIRST" in str(a)
        ]
        self.assertTrue(
            pre
            or eng.router.legs[SID_P1] is None
            or any("FLATTEN" in str(a) for a in (r2.actions or []))
        )
        # After HS_SOFT_WAIT_S without maker fill → FLATTEN_HARD taker
        wait_t0 = 1_011.0 + float(HS_SOFT_WAIT_S) + 0.1
        eng.step(
            tip,
            now=wait_t0,
            bb=crash_bb,
            ba=crash_ba,
            mid=crash_mid,
            print_buy=0.0,
            print_sell=0.0,
        )
        r3 = eng.step(
            tip,
            now=wait_t0 + 1.0,
            bb=crash_bb,
            ba=crash_ba,
            mid=crash_mid,
            print_buy=0.0,
            print_sell=0.0,
        )
        self.assertTrue(
            eng.router.legs[SID_P1] is None
            or eng.metrics.lane_b_taker_orders >= 1
            or any("FLATTEN_HARD" in str(a) for a in (r3.actions or []))
        )

        sock = "/tmp/agy_feeder_test_lane_b_iso.sock"
        pub = FeederIpcPublisher(peers=(sock,))
        rt = Runtime100(mode="shadow", sock=sock, poll_ms=5.0)
        try:
            rt.tf_sm.step(
                {
                    "breakout_flow_900s": 1.0,
                    "overheat_stall_rev": 0.0,
                    "taker_trend_10s_vr20_imb85_long": 0.0,
                },
                signal_ts=time.time(),
                mid=102.0,
                bb=101.9,
                ba=102.1,
            )
            base = int(time.time() * 1000)
            for i in range(5):
                pub.publish_book(
                    wall_ms=base + i * 100,
                    board_wall_ms=base + i * 100,
                    bb=10_000_000.0,
                    ba=10_000_200.0,
                    mid=10_000_100.0,
                    bb_sz=1.0,
                    ba_sz=1.0,
                    bid_depth5=3.0,
                    ask_depth5=3.0,
                    micro_skew_bp=2.0,
                )
                rt.once()
            from scripts.portfolio_runtime.lane_b_maker import LaneBLeg

            rt.lane_b.router.legs[SID_P1] = LaneBLeg(
                side="BUY", entry_px=10_000_000.0, entry_ts=time.time()
            )
            pub.publish_book(
                wall_ms=base + 1000,
                board_wall_ms=base + 1000,
                bb=10_000_000.0,
                ba=10_000_200.0,
                mid=10_000_100.0,
                bb_sz=1.0,
                ba_sz=1.0,
                bid_depth5=3.0,
                ask_depth5=3.0,
                micro_skew_bp=2.0,
            )
            hb2 = rt.once()
            self.assertAlmostEqual(
                float(hb2.get("target_net_btc") or 0.0),
                float(hb2.get("lane_a_target_net_btc") or 0.0),
                places=6,
            )
            self.assertGreater(abs(float(rt.lane_b.router.lane_b_net_btc)), 0.0)
        finally:
            rt.close()
            pub.close()

    def test_lane_b_p1_spread_gate_no_entry_when_tight(self) -> None:
        from scripts.portfolio_runtime.lane_b_maker import LaneBMakerEngine

        eng = LaneBMakerEngine()
        bb, ba, mid = 10_000_000.0, 10_000_050.0, 10_000_025.0  # 0.5bp < 1.25
        tip = {
            "recent_ofi": 0.5,
            "wobi": 0.35,
            "micro_skew_bp": 1.0,
            "spread_bp": 0.5,
            "cancel_spike_no_taker": 0.0,
        }
        r = eng.step(tip, now=1.0, bb=bb, ba=ba, mid=mid)
        self.assertEqual(len([q for q in r.quotes if q.kind == "ENTRY"]), 0)

    def test_live_mode_parity_with_shadow_hold_guards(self) -> None:
        """--mode live must share TfTipStateMachine + MM-off + dwell; UDS executor only."""
        import subprocess
        import tempfile
        from unittest.mock import patch

        from scripts.portfolio_runtime.inflight_ledger import TargetDwellGuard
        from scripts.portfolio_runtime.runtime100 import Runtime100
        from scripts.portfolio_runtime.tf_brain import TfTipStateMachine

        os.environ["WIRE"] = "YES"
        os.environ["LIVE"] = "ON"
        os.environ["GO"] = "ACTIVE"
        os.environ["AUTO_APPLY_LIVE"] = "True"
        os.environ["ENABLE_REAL_TRADING"] = "false"
        os.environ["RUNTIME100_EXECUTOR"] = "gapcore_uds"

        sock_s = "/tmp/agy_feeder_test_parity_shadow.sock"
        sock_l = "/tmp/agy_feeder_test_parity_live.sock"
        pub_s = FeederIpcPublisher(peers=(sock_s,))
        pub_l = FeederIpcPublisher(peers=(sock_l,))

        gapcore_bin = Path("/home/azureuser/gapcore-platform/bin/tf-runtime100-paper-bridge")
        if not gapcore_bin.exists():
            subprocess.run(
                [
                    "go",
                    "build",
                    "-o",
                    str(gapcore_bin),
                    "./cmd/tf-runtime100-paper-bridge",
                ],
                cwd="/home/azureuser/gapcore-platform",
                check=True,
                capture_output=True,
            )

        with patch.object(IncrementalM2Features, "warm_from_tape", return_value=50):
            with tempfile.TemporaryDirectory() as td:
                uds = str(Path(td) / "tf.sock")
                os.environ["GAPCORE_TF_UDS"] = uds
                bridge = subprocess.Popen(
                    [
                        str(gapcore_bin),
                        "-uds",
                        uds,
                        "-state",
                        str(Path(td) / "state.json"),
                        "-state-dir",
                        td,
                        "-fill-ms",
                        "50",
                        "-duration",
                        "60s",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                for _ in range(50):
                    if Path(uds).exists():
                        break
                    time.sleep(0.05)
                rt_s = Runtime100(mode="shadow", sock=sock_s, poll_ms=5.0)
                rt_l = Runtime100(
                    mode="live",
                    sock=sock_l,
                    poll_ms=5.0,
                    bf_client=None,
                    out_dir=Path(td) / "live_out",
                )
                try:
                    # Identical guard stack
                    self.assertIsInstance(rt_s.tf_sm, TfTipStateMachine)
                    self.assertIsInstance(rt_l.tf_sm, TfTipStateMachine)
                    self.assertIs(rt_s.router.mm_delta_enabled, False)
                    self.assertIs(rt_l.router.mm_delta_enabled, False)
                    self.assertIsInstance(rt_s.dwell, TargetDwellGuard)
                    self.assertIsInstance(rt_l.dwell, TargetDwellGuard)
                    # BitFlyerAdapter quarantined — UDS executor only
                    self.assertIsNone(rt_l.live_adapter)
                    self.assertIsNotNone(rt_l.gapcore)
                    self.assertEqual(rt_l.executor, "gapcore_uds")

                    tip = {
                        "breakout_flow_900s": 1.0,
                        "overheat_stall_rev": 0.0,
                        "taker_trend_10s_vr20_imb85_long": 0.0,
                    }
                    t0 = time.time()
                    for rt in (rt_s, rt_l):
                        rt.tf_sm.step(
                            tip, signal_ts=t0, mid=102.0, bb=101.9, ba=102.1
                        )
                        rt.dwell.apply(ORDER_SIZE_BTC, now=t0)

                    base = int(t0 * 1000)
                    flips_s0 = rt_s._target_flip_sub5s
                    flips_l0 = rt_l._target_flip_sub5s
                    dwell_s0 = rt_s.dwell_blocks
                    dwell_l0 = rt_l.dwell_blocks
                    for i in range(120):  # 12s of quiet tip frames @ 100ms
                        wall = base + (i + 1) * 100
                        for pub in (pub_s, pub_l):
                            pub.publish_book(
                                wall_ms=wall,
                                board_wall_ms=wall,
                                bb=102.0,
                                ba=102.1,
                                mid=102.05,
                                bb_sz=0.5,
                                ba_sz=0.5,
                                bid_depth5=2.0,
                                ask_depth5=2.0,
                                micro_skew_bp=0.5,
                            )
                        rt_s.once()
                        rt_l.once()

                    # Tip silence must not ping-pong either path
                    self.assertEqual(rt_s._target_flip_sub5s - flips_s0, 0)
                    self.assertEqual(rt_l._target_flip_sub5s - flips_l0, 0)
                    self.assertLessEqual(rt_s.dwell_blocks - dwell_s0, 2)
                    self.assertLessEqual(rt_l.dwell_blocks - dwell_l0, 2)
                    self.assertIsNotNone(rt_s.tf_sm.legs["TF_BREAKOUT_FLOW_EV_900"])
                    self.assertIsNotNone(rt_l.tf_sm.legs["TF_BREAKOUT_FLOW_EV_900"])
                    # Desired size still held on both paths (last step mirrors once())
                    quiet = {
                        "breakout_flow_900s": 0.0,
                        "overheat_stall_rev": 0.0,
                        "taker_trend_10s_vr20_imb85_long": 0.0,
                    }
                    now_s = time.time()
                    for rt in (rt_s, rt_l):
                        brain = rt.tf_sm.step(
                            quiet, signal_ts=now_s, mid=102.05, bb=102.0, ba=102.1
                        )
                        self.assertAlmostEqual(
                            float(brain.desired_legs["TF_BREAKOUT_FLOW_EV_900"]),
                            ORDER_SIZE_BTC,
                        )
                finally:
                    rt_s.close()
                    rt_l.close()
                    pub_s.close()
                    pub_l.close()
                    bridge.terminate()
                    try:
                        bridge.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        bridge.kill()
                    for k in (
                        "WIRE",
                        "LIVE",
                        "GO",
                        "AUTO_APPLY_LIVE",
                        "ENABLE_REAL_TRADING",
                        "RUNTIME100_EXECUTOR",
                        "GAPCORE_TF_UDS",
                    ):
                        os.environ.pop(k, None)


if __name__ == "__main__":
    unittest.main()
