"""Honest paper fill — queue + cancel RTT. No venue POST."""
from __future__ import annotations

import unittest

from antigravity.quant_pipeline.honest_paper_fill import (
    CANCEL_RTT_SEC,
    MAX_QUEUE_AHEAD_BTC,
    HonestPaperBook,
    book_crosses,
    honest_enter_px,
    inside_tick_px,
    micro_veto,
    optimistic_touch,
    prefill_should_pull,
    print_hits_quote,
    queue_ahead,
    queue_join_ok,
    taker_volumes,
)


def _lvl(price: float, size: float) -> dict:
    return {"price": price, "size": size}


class QueueAndTouchTests(unittest.TestCase):
    def test_queue_joins_back_of_same_level(self):
        bids = [_lvl(100.0, 0.4), _lvl(99.0, 0.2)]
        self.assertAlmostEqual(queue_ahead(bids, 100.0, "BUY"), 0.4)
        self.assertAlmostEqual(queue_ahead(bids, 99.0, "BUY"), 0.6)

    def test_improve_bid_has_no_queue(self):
        bids = [_lvl(100.0, 0.4)]
        self.assertAlmostEqual(queue_ahead(bids, 101.0, "BUY"), 0.0)

    def test_queue_join_rejects_thick_book(self):
        bids = [_lvl(100.0, 0.5)]
        ok, q, why = queue_join_ok(bids, 100.0, "BUY")
        self.assertFalse(ok)
        self.assertAlmostEqual(q, 0.5)
        self.assertIn("QUEUE_TOO_DEEP", why)

    def test_inside_tick_buys_above_wall(self):
        self.assertEqual(inside_tick_px("BUY", 100.0, 102.0), 101.0)
        self.assertEqual(inside_tick_px("BUY", 100.0, 101.0), 100.0)

    def test_honest_enter_uses_inside_when_wall_is_thick(self):
        bids = [_lvl(100.0, 0.5)]
        px, ok, why = honest_enter_px("BUY", 100.0, 102.0, bids, preferred=100.0)
        self.assertTrue(ok)
        self.assertEqual(px, 101.0)
        self.assertEqual(why, "INSIDE_TICK")

    def test_honest_enter_rejects_when_no_room_and_wall_thick(self):
        bids = [_lvl(100.0, 0.5)]
        px, ok, why = honest_enter_px("BUY", 100.0, 101.0, bids, preferred=100.0)
        self.assertFalse(ok)
        self.assertIn("QUEUE_TOO_DEEP", why)

    def test_queue_join_allows_thin_book(self):
        bids = [_lvl(100.0, MAX_QUEUE_AHEAD_BTC)]
        ok, q, why = queue_join_ok(bids, 100.0, "BUY")
        self.assertTrue(ok)
        self.assertAlmostEqual(q, MAX_QUEUE_AHEAD_BTC)
        self.assertIn("QUEUE_THIN", why)

    def test_optimistic_fills_on_cross_regardless_of_queue(self):
        src = optimistic_touch("BUY", 100.0, [], best_bid=99.0, best_ask=100.0)
        self.assertEqual(src, "BOOK_CROSS")
        self.assertTrue(book_crosses("BUY", 100.0, 99.0, 100.0))

    def test_print_hits_only_opposite_through(self):
        self.assertGreater(print_hits_quote("BUY", 100.0, {"side": "SELL", "price": 100.0, "size": 0.01}), 0)
        self.assertEqual(print_hits_quote("BUY", 100.0, {"side": "BUY", "price": 100.0, "size": 0.01}), 0.0)
        self.assertEqual(print_hits_quote("BUY", 100.0, {"side": "SELL", "price": 101.0, "size": 0.01}), 0.0)

    def test_taker_volumes_cvd(self):
        buy, sell, cvd = taker_volumes(
            [
                {"side": "BUY", "size": 0.04},
                {"side": "SELL", "size": 0.01},
            ]
        )
        self.assertAlmostEqual(buy, 0.04)
        self.assertAlmostEqual(sell, 0.01)
        self.assertAlmostEqual(cvd, 0.03)

    def test_micro_veto_blocks_buy_on_sell_taker(self):
        hit, sz, why = micro_veto("BUY", [{"side": "SELL", "size": 0.02, "price": 100.0}])
        self.assertTrue(hit)
        self.assertAlmostEqual(sz, 0.02)
        self.assertIn("MICRO_VETO", why)

    def test_micro_veto_allows_buy_on_small_noise(self):
        hit, sz, why = micro_veto("BUY", [{"side": "SELL", "size": 0.001, "price": 100.0}])
        self.assertFalse(hit)
        self.assertEqual(why, "")

    def test_micro_veto_blocks_sell_on_buy_taker(self):
        hit, _, why = micro_veto("SELL", [{"side": "BUY", "size": 0.03, "price": 101.0}])
        self.assertTrue(hit)
        self.assertIn("buy_taker", why)

    def test_prefill_pulls_when_prints_eat_ahead(self):
        pull, eat, why = prefill_should_pull(
            "BUY", 100.0, 0.008, [{"side": "SELL", "price": 100.0, "size": 0.003}]
        )
        self.assertTrue(pull)
        self.assertAlmostEqual(eat, 0.003)
        self.assertIn("PREFILL_PULL", why)

    def test_prefill_quiet_when_no_through_prints(self):
        pull, eat, why = prefill_should_pull(
            "BUY", 100.0, 0.008, [{"side": "BUY", "price": 101.0, "size": 0.05}]
        )
        self.assertFalse(pull)
        self.assertEqual(eat, 0.0)
        self.assertEqual(why, "")


class HonestBookTests(unittest.TestCase):
    def setUp(self):
        self.book = HonestPaperBook(rtt_sec=CANCEL_RTT_SEC)

    def test_cross_blocked_while_queue_remains(self):
        self.book.post("BUY", 100.0, 0.001, [_lvl(100.0, 0.5)], now=0.0)
        fills = self.book.consume([], best_bid=99.0, best_ask=100.0, now=0.0)
        self.assertEqual(fills, [])
        self.assertEqual(self.book.blocked_cross, 1)
        self.assertIsNotNone(self.book.bid)

    def test_queue_then_fill(self):
        self.book.post("BUY", 100.0, 0.001, [_lvl(100.0, 0.3)], now=0.0)
        prints = [{"side": "SELL", "price": 100.0, "size": 0.2}]
        self.assertEqual(self.book.consume(prints, 99.0, 101.0, 0.0), [])
        self.assertAlmostEqual(self.book.bid.queue_left, 0.1)
        prints = [{"side": "SELL", "price": 100.0, "size": 0.2}]
        fills = self.book.consume(prints, 99.0, 101.0, 1.0)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0][1], "QUEUE_TRADE")
        self.assertIsNone(self.book.bid)

    def test_head_cross_when_queue_empty(self):
        self.book.post("BUY", 100.0, 0.001, [_lvl(99.0, 0.2)], now=0.0)
        self.assertAlmostEqual(self.book.bid.queue_left, 0.0)
        fills = self.book.consume([], best_bid=99.0, best_ask=100.0, now=0.0)
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0][1], "HEAD_CROSS")

    def test_cancel_still_fillable_inside_rtt(self):
        self.book.post("BUY", 100.0, 0.001, [_lvl(99.0, 0.2)], now=0.0)
        self.book.request_cancel("BUY", now=1.0)
        self.assertIsNone(self.book.bid)
        fills = self.book.consume([], best_bid=99.0, best_ask=100.0, now=1.0 + CANCEL_RTT_SEC - 0.01)
        self.assertEqual(len(fills), 1)
        self.assertEqual(self.book.rtt_fills, 1)

    def test_cancel_dead_after_rtt(self):
        self.book.post("BUY", 100.0, 0.001, [_lvl(99.0, 0.2)], now=0.0)
        self.book.request_cancel("BUY", now=1.0)
        fills = self.book.consume([], best_bid=99.0, best_ask=100.0, now=1.0 + CANCEL_RTT_SEC + 0.01)
        self.assertEqual(fills, [])
        self.assertEqual(self.book.dying, [])

    def test_kill_side_prevents_fill_without_rtt(self):
        self.book.post("BUY", 100.0, 0.001, [_lvl(99.0, 0.2)], now=0.0)
        self.book.kill_side("BUY")
        self.assertIsNone(self.book.bid)
        fills = self.book.consume([], best_bid=99.0, best_ask=100.0, now=0.05)
        self.assertEqual(fills, [])
        self.assertEqual(self.book.dying, [])
        self.assertEqual(self.book.rtt_fills, 0)

    def test_requote_does_not_keep_old_live(self):
        self.book.post("BUY", 100.0, 0.001, [_lvl(100.0, 0.4)], now=0.0)
        self.book.post("BUY", 101.0, 0.001, [_lvl(100.0, 0.4)], now=1.0)
        self.assertEqual(self.book.bid.price, 101.0)
        self.assertAlmostEqual(self.book.bid.queue_left, 0.0)
        self.assertEqual(len(self.book.dying), 1)
        self.assertEqual(self.book.dying[0].price, 100.0)


class StrictOwnSizeDepletionTests(unittest.TestCase):
    """WOBIMM5: touch print alone must not fill — need own size through."""

    def test_touch_print_does_not_fill_at_head(self):
        book = HonestPaperBook(strict_own_size=True)
        book.post("BUY", 100.0, 0.001, [], now=0.0)  # head: queue_ahead=0
        self.assertAlmostEqual(book.bid.own_left, 0.001)
        fills = book.consume(
            [{"side": "SELL", "price": 100.0, "size": 0.0005}],
            best_bid=99.0,
            best_ask=101.0,
            now=0.1,
        )
        self.assertEqual(fills, [])
        self.assertAlmostEqual(book.bid.own_left, 0.0005)

    def test_own_size_through_fills(self):
        book = HonestPaperBook(strict_own_size=True)
        book.post("BUY", 100.0, 0.001, [], now=0.0)
        fills = book.consume(
            [{"side": "SELL", "price": 100.0, "size": 0.001}],
            best_bid=99.0,
            best_ask=101.0,
            now=0.1,
        )
        self.assertEqual(len(fills), 1)
        self.assertEqual(fills[0][1], "QUEUE_TRADE")

    def test_queue_ahead_then_own_size(self):
        book = HonestPaperBook(strict_own_size=True)
        book.post("BUY", 100.0, 0.001, [_lvl(100.0, 0.002)], now=0.0)
        self.assertAlmostEqual(book.bid.queue_left, 0.002)
        # Eat ahead only — no fill yet
        fills = book.consume(
            [{"side": "SELL", "price": 100.0, "size": 0.002}],
            best_bid=99.0,
            best_ask=101.0,
            now=0.1,
        )
        self.assertEqual(fills, [])
        self.assertAlmostEqual(book.bid.queue_left, 0.0)
        self.assertAlmostEqual(book.bid.own_left, 0.001)
        fills = book.consume(
            [{"side": "SELL", "price": 100.0, "size": 0.001}],
            best_bid=99.0,
            best_ask=101.0,
            now=0.2,
        )
        self.assertEqual(len(fills), 1)

    def test_book_cross_blocked_until_own_eaten(self):
        book = HonestPaperBook(strict_own_size=True)
        book.post("BUY", 100.0, 0.001, [], now=0.0)
        fills = book.consume([], best_bid=99.0, best_ask=100.0, now=0.1)
        self.assertEqual(fills, [])
        self.assertEqual(book.blocked_cross, 1)


if __name__ == "__main__":
    unittest.main()
