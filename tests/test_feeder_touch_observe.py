"""D2 FeederTouchObserve classification unit tests. No network."""
import json
import tempfile
import unittest
from pathlib import Path

from antigravity.quant_pipeline.feeder_board_source import FeederTouchObserve


class TestFeederTouchObserve(unittest.TestCase):
    def test_board_ts_align_touch_skew_and_orphan(self):
        with tempfile.TemporaryDirectory() as tmp:
            latest = Path(tmp) / "latest.json"
            execs = Path(tmp) / "executions.jsonl"
            health = Path(tmp) / "health.json"
            health.write_text(
                json.dumps({"connected": True, "stale": False, "metrics": {"drops": 0, "reconnects": 0}}),
                encoding="utf-8",
            )
            execs.write_text("", encoding="utf-8")
            obs = FeederTouchObserve(latest_path=latest, exec_path=execs, health_path=health)
            obs.start()
            t0 = 1_700_000_000_000
            for ts, bid, ask in ((t0, 100.0, 101.0), (t0 + 1000, 200.0, 201.0)):
                latest.write_text(
                    json.dumps(
                        {
                            "board_wall_ms": ts,
                            "wall_ms": ts + 5,
                            "best_bid": bid,
                            "best_ask": ask,
                            "stale": False,
                            "awaiting_snapshot": False,
                        }
                    ),
                    encoding="utf-8",
                )
                obs.poll_feeder()
            # Exact touch at board_ts
            obs._primary.append({"wall_ms": t0 + 10, "best_bid": 100.0, "best_ask": 101.0})
            # Aligned board_ts but dual-WS touch skew (small mid gap) — explained
            obs._primary.append({"wall_ms": t0 + 1005, "best_bid": 200.0, "best_ask": 205.0})
            # Orphan: no feeder board_ts within ALIGN_MS
            obs._primary.append({"wall_ms": t0 + 50_000, "best_bid": 300.0, "best_ask": 301.0})
            obs.samples = 3
            report = obs.report()
            self.assertEqual(report["parity"]["exact"], 1)
            self.assertEqual(report["parity"]["touch_skew"], 1)
            self.assertEqual(report["parity"]["unexplained"], 1)
            self.assertEqual(report["parity"]["compared"], 2)
            self.assertAlmostEqual(report["parity"]["board_ts_rate"], 2 / 3)
            execs.write_text(json.dumps({"rows": [{"id": 1}]}) + "\n", encoding="utf-8")
            obs.poll_feeder()
            report2 = obs.report()
            self.assertFalse(report2["executions"]["truncated"])

    def test_structural_mid_gap_is_unexplained(self):
        with tempfile.TemporaryDirectory() as tmp:
            latest = Path(tmp) / "latest.json"
            execs = Path(tmp) / "executions.jsonl"
            health = Path(tmp) / "health.json"
            health.write_text(
                json.dumps({"connected": True, "stale": False, "metrics": {"drops": 0, "reconnects": 0}}),
                encoding="utf-8",
            )
            execs.write_text("", encoding="utf-8")
            obs = FeederTouchObserve(latest_path=latest, exec_path=execs, health_path=health)
            obs.start()
            t0 = 1_700_000_000_000
            latest.write_text(
                json.dumps(
                    {
                        "board_wall_ms": t0,
                        "wall_ms": t0,
                        "best_bid": 100.0,
                        "best_ask": 101.0,
                        "stale": False,
                        "awaiting_snapshot": False,
                    }
                ),
                encoding="utf-8",
            )
            obs.poll_feeder()
            obs._primary.append({"wall_ms": t0 + 5, "best_bid": 100_000.0, "best_ask": 100_001.0})
            obs.samples = 1
            report = obs.report()
            self.assertEqual(report["parity"]["compared"], 1)
            self.assertEqual(report["parity"]["unexplained"], 1)
            self.assertEqual(report["parity"]["touch_skew"], 0)


if __name__ == "__main__":
    unittest.main()
