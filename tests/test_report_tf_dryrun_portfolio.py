# -*- coding: utf-8 -*-
"""Tests: TF DRYRUN report includes Model1/Model2 portfolio realtime block."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research.tf_dryrun import report_tf_dryrun as rpt  # noqa: E402


JST = timezone(timedelta(hours=9))


class TestReportTfPortfolio(unittest.TestCase):
    def test_governance(self) -> None:
        self.assertEqual(rpt.WIRE, "NO")
        self.assertEqual(rpt.ENFORCE, 0)
        self.assertEqual(rpt.LIVE, "OFF")
        self.assertIs(rpt.AUTO_APPLY_LIVE, False)
        self.assertIs(rpt.AUTO_APPLY, False)

    def test_portfolio_block_in_report(self) -> None:
        now = datetime(2026, 12, 1, 7, 0, tzinfo=JST)
        base_ts = now.timestamp() - 7200
        rows = [
            {
                "strategy_id": "TF_OVERHEAT_STALL_900",
                "side": "BUY",
                "entry_ts": base_ts,
                "exit_ts": base_ts + 100,
                "pnl_bp": 10.0,
                "entry_px": 1.0,
                "exit_px": 1.0,
            },
            {
                "strategy_id": "TF_BREAKOUT_FLOW_EV_900",
                "side": "BUY",
                "entry_ts": base_ts + 10,
                "exit_ts": base_ts + 200,
                "pnl_bp": 5.0,
                "entry_px": 1.0,
                "exit_px": 1.0,
            },
            {
                "strategy_id": "TF_TAKER_TREND_VR20_IMB85_120",
                "side": "BUY",
                "entry_ts": base_ts + 20,
                "exit_ts": base_ts + 150,
                "pnl_bp": 3.0,
                "entry_px": 1.0,
                "exit_px": 1.0,
            },
            {
                "strategy_id": "TF_OVERHEAT_STALL_900",
                "side": "SELL",
                "entry_ts": now.timestamp() - 600,
                "exit_ts": now.timestamp() - 100,
                "pnl_bp": -2.0,
                "entry_px": 1.0,
                "exit_px": 1.0,
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            ledger = td_path / "tf_dryrun_ledger.jsonl"
            hb = td_path / "heartbeat.json"
            with ledger.open("w", encoding="utf-8") as fp:
                for r in rows:
                    fp.write(json.dumps(r) + "\n")
            hb.write_text(json.dumps({"cycles": 1, "peak_rss_mb": 1.0}), encoding="utf-8")

            # redirect snapshot path
            old = rpt.PORTFOLIO_RT_JSON
            rpt.PORTFOLIO_RT_JSON = td_path / "portfolio_3strat_realtime.json"
            try:
                text = rpt.generate_report(
                    ledger_path=ledger,
                    heartbeat_path=hb,
                    now=now,
                    save_snapshot=True,
                )
            finally:
                rpt.PORTFOLIO_RT_JSON = old

        self.assertIn("3戦略統合ポートフォリオリアルタイム実績", text)
        self.assertIn("M1累計", text)
        self.assertIn("M2累計", text)
        self.assertIn("M1直近1h", text)
        self.assertIn("M2直近1h", text)
        self.assertIn("Model1=並列1.0x", text)
        self.assertIn("PF=", text)
        self.assertIn("MaxDD=", text)
        self.assertIn("L3=", text)
        # Model2 should skip same-dir BO+TAKER overlap → Skip>=1 on ALL
        self.assertRegex(text, r"M2累計: N=\d+ Skip=[1-9]")


if __name__ == "__main__":
    unittest.main()
