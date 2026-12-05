"""CSR-614 Route B1 — PEG2-B race Sandbox. No REAL LIVE."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

from antigravity.quant_pipeline import run_peg2b_live_trial as peg


class FakeClient:
    def __init__(self) -> None:
        self.positions: List[Dict[str, Any]] = []
        self.by_state: Dict[str, List[Dict[str, Any]]] = {}
        self.posts: List[Dict[str, Any]] = []
        self.cancels: List[str] = []
        self.complete_on_cancel = False
        self.raise_on_lookup = False

    def get_positions(self, product: str):
        return list(self.positions)

    def get_child_orders(
        self,
        product: str,
        child_order_state: Optional[str] = None,
        child_order_acceptance_id: Optional[str] = None,
    ):
        if self.raise_on_lookup:
            raise NameError("exe_sz")
        rows = list(self.by_state.get(child_order_state or "", []))
        if child_order_acceptance_id:
            rows = [r for r in rows if r.get("child_order_acceptance_id") == child_order_acceptance_id]
        return rows

    def cancel_child_order(self, product: str, oid: str) -> None:
        self.cancels.append(str(oid))
        if self.complete_on_cancel:
            self.by_state["ACTIVE"] = []
            self.by_state["CANCELED"] = []
            self.by_state["COMPLETED"] = [
                {
                    "child_order_acceptance_id": str(oid),
                    "executed_size": 0.001,
                    "average_price": 13187912.0,
                    "size": 0.001,
                }
            ]
            self.positions = [{"side": "BUY", "size": 0.001, "price": 13187912.0}]

    def send_order(self, product, side, size, order_type="LIMIT", price=None):
        self.posts.append({"side": side, "size": size, "type": order_type, "price": price})
        return {"child_order_acceptance_id": f"post-{len(self.posts)}"}

    def get_execution_price_by_acceptance_id(self, *a, **k):
        return 13187912.0


def _bare(client: FakeClient) -> peg.Peg2BLiveTrial:
    t = peg.Peg2BLiveTrial.__new__(peg.Peg2BLiveTrial)
    t.size = 0.001
    t.real = True
    t.interval = 0.01
    t.product = "FX_BTC_JPY"
    t.params = dict(peg.PARAMS)
    t.params["order_size_btc"] = 0.001
    t.client = client
    t.running = True
    t.stop_reason = ""
    t.pending = {
        "side": "BUY",
        "limit_price": 13187912.0,
        "mid": 13188000.0,
        "acceptance_id": "race-1",
    }
    t.acceptance_id = "race-1"
    t.position_side = None
    t.entry_price = 0.0
    t.entry_time = 0.0
    t.peak_mfe_bp = 0.0
    t.trail_armed = False
    t.maker_orders = 0
    t.maker_fills = 0
    t.maker_timeouts = 0
    t.maker_cancels = 0
    t.slippages_bp = []
    t.api_errors = 0
    t.rejects = 0
    t.timeout_attr = []
    t.position_mismatch = False
    return t


class TestRouteB1Race(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.audit = self.root / "audit.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def test_1_pre_cancel_completed_adopts_not_timeout(self):
        c = FakeClient()
        c.by_state["COMPLETED"] = [
            {
                "child_order_acceptance_id": "race-1",
                "executed_size": 0.001,
                "average_price": 13187912.0,
                "size": 0.001,
            }
        ]
        t = _bare(c)
        with patch.object(peg, "AUDIT_PATH", self.audit), patch.object(peg, "OUT", self.root):
            t._timeout_cancel_and_reconcile(13188000.0)
        self.assertEqual(t.position_side, "BUY")
        self.assertEqual(t.maker_timeouts, 0)
        self.assertEqual(c.cancels, [])
        self.assertEqual(c.posts, [])
        self.assertAlmostEqual(t.entry_price, 13187912.0)
        self.assertIsNone(t.pending)

    def test_1b_cancel_then_completed_adopts(self):
        c = FakeClient()
        c.complete_on_cancel = True
        t = _bare(c)
        with patch.object(peg, "AUDIT_PATH", self.audit), patch.object(peg, "OUT", self.root), patch(
            "time.sleep", return_value=None
        ):
            t._timeout_cancel_and_reconcile(13188000.0)
        self.assertEqual(t.position_side, "BUY")
        self.assertEqual(t.maker_timeouts, 0)
        self.assertEqual(c.cancels, ["race-1"])
        self.assertEqual(c.posts, [])
        text = self.audit.read_text(encoding="utf-8")
        self.assertIn("ADOPT", text)

    def test_2_nameerror_does_not_kill_runner(self):
        c = FakeClient()
        c.by_state["COMPLETED"] = [
            {
                "child_order_acceptance_id": "race-1",
                "executed_size": 0.001,
                "average_price": 13187912.0,
                "size": 0.001,
            }
        ]
        t = _bare(c)

        def _boom(*a, **k):
            raise NameError("exe_sz")

        with patch.object(peg, "AUDIT_PATH", self.audit), patch.object(peg, "OUT", self.root), patch.object(
            t, "_on_fill", _boom
        ):
            t._timeout_cancel_and_reconcile(13188000.0)
        self.assertTrue(t.stop_reason.startswith("E:race_exception:NameError"))
        self.assertFalse(t.running)
        self.assertIsNone(t.position_side)
        self.assertEqual(c.posts, [])

    def test_3_limit_blocked_when_venue_long(self):
        c = FakeClient()
        c.positions = [{"side": "BUY", "size": 0.001, "price": 13187912.0}]
        t = _bare(c)
        t.pending = None
        t.acceptance_id = None
        with patch.object(peg, "AUDIT_PATH", self.audit), patch.object(peg, "OUT", self.root):
            t._post_limit(
                {"side": "BUY", "limit_price": 13187000.0, "mid": 13188000.0}
            )
        self.assertEqual(c.posts, [])
        self.assertTrue(t.position_mismatch)
        self.assertIn("block_limit_not_flat", t.stop_reason)

    def test_4_oversize_adopt_does_not_stack(self):
        c = FakeClient()
        c.by_state["COMPLETED"] = [
            {
                "child_order_acceptance_id": "race-1",
                "executed_size": 0.002,
                "average_price": 13187912.0,
                "size": 0.002,
            }
        ]
        c.positions = [{"side": "BUY", "size": 0.002, "price": 13187912.0}]
        t = _bare(c)
        with patch.object(peg, "AUDIT_PATH", self.audit), patch.object(peg, "OUT", self.root):
            t._timeout_cancel_and_reconcile(13188000.0)
            t._post_limit({"side": "BUY", "limit_price": 13187000.0, "mid": 13188000.0})
        self.assertIn("partial_oversize_on_adopt", t.stop_reason)
        self.assertEqual(c.posts, [])
        self.assertIsNone(t.position_side)


if __name__ == "__main__":
    unittest.main()
