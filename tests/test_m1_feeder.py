"""Phase M1 unit tests. No network."""
import json
import queue
import tempfile
import time
import unittest
from pathlib import Path

from antigravity.quant_pipeline.m1_feeder import (
    ExecJournal,
    MarketFeeder,
    OrderBookReplica,
    RawEvent,
    deterministic_replay,
    parity_against_rows,
    percentiles,
    replay_jsonl,
)

FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "m1_raw_sample.jsonl"
if not FIXTURE.exists():
    FIXTURE = Path(__file__).resolve().parent / "fixtures" / "m1_raw_sample.jsonl"


def _event(kind: str, payload, seq: int = 1, mono: int = None) -> RawEvent:
    return RawEvent(
        seq=seq,
        kind=kind,
        recv_mono_ns=mono if mono is not None else time.monotonic_ns(),
        recv_wall_ms=seq * 1000,
        payload=payload,
        channel=kind,
    )


class TestM1Feeder(unittest.TestCase):
    def test_percentiles_empty_and_rank(self):
        self.assertIsNone(percentiles([])["p50"])
        got = percentiles([1, 2, 3, 4])
        self.assertEqual(got["p50"], 2)
        self.assertEqual(got["max"], 4)

    def test_snapshot_delta_and_zero_size(self):
        book = OrderBookReplica()
        book.apply(_event("snapshot", {
            "bids": [{"price": 100, "size": 1}, {"price": 0, "size": 5}],
            "asks": [{"price": 102, "size": 2}],
        }, seq=1))
        self.assertEqual(book.bids, {100.0: 1.0})
        self.assertFalse(book.stale)
        book.apply(_event("delta", {"bids": [{"price": 100, "size": 0}], "asks": [{"price": 103, "size": 1}]}, seq=2))
        self.assertNotIn(100.0, book.bids)
        self.assertEqual(book.asks[103.0], 1.0)
        self.assertEqual(book.top()["best_ask"], 102.0)

    def test_disconnect_ignores_delta_until_snapshot(self):
        book = OrderBookReplica()
        book.apply(_event("snapshot", {"bids": [{"price": 100, "size": 1}], "asks": [{"price": 101, "size": 1}]}))
        book.apply(_event("ws_close", {}))
        self.assertTrue(book.awaiting_snapshot)
        book.apply(_event("delta", {"bids": [{"price": 100, "size": 9}]}))
        self.assertEqual(book.bids[100.0], 1.0)
        self.assertEqual(book.ignored_deltas, 1)
        book.apply(_event("snapshot", {"bids": [{"price": 110, "size": 1}], "asks": [{"price": 111, "size": 1}]}))
        self.assertEqual(book.bids, {110.0: 1.0})
        self.assertFalse(book.stale)

    def test_execution_does_not_refresh_board_age(self):
        book = OrderBookReplica()
        book.apply(_event("snapshot", {"bids": [{"price": 100, "size": 1}], "asks": [{"price": 101, "size": 1}]}, mono=1_000_000))
        before = book.board_mono_ns
        book.apply(_event("execution", [{"id": 1, "price": 101, "size": 0.1, "side": "BUY"}], mono=9_000_000))
        self.assertEqual(book.board_mono_ns, before)
        self.assertEqual(book.execs._seq, 1)

    def test_exec_journal_is_non_destructive(self):
        journal = ExecJournal(maxlen=10)
        journal.append([{"id": 1}, {"id": 2}])
        first = journal.read("a")
        second = journal.read("b")
        self.assertEqual([row["id"] for row in first["rows"]], [1, 2])
        self.assertEqual([row["id"] for row in second["rows"]], [1, 2])
        self.assertEqual(journal.read("a")["rows"], [])
        self.assertEqual(len(journal._rows), 2)

        lagged_journal = ExecJournal(maxlen=2)
        lagged_journal.append([{"id": 1}])
        self.assertEqual(lagged_journal.read("b")["rows"][0]["id"], 1)
        lagged_journal.append([{"id": 2}, {"id": 3}, {"id": 4}])
        lagged = lagged_journal.read("b")
        self.assertGreaterEqual(lagged["gap"], 1)
        self.assertEqual([row["id"] for row in lagged["rows"]], [3, 4])

    def test_full_queue_does_not_block(self):
        feeder = MarketFeeder(inbound_max=1)
        payload = json.dumps({
            "method": "channelMessage",
            "params": {"channel": "lightning_board_FX_BTC_JPY", "message": {"bids": [], "asks": []}},
        })
        feeder.handle_message(payload)
        started = time.monotonic()
        feeder.handle_message(payload)
        self.assertLess(time.monotonic() - started, 0.05)
        self.assertEqual(feeder.metrics.drops, 1)
        self.assertEqual(feeder.inbound.qsize(), 1)

    def test_worker_applies_and_logs_without_sharing_the_socket_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            from antigravity.quant_pipeline.m1_feeder import AsyncRawLog

            log = AsyncRawLog(Path(tmp) / "raw.jsonl")
            feeder = MarketFeeder(raw_log=log)
            feeder.start()
            msg = json.dumps({
                "method": "channelMessage",
                "params": {
                    "channel": "lightning_board_snapshot_FX_BTC_JPY",
                    "message": {"bids": [{"price": 10, "size": 1}], "asks": [{"price": 11, "size": 1}]},
                },
            })
            feeder.handle_message(msg)
            deadline = time.time() + 2
            while time.time() < deadline and not feeder.tops:
                time.sleep(0.01)
            feeder.stop()
            self.assertTrue(feeder.tops)
            self.assertGreaterEqual(log.written, 1)
            text = (Path(tmp) / "raw.jsonl").read_text(encoding="utf-8")
            self.assertIn("snapshot", text)

    def test_replay_is_deterministic(self):
        report = deterministic_replay(FIXTURE)
        self.assertTrue(report["identical"])
        self.assertEqual(report["events"], 7)
        self.assertEqual(report["final"]["best_bid"], 110.0)
        self.assertEqual(report["final"]["best_ask"], 111.0)

    def test_replay_fixture(self):
        report = replay_jsonl(FIXTURE)
        self.assertEqual(report["events"], 7)
        self.assertEqual(report["ignored_deltas"], 2)
        self.assertEqual(report["top"]["best_bid"], 110.0)
        self.assertEqual(report["top"]["best_ask"], 111.0)
        self.assertFalse(report["top"]["stale"])
        self.assertEqual(report["exec_seq"], 1)

    def test_parity_window(self):
        tops = [
            {"wall_ms": 1000, "best_bid": 10, "best_ask": 11, "mid": 10.5},
            {"wall_ms": 2000, "best_bid": 12, "best_ask": 13, "mid": 12.5},
        ]
        rows = [
            {"wall_ms": 1005, "best_bid": 10, "best_ask": 11},
            {"wall_ms": 9000, "best_bid": 12, "best_ask": 13},
        ]
        got = parity_against_rows(tops, rows, max_dt_ms=50)
        self.assertEqual(got["compared"], 1)
        self.assertEqual(got["exact_within_0_1jpy"], 1)


if __name__ == "__main__":
    unittest.main()
