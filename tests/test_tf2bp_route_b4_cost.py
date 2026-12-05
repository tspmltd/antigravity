"""CSR-617 Route B4 — cost observe. Economic PASS forbidden."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from antigravity.quant_pipeline.tf2bp_route_b4_cost_observe import (
    maker_entry_inside_bp,
    observe,
    spread_bp,
    taker_round_trip_bp,
)


class TestRouteB4Cost(unittest.TestCase):
    def test_formulas(self):
        mid = 10_000_000.0
        self.assertAlmostEqual(spread_bp(9_999_000.0, 10_001_000.0, mid), 2.0)
        self.assertAlmostEqual(taker_round_trip_bp(2.0), 2.0)
        self.assertAlmostEqual(maker_entry_inside_bp(2.0, 0.97), 0.06)
        self.assertGreater(maker_entry_inside_bp(2.0), 0.0)

    def test_observe_never_economic_pass(self):
        tmp = tempfile.TemporaryDirectory()
        latest = Path(tmp.name) / "latest.json"
        now = 1_700_000_000_000
        latest.write_text(
            json.dumps(
                {
                    "stale": False,
                    "awaiting_snapshot": False,
                    "board_wall_ms": now - 100,
                    "mid": 10_000_000.0,
                    "bids": [{"price": 9_999_000.0, "size": 1.0}],
                    "asks": [{"price": 10_001_000.0, "size": 1.0}],
                }
            ),
            encoding="utf-8",
        )
        row = observe(latest_path=latest, now_ms=now)
        tmp.cleanup()
        self.assertFalse(row["Economic_PASS"])
        self.assertFalse(row["round_trip_0bp"])
        self.assertEqual(row["orders"], 0)
        self.assertAlmostEqual(row["taker_round_trip_bp"], 2.0)
        self.assertGreater(row["maker_entry_inside_spread_bp"], 0.0)

    def test_missing_board_still_no_pass(self):
        tmp = tempfile.TemporaryDirectory()
        latest = Path(tmp.name) / "missing.json"
        row = observe(latest_path=latest)
        tmp.cleanup()
        self.assertFalse(row["Economic_PASS"])
        self.assertFalse(row["round_trip_0bp"])
        self.assertFalse(row["board_ok"])


if __name__ == "__main__":
    unittest.main()
