"""WOBIMM LIVE guards — maker-only + GO gates. No venue POST."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from antigravity.quant_pipeline.run_dryrun_wobimm import MMQuote
from antigravity.quant_pipeline.run_wobimm_live import (
    CONFIRM_ENV,
    CONFIRM_TOKEN,
    _refuse_real_gates,
    aggressive_unwind_limit_px,
    assert_wobimm_limit,
    decide_buy_wait,
    decide_cover_wait,
    decide_escalate,
    enforce_maker_only,
    lifecycle_yank_allowed,
    escalate_action,
    escalate_sweep_size,
    exceeds_inv_cap,
    is_margin_insufficient,
    is_quote_crossed,
    main,
    public_maker_fill,
    unrealized_adverse_bp,
    worst_case_net,
)


class TestWobimmLiveGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.tmppath = Path(cls.tmpdir.name)
        (cls.tmppath / "out").mkdir(parents=True, exist_ok=True)
        cls.patchers = [
            patch("antigravity.quant_pipeline.run_wobimm_live.OUT", cls.tmppath / "out"),
            patch("antigravity.quant_pipeline.run_wobimm_live.STATE_PATH", cls.tmppath / "state.json"),
            patch("antigravity.quant_pipeline.run_wobimm_live.PID_PATH", cls.tmppath / "pid"),
            patch("antigravity.quant_pipeline.run_wobimm_live.STOP_FLAG", cls.tmppath / "STOP.flag"),
            patch("antigravity.quant_pipeline.run_wobimm_live.GO_FLAG", cls.tmppath / "GO.flag"),
            patch("antigravity.quant_pipeline.run_wobimm_live.LEDGER_PATH", cls.tmppath / "out" / "paired_ledger.jsonl"),
            patch("antigravity.quant_pipeline.run_wobimm_live.AUDIT_PATH", cls.tmppath / "out" / "audit.jsonl"),
            patch("antigravity.quant_pipeline.run_wobimm_live.FLATTEN_LAST_PATH", cls.tmppath / "out" / "flatten_last.json"),
        ]
        for p in cls.patchers:
            p.start()

    @classmethod
    def tearDownClass(cls):
        for p in reversed(cls.patchers):
            p.stop()
        cls.tmpdir.cleanup()

    def test_board_distance_and_wall_collapse(self):
        from antigravity.quant_pipeline.run_wobimm_live import (
            board_distance_stale,
            wall_collapsed,
        )
        self.assertFalse(board_distance_stale("BUY", 100, 100, 102))
        self.assertTrue(board_distance_stale("BUY", 90, 100, 102))
        self.assertTrue(board_distance_stale("SELL", 110, 100, 102))
        self.assertFalse(
            wall_collapsed("BUY", 100, [{"price": 100.0, "size": 0.2}, {"price": 99.0, "size": 0.1}])
        )
        self.assertTrue(
            wall_collapsed("BUY", 100, [{"price": 99.0, "size": 0.2}, {"price": 98.0, "size": 0.1}])
        )
        self.assertTrue(wall_collapsed("BUY", 100, [{"price": 100.0, "size": 0.01}]))

    def test_venue_reconcile_purges_orphans(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.client.get_child_orders.return_value = [
            {"child_order_acceptance_id": "JRF-KEEP", "side": "SELL", "price": 100, "size": 0.001},
            {"child_order_acceptance_id": "JRF-OLD1", "side": "BUY", "price": 90, "size": 0.001},
            {"child_order_acceptance_id": "JRF-OLD2", "side": "SELL", "price": 110, "size": 0.001},
        ]
        try:
            runner.ask = WorkingOrder(
                side="SELL", price=100.0, size=0.001, acceptance_id="JRF-KEEP", posted_at=1.0
            )
            runner._reconcile_venue_orders(1000.0)
            runner.client.cancel_all_child_orders.assert_called_once()
            self.assertIsNone(runner.ask)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_limit_only(self):
        self.assertEqual(assert_wobimm_limit("LIMIT"), "LIMIT")
        with self.assertRaises(ValueError):
            assert_wobimm_limit("MARKET")

    def test_maker_guard_blocks_cross(self):
        q = MMQuote(bid_price=100, ask_price=90, has_bid=True, has_ask=True)
        out = enforce_maker_only(q, best_bid=99, best_ask=100)
        self.assertFalse(out.has_bid)
        self.assertFalse(out.has_ask)

    def test_maker_guard_keeps_passive(self):
        q = MMQuote(bid_price=99, ask_price=101, has_bid=True, has_ask=True)
        out = enforce_maker_only(q, best_bid=100, best_ask=101)
        self.assertTrue(out.has_bid)
        self.assertTrue(out.has_ask)

    def test_real_gates_refuse_without_go(self):
        with patch.dict(os.environ, {"CONFIRM_GO": "", "ENABLE_REAL_TRADING": "false"}, clear=False):
            msg = _refuse_real_gates("")
        self.assertIsNotNone(msg)
        self.assertIn("REFUSE", msg or "")

    def test_public_fill_matches_acceptance_id(self):
        src = public_maker_fill(
            side="BUY",
            price=100,
            acceptance_id="JRF-BUY",
            public_execs=[
                {
                    "side": "SELL",
                    "price": 99,
                    "size": 0.0004,
                    "buy_child_order_acceptance_id": "JRF-BUY",
                    "sell_child_order_acceptance_id": "JRF-TAKER",
                }
            ],
            best_bid=99,
            best_ask=101,
        )
        self.assertEqual(src, ("PUBLIC_OID", 0.0004))

    def test_public_fill_book_cross_counts_for_live_quote(self):
        src = public_maker_fill(
            side="SELL",
            price=100,
            acceptance_id="JRF-SELL",
            public_execs=[],
            best_bid=100,
            best_ask=101,
        )
        self.assertEqual(src, ("BOOK_CROSS", 0.0))
        self.assertTrue(is_quote_crossed("SELL", 100, 100, 101))

    def test_public_fill_book_cross_ignored_when_disabled(self):
        src = public_maker_fill(
            side="SELL",
            price=100,
            acceptance_id="JRF-SELL",
            public_execs=[],
            best_bid=100,
            best_ask=101,
            allow_book=False,
        )
        self.assertIsNone(src)

    def test_public_fill_board_trade_counts_like_dryrun(self):
        src = public_maker_fill(
            side="BUY",
            price=100,
            acceptance_id="JRF-BUY",
            public_execs=[
                {
                    "side": "SELL",
                    "price": 100,
                    "size": 0.001,
                    "buy_child_order_acceptance_id": "OTHER",
                    "sell_child_order_acceptance_id": "JRF-TAKER",
                }
            ],
            best_bid=99,
            best_ask=101,
        )
        self.assertEqual(src, ("BOARD_TRADE", 0.0))

    def test_public_fill_none(self):
        src = public_maker_fill(
            side="BUY",
            price=100,
            acceptance_id="JRF-BUY",
            public_execs=[{"side": "BUY", "price": 101, "buy_child_order_acceptance_id": "x"}],
            best_bid=99,
            best_ask=101,
        )
        self.assertIsNone(src)

    def test_main_refuses_real_without_env(self):
        with patch("sys.argv", ["run_wobimm_live", "--real", "--confirm-go", CONFIRM_TOKEN]):
            with patch.dict(os.environ, {"CONFIRM_GO": CONFIRM_ENV, "ENABLE_REAL_TRADING": "false"}, clear=False):
                with patch("antigravity.quant_pipeline.run_wobimm_live._foreign_pids", return_value=[]):
                    self.assertEqual(main(), 0)

    def test_rate_limiter_burst_and_interval(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            t0 = 1000.0
            with patch("time.time", return_value=t0):
                self.assertTrue(runner._can_call_api(priority=False))
                runner._record_api_call()
                self.assertFalse(runner._can_call_api(priority=False))
                self.assertFalse(runner._can_call_api(priority=True))
            with patch("time.time", return_value=t0 + 2.1):
                self.assertFalse(runner._can_call_api(priority=False))
            with patch("time.time", return_value=t0 + 3.1):
                self.assertTrue(runner._can_call_api(priority=False))
            runner.request_history.clear()
            runner.last_api_ts = 0.0
            for i in range(10):
                with patch("time.time", return_value=t0 + i * 3.1):
                    runner._record_api_call()
            with patch("time.time", return_value=t0 + 10 * 3.1):
                self.assertFalse(runner._can_call_api(priority=False))
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_toxicity_hysteresis_and_cooldown(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            snap = MagicMock()
            snap.best_bid = 10000000.0
            snap.best_ask = 10001000.0
            snap.taker_volume_bid = 0.0
            snap.taker_volume_ask = 0.0
            snap.imbalance = 0.0

            # Mock depth: strong sell pressure (bids small, asks heavy -> wobi negative)
            depth_bids = [{"price": 10000000.0, "size": 0.01}]
            depth_asks = [{"price": 10001000.0, "size": 1.0}]
            runner._read_depth = MagicMock(return_value=(depth_bids, depth_asks, 0.5))
            runner._poll_executions = MagicMock(return_value=[])

            t0 = 1000.0
            runner._tick(snap, t0)
            self.assertTrue(runner.is_toxic_bid)
            self.assertEqual(runner.pull_cooldown_bid_until, t0 + 15.0)

            # Even if wobi recovers slightly (e.g., -0.35, not yet > -0.20), remains toxic
            depth_bids_mild = [{"price": 10000000.0, "size": 0.25}]
            depth_asks_mild = [{"price": 10001000.0, "size": 0.5}]
            runner._read_depth = MagicMock(return_value=(depth_bids_mild, depth_asks_mild, 0.5))
            runner._tick(snap, t0 + 4.0)
            self.assertTrue(runner.is_toxic_bid)

            # After cooldown passes (t0 + 16.0) AND book is balanced, resets
            depth_bids_bal = [{"price": 10000000.0, "size": 0.5}]
            depth_asks_bal = [{"price": 10001000.0, "size": 0.5}]
            runner._read_depth = MagicMock(return_value=(depth_bids_bal, depth_asks_bal, 0.5))
            runner._tick(snap, t0 + 16.0)
            self.assertFalse(runner.is_toxic_bid)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_stay_on_queue_and_life_guards(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            bids = [{"price": 10000000.0, "size": 0.5}]
            runner._sync_side(
                side="BUY",
                want=True,
                price=10000001.0,
                best_market_px=10001000.0,
                now=100.0,
                wall_price=10000000.0,
                levels=bids,
            )
            self.assertIsNotNone(runner.bid)
            initial_id = runner.bid.acceptance_id

            # 1. 板が同じなら居座る
            runner._sync_side(
                side="BUY",
                want=True,
                price=10000001.0,
                best_market_px=10001000.0,
                now=115.0,
                wall_price=10000000.0,
                levels=bids,
                best_bid=10000000.0,
                best_ask=10001000.0,
            )
            self.assertEqual(runner.bid.acceptance_id, initial_id)

            # 2. 板が離れても MIN_QUOTE_LIFE 未達なら居座る（CSR-639）
            runner._sync_side(
                side="BUY",
                want=True,
                price=10005000.0,
                best_market_px=10006000.0,
                now=115.0,
                wall_price=10004000.0,
                levels=bids,
                best_bid=10005000.0,
                best_ask=10006000.0,
            )
            self.assertEqual(runner.bid.acceptance_id, initial_id)
            self.assertGreater(runner.quote_holds, 0)

            # 3. 滞空後のナビキャンセルは replace 可
            runner._sync_side(
                side="BUY",
                want=True,
                price=10005000.0,
                best_market_px=10006000.0,
                now=121.0,
                wall_price=10004000.0,
                levels=bids,
                best_bid=10005000.0,
                best_ask=10006000.0,
            )
            self.assertIsNone(runner.bid)
            self.assertTrue(runner.side_replace_ok["BUY"])

            runner._sync_side(
                side="BUY",
                want=True,
                price=10000001.0,
                best_market_px=10001000.0,
                now=200.0,
                wall_price=10000000.0,
                levels=bids,
            )
            self.assertIsNotNone(runner.bid)
            initial_id = runner.bid.acceptance_id

            # 4. 毒性Pull時はタイマーを待たずに即時キャンセル（時間軸タイマー依存の撤廃）
            runner._sync_side(
                side="BUY",
                want=False,
                price=10000001.0,
                best_market_px=10005000.0,
                now=205.0,
            )
            self.assertIsNone(runner.bid, "Should cancel immediately upon toxicity without waiting for timer")
            self.assertEqual(runner.side_post_cooldown_until["BUY"], 205.0 + 15.0)

            # 6. 毒性キャンセル直後の15秒間は再発注禁止
            runner._sync_side(
                side="BUY",
                want=True,
                price=10000001.0,
                best_market_px=10001000.0,
                now=230.0,
            )
            self.assertIsNone(runner.bid, "Must not re-post within 15s toxic cooldown")

            # 7. 片側1分1投稿制限: 200秒にPOSTしたので、260秒までは再POST不可
            runner._sync_side(
                side="BUY",
                want=True,
                price=10000001.0,
                best_market_px=10001000.0,
                now=250.0,
            )
            self.assertIsNone(runner.bid, "Must not re-post within 60s per-side limit")

            # 8. 261秒経過したら新規発注可能
            runner._sync_side(
                side="BUY",
                want=True,
                price=10000001.0,
                best_market_px=10001000.0,
                now=261.0,
            )
            self.assertIsNotNone(runner.bid, "Can re-post after 60s per-side limit")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_partial_fill_keeps_remaining(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.bid = WorkingOrder(
                side="BUY",
                price=100.0,
                size=0.001,
                acceptance_id="JRF-BUY",
                posted_at=1.0,
                remaining=0.001,
            )
            runner._process_public_fills(
                [
                    {
                        "size": 0.0004,
                        "buy_child_order_acceptance_id": "JRF-BUY",
                        "sell_child_order_acceptance_id": "JRF-TAKER",
                    }
                ],
                99.0,
                101.0,
            )
            self.assertIsNotNone(runner.bid)
            self.assertAlmostEqual(runner.bid.remaining, 0.0006)
            runner._process_public_fills(
                [
                    {
                        "size": 0.0006,
                        "buy_child_order_acceptance_id": "JRF-BUY",
                        "sell_child_order_acceptance_id": "JRF-TAKER",
                    }
                ],
                99.0,
                101.0,
            )
            self.assertIsNone(runner.bid)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_reconcile_suppressed_on_429_and_throttled_to_120s(self):
        import time
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        try:
            # 1. When under 429 backoff, refresh_venue does NOT call private API at all
            runner.api_backoff_until = time.time() + 90.0
            ok = runner.refresh_venue(force=True)
            self.assertTrue(ok)
            runner.client.get_positions.assert_not_called()

            # 2. When rate is ok, but interval < 120s, does NOT call API
            runner.api_backoff_until = 0.0
            runner.last_pos_poll = time.time()
            ok = runner.refresh_venue(force=False)
            self.assertTrue(ok)
            runner.client.get_positions.assert_not_called()
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_client_429_fails_fast_without_retry(self):
        import io
        import urllib.error
        from core.bitflyer_client import BitFlyerClient
        client = BitFlyerClient(enable_real_trading=True)
        client.api_key = "dummy"
        client.api_secret = "dummy"
        err = urllib.error.HTTPError(
            url="http://dummy",
            code=429,
            msg="Over API limit",
            hdrs=None,
            fp=io.BytesIO(b'{"status":-1,"error_message":"Over API limit"}'),
        )
        with patch("urllib.request.urlopen", side_effect=err):
            with patch("time.sleep") as mock_sleep:
                with self.assertRaises(RuntimeError) as ctx:
                    client.get_positions("FX_BTC_JPY")
                self.assertIn("429", str(ctx.exception))
                mock_sleep.assert_not_called()

    def test_flatten_under_429_skips_all_private_calls(self):
        import time
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        try:
            runner.api_backoff_until = time.time() + 120.0
            runner.venue_net = 0.002
            res = runner.flatten(reason="test_under_429")
            self.assertIn("skip_flatten_on_429_backoff", res["actions"])
            runner.client.cancel_all_child_orders.assert_not_called()
            runner.client.send_order.assert_not_called()
            runner.client.get_positions.assert_not_called()
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_book_cross_updates_inventory_without_oid(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.bid = WorkingOrder(
                side="BUY",
                price=100.0,
                size=0.001,
                acceptance_id="JRF-BUY",
                posted_at=1.0,
                remaining=0.001,
            )
            runner._process_public_fills(
                [
                    {
                        "price": 99.0,
                        "size": 0.05,
                        "buy_child_order_acceptance_id": "OTHER-1",
                        "sell_child_order_acceptance_id": "OTHER-2",
                    }
                ],
                best_bid=98.0,
                best_ask=99.0,
            )
            self.assertAlmostEqual(runner.acc.inventory, 0.001)
            self.assertEqual(runner.fills, 1)
            self.assertIsNone(runner.bid)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_real_flatten_venue_residual_sweeps_and_confirms_flat(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.logger.is_running = False
        runner.client = MagicMock()
        runner.client.max_order_size = 0.01
        runner.client.send_order.return_value = {"child_order_acceptance_id": "JRF-FLAT"}
        runner.client.get_positions.side_effect = [
            [{"side": "SELL", "size": 0.001, "price": 10000000.0}],
            [],
        ]
        try:
            runner.bid = WorkingOrder(side="BUY", price=100.0, size=0.001, acceptance_id="JRF-B", posted_at=1.0)
            runner.acc.inventory = -0.001
            runner.venue_net = -0.001

            current_time = [1000.0]
            def fake_time():
                return current_time[0]
            sleep_calls = []
            def fake_sleep(secs):
                sleep_calls.append(secs)
                current_time[0] += secs

            with patch("time.time", side_effect=fake_time):
                with patch("time.sleep", side_effect=fake_sleep):
                    res = runner.flatten(reason="test_normal_flatten")

            runner.client.cancel_all_child_orders.assert_called_once()
            self.assertEqual(runner.client.get_positions.call_count, 1)
            runner.client.send_order.assert_not_called()
            self.assertAlmostEqual(runner.venue_net, -0.001)
            self.assertFalse(res["flat_ok"])
            self.assertTrue(res["leftover_unconfirmed"])
            self.assertEqual(runner.reduce_only_side, "BUY")
            self.assertEqual(res["source"], "venue_truth_guaranteed")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_real_flatten_when_already_flat_skips_market_order(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.logger.is_running = False
        runner.client = MagicMock()
        runner.client.get_positions.return_value = []
        try:
            runner.bid = WorkingOrder(side="BUY", price=100.0, size=0.001, acceptance_id="JRF-B", posted_at=1.0)
            runner.venue_net = 0.0
            runner.acc.inventory = 0.0

            current_time = [1000.0]
            def fake_time():
                return current_time[0]
            sleep_calls = []
            def fake_sleep(secs):
                sleep_calls.append(secs)
                current_time[0] += secs

            with patch("time.time", side_effect=fake_time):
                with patch("time.sleep", side_effect=fake_sleep):
                    res = runner.flatten(reason="test_already_flat")

            runner.client.cancel_all_child_orders.assert_called_once()
            runner.client.get_positions.assert_called_once()
            runner.client.send_order.assert_not_called()
            self.assertTrue(res["flat_ok"])
            self.assertFalse(res["leftover_unconfirmed"])
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_flatten_under_rate_limit_waits_and_retries_until_clean(self):
        """直前(0.1秒前)にAPIを呼んでレート制限状態でも脱落せず、待機・リトライして確実に建玉ゼロにする検証"""
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.logger.is_running = False
        runner.client = MagicMock()
        runner.client.max_order_size = 0.01
        runner.client.send_order.return_value = {"child_order_acceptance_id": "JRF-SWEEP-OK"}
        # 1回目の照会で +0.002 BTC (LONG) 建玉を検出、2回目の照会で成行決済反映後の 0.0000 BTC を確認
        runner.client.get_positions.side_effect = [
            [{"side": "BUY", "size": 0.002, "price": 10000000.0}],
            [],
        ]
        try:
            runner.bid = WorkingOrder(side="BUY", price=100.0, size=0.001, acceptance_id="JRF-BUY-OLD", posted_at=1.0)
            # 直前 0.1秒前 (999.9s) に通常 API 呼び出しが行われ、現在 1000.0s とする
            runner.last_api_ts = 999.9
            current_time = [1000.0]
            def fake_time():
                return current_time[0]
            sleep_calls = []
            def fake_sleep(secs):
                sleep_calls.append(secs)
                current_time[0] += secs

            with patch("time.time", side_effect=fake_time):
                with patch("time.sleep", side_effect=fake_sleep):
                    res = runner.flatten(reason="test_emergency_flatten_under_rate_limit")

            # Emergency flatten uses MIN_API_INTERVAL_SEC (2.0) gap or 1.0s poll sleeps
            self.assertTrue(
                any(s >= 1.0 for s in sleep_calls),
                f"Expected rate-limit wait sleep>=1.0s in {sleep_calls}",
            )
            runner.client.cancel_all_child_orders.assert_called_once()
            self.assertEqual(runner.client.get_positions.call_count, 1)
            runner.client.send_order.assert_not_called()
            self.assertFalse(res["flat_ok"])
            self.assertTrue(res["leftover_unconfirmed"])
            self.assertAlmostEqual(runner.venue_net, 0.002)
            self.assertEqual(runner.reduce_only_side, "SELL")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_client_generic_error_fails_fast_without_retry(self):
        import urllib.error
        from core.bitflyer_client import BitFlyerClient
        client = BitFlyerClient(enable_real_trading=True)
        client.api_key = "dummy"
        client.api_secret = "dummy"
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("connection reset")):
            with patch("time.sleep") as mock_sleep:
                with self.assertRaises(urllib.error.URLError):
                    client.get_positions("FX_BTC_JPY")
                mock_sleep.assert_not_called()

    def test_preflight_gate_adopts_non_zero_position(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.client.get_positions.return_value = [{"side": "SELL", "size": 0.001, "price": 10000000.0}]
        runner.feed = MagicMock()
        try:
            with patch.object(runner, "_tick"):
                with patch.object(runner, "flatten", return_value={"flat_ok": True}):
                    with patch.object(runner, "check_stops", return_value="operator_stop_flag"):
                        rc = runner.run()
            self.assertEqual(rc, 0)
            self.assertAlmostEqual(runner.venue_net, -0.001)
            self.assertAlmostEqual(runner.acc.inventory, -0.001)
            runner.client.get_positions.assert_called()
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_preflight_gate_passes_on_flat_position(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.client.get_positions.return_value = []
        runner.feed = MagicMock()
        try:
            with patch.object(runner, "_tick"):
                with patch.object(runner, "check_stops", return_value="operator_stop_flag"):
                    rc = runner.run()
            # Startup calls get_positions once to verify flat, and starts cleanly
            self.assertEqual(rc, 0)
            self.assertEqual(runner.venue_net, 0.0)
            self.assertEqual(runner.acc.inventory, 0.0)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_preflight_gate_starts_simulated_even_if_unconfirmed(self):
        import json
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        runner.flatten_last_path.write_text(
            json.dumps({"flat_ok": False, "leftover_unconfirmed": True}),
            encoding="utf-8",
        )
        runner.feed = MagicMock()
        try:
            with patch.object(runner, "_tick"):
                with patch.object(runner, "check_stops", return_value="operator_stop_flag"):
                    rc = runner.run()
            self.assertEqual(rc, 0)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_worst_case_inventory_includes_ghost_reserved(self):
        from antigravity.quant_pipeline.run_wobimm_live import WorkingOrder
        ghost = WorkingOrder(
            side="BUY",
            price=100.0,
            size=0.001,
            acceptance_id="JRF-GHOST",
            posted_at=1.0,
            remaining=0.001,
            ghost=True,
            expires_at=1e18,
        )
        # confirmed +0.003 and a cancelled BUY that may still fill → new BUY would be +0.005
        self.assertAlmostEqual(worst_case_net(0.003, [ghost], "BUY", 0.001), 0.005)
        self.assertTrue(exceeds_inv_cap(0.003, [ghost], "BUY", 0.001))
        self.assertFalse(exceeds_inv_cap(0.002, [ghost], "BUY", 0.001))
        self.assertFalse(exceeds_inv_cap(0.004, [], "SELL", 0.001))

    def test_ghost_reserved_blocks_same_side_repost(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.venue_net = 0.003
            runner.acc.inventory = 0.003
            runner.ghosts = [
                WorkingOrder(
                    side="BUY",
                    price=100.0,
                    size=0.001,
                    acceptance_id="JRF-OLD",
                    posted_at=1.0,
                    remaining=0.001,
                    ghost=True,
                    expires_at=1e18,
                )
            ]
            runner._post_limit("BUY", 100.0, now=50.0)
            self.assertIsNone(runner.bid)
            self.assertTrue(runner._would_exceed_cap("BUY"))
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_margin_insufficient_is_detected(self):
        self.assertTrue(
            is_margin_insufficient(
                'bitFlyer APIエラー (400): {"status":-205,"error_message":"Margin amount is insufficient for this order.","data":null}'
            )
        )
        self.assertFalse(is_margin_insufficient("bitFlyer APIエラー (429): Over API limit"))

    def test_board_trade_updates_inventory_on_live_order(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.bid = WorkingOrder(
                side="BUY",
                price=100.0,
                size=0.001,
                acceptance_id="JRF-BUY",
                posted_at=1.0,
                remaining=0.001,
            )
            runner._process_public_fills(
                [
                    {
                        "side": "SELL",
                        "price": 99.0,
                        "size": 0.001,
                        "buy_child_order_acceptance_id": "OTHER",
                        "sell_child_order_acceptance_id": "JRF-TAKER",
                    }
                ],
                99.0,
                101.0,
            )
            self.assertAlmostEqual(runner.venue_net, 0.001)
            self.assertIsNone(runner.bid)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_board_cross_updates_inventory_on_live_order(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.ask = WorkingOrder(
                side="SELL",
                price=100.0,
                size=0.001,
                acceptance_id="JRF-SELL",
                posted_at=1.0,
                remaining=0.001,
            )
            runner._process_public_fills([], best_bid=100.0, best_ask=101.0)
            self.assertAlmostEqual(runner.venue_net, -0.001)
            self.assertIsNone(runner.ask)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_cancel_then_public_oid_still_counts_toward_cap(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.bid = WorkingOrder(
                side="BUY",
                price=100.0,
                size=0.001,
                acceptance_id="JRF-BUY",
                posted_at=1.0,
                remaining=0.001,
            )
            runner._cancel_and_reconcile(runner.bid)
            self.assertIsNone(runner.bid)
            self.assertEqual(len(runner.ghosts), 1)
            runner._process_public_fills(
                [
                    {
                        "size": 0.001,
                        "buy_child_order_acceptance_id": "JRF-BUY",
                        "sell_child_order_acceptance_id": "JRF-TAKER",
                    }
                ],
                99.0,
                101.0,
            )
            self.assertAlmostEqual(runner.venue_net, 0.001)
            runner.venue_net = 0.004
            runner._post_limit("BUY", 100.0, now=200.0)
            self.assertIsNone(runner.bid)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_optimistic_fill_keeps_oid_for_cancel(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.ask = WorkingOrder(
                side="SELL",
                price=100.0,
                size=0.001,
                acceptance_id="JRF-SELL",
                posted_at=1.0,
                remaining=0.001,
            )
            runner._process_public_fills([], best_bid=100.0, best_ask=101.0)
            self.assertAlmostEqual(runner.venue_net, -0.001)
            self.assertIsNone(runner.ask)
            self.assertEqual(len(runner.ghosts), 1)
            self.assertTrue(runner.ghosts[0].optimistic)
            self.assertEqual(runner.ghosts[0].acceptance_id, "JRF-SELL")
            self.assertEqual(runner.ghosts[0].remaining, 0.0)
            self.assertGreater(runner.cancels, 0)
            self.assertGreater(runner.ghosts[0].expires_at, 0.0)
            self.assertFalse(runner._side_blocked("SELL"))
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_uncancelled_predicted_fill_blocks_same_side_post(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.ghosts = [
                WorkingOrder(
                    side="BUY",
                    price=100.0,
                    size=0.001,
                    acceptance_id="JRF-OLD",
                    posted_at=1.0,
                    remaining=0.0,
                    ghost=True,
                    expires_at=0.0,
                    optimistic=True,
                )
            ]
            self.assertTrue(runner._side_blocked("BUY"))
            runner._post_limit("BUY", 100.0, now=50.0)
            self.assertIsNone(runner.bid)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_pnl_limit_enters_safe_rest_instead_of_stopping(self):
        import time
        from antigravity.quant_pipeline.run_wobimm_live import REST_PNL_SEC, WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.client.max_order_size = 0.01
        runner.client.get_positions.side_effect = [
            [{"side": "BUY", "size": 0.001, "price": 10000000.0}],
            [],
        ]
        try:
            runner.acc.total_pnl_bp = -96.56
            runner.acc.total_pnl_jpy = -122.4
            runner.acc.inventory = 0.001
            runner.venue_net = 0.001
            self.assertIsNone(runner.check_stops(runner.metrics()))
            runner.maybe_trigger_safe_rest(runner.metrics())
            self.assertTrue(runner.running)
            self.assertEqual(runner.stop_reason, "")
            self.assertTrue(runner.in_safe_rest())
            self.assertEqual(runner.rest_reason, "cum_loss_limit")
            self.assertGreater(runner.loss_rest_until, time.time())
            runner.client.send_order.assert_not_called()
            self.assertEqual(runner.reduce_only_side, "SELL")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_check_stops_only_operator_flag(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.acc.total_pnl_bp = -999.0
            runner.api_errors = 99
            runner.venue_net = 1.0
            self.assertIsNone(runner.check_stops(runner.metrics()))
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_four_losses_rest_does_not_stop_or_flatten(self):
        from antigravity.quant_pipeline.run_wobimm_live import (
            LOSS_REST_SEC,
            STOP_CONSEC_LOSS,
            WOBIMMLiveRunner,
            WorkingOrder,
        )
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        try:
            runner.consec_losses = STOP_CONSEC_LOSS  # threshold (now 8)
            runner.ask = WorkingOrder(
                side="SELL",
                price=100.0,
                size=0.001,
                acceptance_id="JRF-SELL",
                posted_at=1.0,
                remaining=0.001,
            )
            runner.acc.inventory = 0.001
            runner.venue_net = 0.001
            self.assertIsNone(runner.check_stops(runner.metrics()))
            runner._maybe_handle_loss_rest(1000.0)
            self.assertTrue(runner.running)
            self.assertEqual(runner.stop_reason, "")
            self.assertTrue(runner.in_loss_rest(1000.1))
            self.assertAlmostEqual(runner.loss_rest_until, 1000.0 + LOSS_REST_SEC)
            runner.client.cancel_all_child_orders.assert_called_once()
            runner.client.send_order.assert_not_called()
            runner.client.get_positions.assert_not_called()
            self.assertAlmostEqual(runner.acc.inventory, 0.001)
            runner._post_limit("BUY", 99.0, now=1001.0)
            self.assertIsNone(runner.bid)
            runner._maybe_handle_loss_rest(1000.0 + LOSS_REST_SEC)
            self.assertFalse(runner.in_loss_rest(1000.0 + LOSS_REST_SEC))
            self.assertEqual(runner.consec_losses, 0)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_flatten_cancels_optimistic_ghost_without_get(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.client.max_order_size = 0.01
        runner.client.get_positions.side_effect = [
            [{"side": "BUY", "size": 0.001, "price": 10000000.0}],
            [],
        ]
        runner.client.send_order.return_value = {"child_order_acceptance_id": "JRF-FLAT"}
        runner.client.get_positions.side_effect = AssertionError("no GET")
        try:
            runner.ghosts = [
                WorkingOrder(
                    side="SELL",
                    price=100.0,
                    size=0.001,
                    acceptance_id="JRF-SELL",
                    posted_at=1.0,
                    remaining=0.0,
                    ghost=True,
                    expires_at=0.0,
                    optimistic=True,
                )
            ]
            runner.acc.inventory = 0.001
            runner.venue_net = 0.001
            runner.verify_venue_on_flatten = False
            current_time = [1000.0]
            def fake_time():
                return current_time[0]
            def fake_sleep(secs):
                current_time[0] += secs
            with patch("time.time", side_effect=fake_time):
                with patch("time.sleep", side_effect=fake_sleep):
                    res = runner.flatten(reason="operator_stop")
            runner.client.cancel_all_child_orders.assert_called_once()
            runner.client.get_positions.assert_not_called()
            runner.client.send_order.assert_not_called()
            self.assertFalse(res["flat_ok"])
            self.assertTrue(res["leftover_unconfirmed"])
            self.assertEqual(runner.reduce_only_side, "SELL")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_margin_error_skips_without_stopping(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.client.send_order.side_effect = RuntimeError(
            'bitFlyer APIエラー (400): {"status":-205,"error_message":"Margin amount is insufficient for this order.","data":null}'
        )
        try:
            runner._post_limit("BUY", 12670000.0, now=10.0)
            self.assertTrue(runner.running)
            self.assertEqual(runner.stop_reason, "")
            self.assertIsNone(runner.bid)
            self.assertGreater(runner.side_post_cooldown_until["BUY"], 10.0)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_flatten_unconditional_cancel_all_when_no_known_orders(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.verify_venue_on_flatten = False
        try:
            runner.bid = None
            runner.ask = None
            runner.ghosts = []
            runner.acc.inventory = 0.0
            runner.venue_net = 0.0
            self.assertEqual(len(runner._known_orders()), 0)

            res = runner.flatten(reason="operator_stop")
            runner.client.cancel_all_child_orders.assert_called_once()
            self.assertIn("unconditional_cancel_all", res["actions"])
            self.assertTrue(res["flat_ok"])
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_flatten_sweeps_venue_residual(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock, patch
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.client.max_order_size = 0.01
        runner.client.get_positions.side_effect = [
            [{"side": "BUY", "size": 0.001, "price": 10000000.0}],
            [],
        ]
        runner.client.send_order.return_value = {"child_order_acceptance_id": "JRF-SWEEP"}
        runner.verify_venue_on_flatten = True
        runner.last_api_ts = 0.0
        # 内部在庫は 0 だが、取引所には +0.002 BTC の残差がある状況
        runner.client.get_positions.side_effect = [
            [{"side": "BUY", "size": 0.002, "price": 12500000.0}],  # 1st call: 残差検知
            [],  # 2nd call: スイープ後確認（フラット）
        ]
        try:
            runner.bid = None
            runner.ask = None
            runner.ghosts = []
            runner.acc.inventory = 0.0
            runner.venue_net = 0.0

            current_time = [1000.0]
            def fake_time():
                return current_time[0]
            def fake_sleep(secs):
                current_time[0] += secs

            with patch("time.time", side_effect=fake_time):
                with patch("time.sleep", side_effect=fake_sleep):
                    res = runner.flatten(reason="operator_stop")

            runner.client.send_order.assert_not_called()
            self.assertAlmostEqual(runner.venue_net, 0.002)
            self.assertFalse(res["flat_ok"])
            self.assertTrue(res["leftover_unconfirmed"])
            self.assertEqual(runner.reduce_only_side, "SELL")
            self.assertIn("reduce_only", str(res["actions"]))
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_flatten_waits_out_local_rate_limit_and_sweeps_venue(self):
        """Stop must not abort flatten when the 3s/interval window is full.

        Last night: predicted BUY made local net=0, cancel_all was throttled,
        process died, venue SHORT sat until a manual cover.
        """
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        from unittest.mock import MagicMock, patch
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.client.max_order_size = 0.01
        runner.client.get_positions.side_effect = [
            [{"side": "BUY", "size": 0.001, "price": 10000000.0}],
            [],
        ]
        runner.client.send_order.return_value = {"child_order_acceptance_id": "JRF-SWEEP"}
        runner.verify_venue_on_flatten = True
        runner.last_api_ts = 999.9
        runner.request_history.extend([999.4, 999.8])
        runner.client.get_positions.side_effect = [
            [{"side": "SELL", "size": 0.002, "price": 12584279.0}],
            [],
        ]
        try:
            runner.bid = WorkingOrder(
                side="BUY", price=12614181.0, size=0.001,
                acceptance_id="JRF-B", posted_at=990.0, remaining=0.0, optimistic=True,
            )
            runner.ask = WorkingOrder(
                side="SELL", price=12614102.0, size=0.001,
                acceptance_id="JRF-S", posted_at=991.0, remaining=0.001,
            )
            runner.acc.inventory = 0.0
            runner.venue_net = 0.0

            current_time = [1000.0]
            def fake_time():
                return current_time[0]
            def fake_sleep(secs):
                current_time[0] += secs

            with patch("time.time", side_effect=fake_time):
                with patch("time.sleep", side_effect=fake_sleep):
                    res = runner.flatten(reason="A:cum_pnl<=-80.0bp (-96.56)")

            runner.client.cancel_all_child_orders.assert_called()
            runner.client.send_order.assert_not_called()
            self.assertFalse(res["flat_ok"])
            self.assertTrue(res["leftover_unconfirmed"])
            self.assertAlmostEqual(runner.venue_net, -0.002)
            self.assertEqual(runner.reduce_only_side, "BUY")
            self.assertIn("reduce_only", str(res["actions"]))
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_active_quoting_wall_collapse(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            working = WorkingOrder(
                side="BUY",
                price=12500000.0,
                size=0.001,
                acceptance_id="JRF-WALL",
                posted_at=100.0,
                wall_price=12499000.0,
            )
            # 壁（12,499,000）が存在しない板
            bids = [{"price": 12500000.0, "size": 0.01}, {"price": 12498000.0, "size": 0.01}]
            reason = runner.evaluate_working_order_lifecycle(
                working,
                target_price=12500000.0,
                target_wall=12499000.0,
                best_bid=12500000.0,
                best_ask=12502000.0,
                levels=bids,
            )
            self.assertEqual(reason, "SHIELD_WALL_COLLAPSE")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_active_quoting_head_of_line_toxic_surge(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            working = WorkingOrder(
                side="BUY",
                price=12500000.0,
                size=0.001,
                acceptance_id="JRF-HEAD",
                posted_at=100.0,
                wall_price=12499000.0,
            )
            # 自指値が最良気配（12,500,000）で先頭に立ち、かつ OFI/WOBI が急激に売り圧力極大
            bids = [{"price": 12500000.0, "size": 0.08}, {"price": 12499000.0, "size": 0.20}]
            reason = runner.evaluate_working_order_lifecycle(
                working,
                target_price=12500000.0,
                target_wall=12499000.0,
                best_bid=12500000.0,
                best_ask=12501000.0,
                levels=bids,
                wobi=-0.50,
                ofi=-0.10,
            )
            self.assertEqual(reason, "HEAD_OF_LINE_TOXIC_SURGE")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_dynamic_position_unwind_support_collapse(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.venue_net = 0.001  # LONG
            # 買い板が薄く（0.015 BTC）、売り板が圧倒的に厚い（0.25 BTC）
            bids = [{"price": 12500000.0, "size": 0.015}]
            asks = [{"price": 12501000.0, "size": 0.15}, {"price": 12502000.0, "size": 0.10}]
            reason = runner.evaluate_dynamic_position_unwind(bids, asks, wobi=0.0, ofi=0.0, now=100.0)
            self.assertEqual(reason, "UNWIND_SUPPORT_COLLAPSE")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_dynamic_position_unwind_toxic_ofi_reversal(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.venue_net = 0.001  # LONG
            bids = [{"price": 12500000.0, "size": 0.10}]
            asks = [{"price": 12501000.0, "size": 0.10}]
            # 買い板は普通だが、OFIが急激に -0.20 の売り流出
            reason = runner.evaluate_dynamic_position_unwind(bids, asks, wobi=0.0, ofi=-0.20, now=100.0)
            self.assertEqual(reason, "UNWIND_TOXIC_OFI_REVERSAL")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_unwind_refuses_market_when_local_and_venue_signs_disagree(self):
        """Local LONG + venue SHORT must not MARKET SELL (the 12:25 incident)."""
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.send_discord = MagicMock()
        runner.client.get_positions.return_value = [
            {"side": "SELL", "size": 0.003, "price": 12483966.0},
        ]
        try:
            runner.venue_net = 0.004
            runner.acc.inventory = 0.004
            runner._execute_smart_unwind("UNWIND_SUPPORT_COLLAPSE")
            runner.client.send_order.assert_not_called()
            self.assertAlmostEqual(runner.venue_net, -0.003)
            self.assertAlmostEqual(runner.acc.inventory, -0.003)
            self.assertTrue(runner.in_safe_rest())
            self.assertEqual(runner.rest_reason, "inventory_mismatch")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_unwind_markets_venue_size_not_local_inventory(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.send_discord = MagicMock()
        runner.client.get_positions.return_value = [
            {"side": "BUY", "size": 0.001, "price": 12500000.0},
        ]
        try:
            runner.venue_net = 0.004
            runner.acc.inventory = 0.004
            runner._execute_smart_unwind("UNWIND_SUPPORT_COLLAPSE")
            runner.client.send_order.assert_not_called()
            self.assertAlmostEqual(runner.venue_net, 0.001)
            self.assertEqual(runner.reduce_only_side, "SELL")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_unwind_never_sends_market(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.send_discord = MagicMock()
        runner.client.get_positions.return_value = [
            {"side": "BUY", "size": 0.001, "price": 12500000.0},
        ]
        try:
            runner.venue_net = 0.001
            runner.acc.inventory = 0.001
            runner._execute_smart_unwind("UNWIND_SUPPORT_COLLAPSE")
            runner.client.send_order.assert_not_called()
            self.assertEqual(runner.reduce_only_side, "SELL")
            self.assertFalse(runner.in_safe_rest())
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_decide_escalate_only_stuck_box(self):
        self.assertIsNone(
            decide_escalate(
                unwind_now=True, unwind_hits=1, armed_age_sec=5.0, adverse_bp=40.0, market_sent=False
            )
        )
        self.assertIsNone(
            decide_escalate(
                unwind_now=True, unwind_hits=3, armed_age_sec=30.0, adverse_bp=9.0, market_sent=False
            )
        )
        self.assertEqual(
            decide_escalate(
                unwind_now=False, unwind_hits=5, armed_age_sec=60.0, adverse_bp=40.0, market_sent=False
            ),
            "MARKET",
        )
        self.assertIsNone(
            decide_escalate(
                unwind_now=True, unwind_hits=5, armed_age_sec=60.0, adverse_bp=40.0, market_sent=True
            )
        )
        self.assertEqual(
            decide_escalate(
                unwind_now=True, unwind_hits=3, armed_age_sec=30.0, adverse_bp=10.0, market_sent=False
            ),
            "MARKET",
        )

    def test_instant_toxic_cover_does_not_escalate(self):
        """23:48 type: no UNWIND, 32s hold — market is forbidden."""
        self.assertIsNone(
            decide_escalate(
                unwind_now=False, unwind_hits=0, armed_age_sec=32.0, adverse_bp=31.0, market_sent=False
            )
        )

    def test_adverse_bp_direction(self):
        self.assertAlmostEqual(unrealized_adverse_bp(0.001, 12617512, 12558957), 46.41, places=1)
        self.assertAlmostEqual(unrealized_adverse_bp(-0.001, 12588488, 12628332), 31.66, places=1)
        self.assertIsNone(unrealized_adverse_bp(0.0, 12600000, 12600000))

    def test_escalate_market_once_after_stuck(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.send_discord = MagicMock()
        runner.client.get_positions.return_value = [
            {"side": "BUY", "size": 0.001, "price": 12617512.0},
        ]
        runner.client.send_order.return_value = {"child_order_acceptance_id": "JRF-ESC"}
        runner._wait_for_api = MagicMock(return_value=True)
        runner._can_call_api = MagicMock(return_value=True)
        try:
            runner.venue_net = 0.001
            runner.venue_avg = 12617512.0
            runner.acc.inventory = 0.001
            runner.reduce_only_side = "SELL"
            runner.reduce_armed_at = 1000.0
            runner.unwind_hits = 3
            runner._maybe_send_escalate_market(12558957.0, True, 1035.0)
            runner.client.send_order.assert_called_once()
            args, kwargs = runner.client.send_order.call_args
            self.assertEqual(args[1], "SELL")
            self.assertEqual(args[2], 0.001)
            self.assertEqual(args[3], "MARKET")
            self.assertTrue(runner.escalate_market_sent)
            runner._maybe_send_escalate_market(12550000.0, True, 1070.0)
            self.assertEqual(runner.client.send_order.call_count, 1)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_escalate_refuses_sign_mismatch(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.send_discord = MagicMock()
        runner.client.get_positions.return_value = [
            {"side": "SELL", "size": 0.001, "price": 12600000.0},
        ]
        try:
            runner.venue_net = 0.001
            runner.venue_avg = 12617512.0
            runner.acc.inventory = 0.001
            runner.reduce_only_side = "SELL"
            runner.reduce_armed_at = 1000.0
            runner.unwind_hits = 5
            runner._maybe_send_escalate_market(12550000.0, True, 1040.0)
            runner.client.send_order.assert_not_called()
            self.assertTrue(runner.in_safe_rest())
            self.assertEqual(runner.rest_reason, "inventory_mismatch")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_escalate_sweep_size_full_net(self):
        self.assertEqual(escalate_sweep_size(0.001), 0.001)
        self.assertEqual(escalate_sweep_size(-0.002), 0.002)
        self.assertEqual(escalate_sweep_size(0.003), 0.003)
        self.assertEqual(escalate_sweep_size(0.004), 0.004)
        self.assertEqual(escalate_sweep_size(0.009), 0.004)
        self.assertEqual(escalate_sweep_size(0.0), 0.0)
        self.assertEqual(escalate_action(0.003), "CLOSE_LONG")
        self.assertEqual(escalate_action(-0.002), "COVER_SHORT")

    def test_escalate_sweeps_full_short(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.send_discord = MagicMock()
        runner.client.max_order_size = 0.004
        runner.client.get_positions.return_value = [
            {"side": "SELL", "size": 0.002, "price": 12578184.0},
        ]
        runner.client.send_order.return_value = {"child_order_acceptance_id": "JRF-ESC-2"}
        runner._wait_for_api = MagicMock(return_value=True)
        runner._can_call_api = MagicMock(return_value=True)
        try:
            runner.venue_net = -0.002
            runner.venue_avg = 12578184.0
            runner.acc.inventory = -0.002
            runner.reduce_only_side = "BUY"
            runner.reduce_armed_at = 1000.0
            runner.unwind_hits = 3
            runner._maybe_send_escalate_market(12595000.0, True, 1035.0)
            runner.client.send_order.assert_called_once()
            args, _kwargs = runner.client.send_order.call_args
            self.assertEqual(args[1], "BUY")
            self.assertEqual(args[2], 0.002)
            self.assertEqual(args[3], "MARKET")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_escalate_sweeps_full_long(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.send_discord = MagicMock()
        runner.client.max_order_size = 0.004
        runner.client.get_positions.return_value = [
            {"side": "BUY", "size": 0.003, "price": 12570000.0},
        ]
        runner.client.send_order.return_value = {"child_order_acceptance_id": "JRF-ESC-3"}
        runner._wait_for_api = MagicMock(return_value=True)
        runner._can_call_api = MagicMock(return_value=True)
        try:
            runner.venue_net = 0.003
            runner.venue_avg = 12570000.0
            runner.acc.inventory = 0.003
            runner.reduce_only_side = "SELL"
            runner.reduce_armed_at = 1000.0
            runner.unwind_hits = 4
            runner._maybe_send_escalate_market(12550000.0, True, 1040.0)
            args, _kwargs = runner.client.send_order.call_args
            self.assertEqual(args[1], "SELL")
            self.assertEqual(args[2], 0.003)
            self.assertEqual(args[3], "MARKET")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_aggressive_unwind_limit_stays_maker(self):
        bid, ask = 12500000.0, 12502000.0
        sell_px, sell_why = aggressive_unwind_limit_px("SELL", bid, ask, [], [])
        buy_px, buy_why = aggressive_unwind_limit_px("BUY", bid, ask, [], [])
        self.assertEqual(sell_px, bid + 1.0)
        self.assertEqual(buy_px, ask - 1.0)
        self.assertEqual(sell_why, "UNWIND_AGGRESSIVE_INSIDE")
        self.assertEqual(buy_why, "UNWIND_AGGRESSIVE_INSIDE")
        sell_q = MMQuote(ask_price=sell_px, has_ask=True, pull_reason_ask=sell_why)
        sell_q = enforce_maker_only(sell_q, bid, ask)
        self.assertTrue(sell_q.has_ask)
        buy_q = MMQuote(bid_price=buy_px, has_bid=True, pull_reason_bid=buy_why)
        buy_q = enforce_maker_only(buy_q, bid, ask)
        self.assertTrue(buy_q.has_bid)

    def test_apply_reduce_only_is_aggressive(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            runner.reduce_only_side = "SELL"
            runner.reduce_only_reason = "UNWIND_SUPPORT_COLLAPSE"
            q = MMQuote(
                bid_price=12500000.0, ask_price=12502000.0, has_bid=True, has_ask=True,
                pull_reason_bid="", pull_reason_ask="",
            )
            out = runner._apply_reduce_only_quote(q, 12500000.0, 12502000.0, [], [])
            self.assertFalse(out.has_bid)
            self.assertTrue(out.has_ask)
            self.assertEqual(out.ask_price, 12500001.0)
            self.assertEqual(out.pull_reason_ask, "UNWIND_AGGRESSIVE_INSIDE")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_escalate_long_fires_after_unwind_signal_drops(self):
        """CLOSE_LONG sweep after 3 misses + 30s + 10bp even if unwind_now is false."""
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        runner.client = MagicMock()
        runner.send_discord = MagicMock()
        runner.client.max_order_size = 0.004
        runner.client.get_positions.return_value = [
            {"side": "BUY", "size": 0.002, "price": 12600000.0},
        ]
        runner.client.send_order.return_value = {"child_order_acceptance_id": "JRF-ESC-LONG"}
        runner._wait_for_api = MagicMock(return_value=True)
        runner._can_call_api = MagicMock(return_value=True)
        try:
            runner.venue_net = 0.002
            runner.venue_avg = 12600000.0
            runner.acc.inventory = 0.002
            runner.reduce_only_side = "SELL"
            runner.reduce_armed_at = 1000.0
            runner.unwind_hits = 3
            runner._maybe_send_escalate_market(12580000.0, False, 1035.0)
            runner.client.send_order.assert_called_once()
            args, _kwargs = runner.client.send_order.call_args
            self.assertEqual(args[1], "SELL")
            self.assertEqual(args[2], 0.002)
            self.assertEqual(args[3], "MARKET")
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_buy_wait_skips_new_long_in_sell_momentum(self):
        self.assertTrue(
            decide_buy_wait(
                venue_net=0.0,
                reduce_only_side=None,
                wobi=-0.20,
                ofi=0.0,
                taker_vol_bid=0.0,
                taker_vol_ask=0.0,
            )
        )
        self.assertTrue(
            decide_buy_wait(
                venue_net=0.001,
                reduce_only_side=None,
                wobi=0.0,
                ofi=-0.03,
                taker_vol_bid=0.0,
                taker_vol_ask=0.0,
            )
        )
        self.assertTrue(
            decide_buy_wait(
                venue_net=0.0,
                reduce_only_side=None,
                wobi=0.0,
                ofi=0.0,
                taker_vol_bid=0.02,
                taker_vol_ask=0.20,
            )
        )

    def test_buy_wait_never_blocks_cover_short(self):
        self.assertFalse(
            decide_buy_wait(
                venue_net=-0.001,
                reduce_only_side=None,
                wobi=-0.40,
                ofi=-0.08,
                taker_vol_bid=0.0,
                taker_vol_ask=0.20,
            )
        )
        self.assertFalse(
            decide_buy_wait(
                venue_net=0.0,
                reduce_only_side="BUY",
                wobi=-0.40,
                ofi=-0.08,
                taker_vol_bid=0.0,
                taker_vol_ask=0.20,
            )
        )

    def test_buy_wait_quiet_book_keeps_bid(self):
        self.assertFalse(
            decide_buy_wait(
                venue_net=0.0,
                reduce_only_side=None,
                wobi=-0.10,
                ofi=-0.01,
                taker_vol_bid=0.05,
                taker_vol_ask=0.05,
            )
        )

    def test_wall_ignores_one_yen_flicker(self):
        from antigravity.quant_pipeline.run_wobimm_live import wall_collapsed
        wall = 12572020.0
        flicker = [
            {"price": 12572019.0, "size": 0.20},
            {"price": 12571000.0, "size": 0.20},
        ]
        self.assertFalse(wall_collapsed("BUY", wall, flicker))
        through = [
            {"price": 12571390.0, "size": 0.20},
            {"price": 12570000.0, "size": 0.20},
        ]
        self.assertTrue(wall_collapsed("BUY", wall, through))
        nearby = [
            {"price": 12571720.0, "size": 0.20},
            {"price": 12570000.0, "size": 0.10},
        ]
        self.assertFalse(wall_collapsed("BUY", wall, nearby))
        gone = [
            {"price": 12569000.0, "size": 0.20},
            {"price": 12568000.0, "size": 0.10},
        ]
        self.assertTrue(wall_collapsed("BUY", wall, gone))

    def test_lifecycle_yank_holds_nav_until_min_life(self):
        self.assertFalse(
            lifecycle_yank_allowed("SHIELD_WALL_COLLAPSE", posted_at=100.0, now=110.0)
        )
        self.assertTrue(
            lifecycle_yank_allowed("SHIELD_WALL_COLLAPSE", posted_at=100.0, now=121.0)
        )
        self.assertTrue(
            lifecycle_yank_allowed("HEAD_OF_LINE_TOXIC_SURGE", posted_at=100.0, now=101.0)
        )
        self.assertTrue(
            lifecycle_yank_allowed("CANCEL_RUNAWAY_PULL", posted_at=100.0, now=101.0)
        )

    def test_sync_side_holds_young_shield_then_replaces(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner, WorkingOrder
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        runner._request_cancel = MagicMock(return_value=True)
        runner._post_limit = MagicMock()
        try:
            runner.bid = WorkingOrder(
                side="BUY",
                price=12572000.0,
                size=0.001,
                acceptance_id="JRF-HOLD",
                posted_at=1000.0,
                wall_price=12571000.0,
            )
            collapsed = [
                {"price": 12568000.0, "size": 0.20},
                {"price": 12567000.0, "size": 0.10},
            ]
            runner._sync_side(
                "BUY",
                True,
                12572000.0,
                12572000.0,
                now=1010.0,
                wall_price=12571000.0,
                levels=collapsed,
                best_bid=12572000.0,
                best_ask=12574000.0,
            )
            runner._request_cancel.assert_not_called()
            self.assertGreater(runner.quote_holds, 0)

            runner._sync_side(
                "BUY",
                True,
                12572000.0,
                12572000.0,
                now=1021.0,
                wall_price=12571000.0,
                levels=collapsed,
                best_bid=12572000.0,
                best_ask=12574000.0,
            )
            runner._request_cancel.assert_called_once()
            self.assertTrue(runner.side_replace_ok["BUY"])

            runner.bid = None
            runner._sync_side(
                "BUY",
                True,
                12572000.0,
                12572000.0,
                now=1024.0,
                wall_price=12571000.0,
                levels=collapsed,
                best_bid=12572000.0,
                best_ask=12574000.0,
            )
            runner._post_limit.assert_called_once()
            self.assertEqual(runner.replace_posts, 1)
            self.assertFalse(runner.side_replace_ok["BUY"])
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_tick_buy_wait_pulls_flat_bid(self):
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            snap = MagicMock()
            snap.best_bid = 10000000.0
            snap.best_ask = 10001000.0
            snap.taker_volume_bid = 0.01
            snap.taker_volume_ask = 0.05
            snap.imbalance = 0.0
            depth_bids = [{"price": 10000000.0, "size": 0.4}, {"price": 9999000.0, "size": 0.4}]
            depth_asks = [{"price": 10001000.0, "size": 0.4}, {"price": 10002000.0, "size": 0.4}]
            runner._read_depth = MagicMock(return_value=(depth_bids, depth_asks, 0.5))
            runner._poll_executions = MagicMock(return_value=[])
            runner.venue_net = 0.0
            runner._tick(snap, 2000.0)
            self.assertFalse(runner.is_toxic_bid)
            self.assertGreater(runner.buy_waits, 0)
            self.assertTrue(runner.curr_quote.pull_reason_bid.startswith("BUY_WAIT"))
            self.assertFalse(runner.curr_quote.has_bid)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_cover_wait_delays_cover_short_in_buy_pressure(self):
        self.assertTrue(
            decide_cover_wait(
                venue_net=-0.001,
                short_hold_sec=2.0,
                wobi=0.20,
                ofi=0.0,
            )
        )
        self.assertTrue(
            decide_cover_wait(
                venue_net=-0.002,
                short_hold_sec=5.0,
                wobi=0.0,
                ofi=0.03,
            )
        )

    def test_cover_wait_expires_after_timeout(self):
        self.assertFalse(
            decide_cover_wait(
                venue_net=-0.001,
                short_hold_sec=10.0,
                wobi=0.30,
                ofi=0.05,
            )
        )
        self.assertFalse(
            decide_cover_wait(
                venue_net=-0.001,
                short_hold_sec=15.0,
                wobi=0.40,
                ofi=0.10,
            )
        )

    def test_cover_wait_never_blocks_long_or_flat(self):
        self.assertFalse(
            decide_cover_wait(
                venue_net=0.0,
                short_hold_sec=2.0,
                wobi=0.30,
                ofi=0.05,
            )
        )
        self.assertFalse(
            decide_cover_wait(
                venue_net=0.001,
                short_hold_sec=2.0,
                wobi=0.30,
                ofi=0.05,
            )
        )

    def test_rate_limit_asymmetry_priority_cancel(self):
        import time
        from antigravity.quant_pipeline.run_wobimm_live import WOBIMMLiveRunner
        runner = WOBIMMLiveRunner(real=False, size=0.001)
        try:
            now = 1000.0
            # Order-slot gate uses last_order_ts (polls must not starve POST/cancel).
            runner.last_order_ts = now - 0.5  # 0.5s ago
            runner.last_api_ts = now - 0.5

            with patch("time.time", return_value=now):
                # Non-priority (new orders) blocked by 2.0s interval
                self.assertFalse(runner._can_call_api(priority=False))
                # Priority cancel allowed by 0.3s interval
                self.assertTrue(runner._can_call_api(priority=True))

                # Test 300s window limit asymmetry
                runner.last_order_ts = now - 5.0
                runner.last_api_ts = now - 5.0
                runner.request_history.clear()
                for _ in range(32):
                    runner.request_history.append(now - 100.0)

                # 32 requests in 300s: blocks non-priority (limit=30), allows priority (limit=120)
                self.assertFalse(runner._can_call_api(priority=False))
                self.assertTrue(runner._can_call_api(priority=True))
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()

    def test_instant_reconciliation_on_sign_mismatch(self):
        from antigravity.quant_pipeline.run_wobimm_live import (
            WOBIMMLiveRunner,
            WorkingOrder,
            REST_MISMATCH_SEC,
        )
        from unittest.mock import MagicMock
        runner = WOBIMMLiveRunner(real=True, size=0.001)
        try:
            now = 1000.0
            runner.venue_net = 0.001  # local thinks long
            runner.acc.inventory = 0.001
            # Add an optimistic ghost
            runner.ghosts = [
                WorkingOrder("BUY", 10000000.0, 0.001, "JRF-OPT", posted_at=now, optimistic=True, ghost=True)
            ]
            runner._pull_venue_truth = MagicMock(return_value=-0.001)  # venue is actually short
            runner._cancel_known_orders = MagicMock(return_value=(True, "ok"))

            now = 1000.0
            with patch("time.time", return_value=now):
                runner._execute_smart_unwind("UNWIND_SUPPORT_COLLAPSE")

                # Verify reconciled to venue truth
                self.assertAlmostEqual(runner.venue_net, -0.001)
                self.assertAlmostEqual(runner.acc.inventory, -0.001)
                # Verify optimistic ghosts purged
                self.assertEqual(len(runner.ghosts), 0)
                # Verify safe rest uses 30s instead of 600s
                self.assertTrue(runner.in_safe_rest(now))
                self.assertEqual(runner.rest_reason, "inventory_mismatch")
                self.assertAlmostEqual(runner.loss_rest_until - now, REST_MISMATCH_SEC)
        finally:
            if runner.exec_fp:
                runner.exec_fp.close()


if __name__ == "__main__":
    unittest.main()
