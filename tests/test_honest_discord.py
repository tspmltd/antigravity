"""HONEST hourly Discord payload — 1h + since 00:00 JST. No network."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from antigravity.quant_pipeline.honest_discord import (
    build_honest_hourly_payload,
    collect_honest_hourly,
    is_ledger_junk,
    jst_midnight_ts,
    jst_one_hour_window,
    window_stats,
)

JST = timezone(timedelta(hours=9))


class TestHonestDiscord(unittest.TestCase):
    def test_midnight_is_jst_start_of_day(self):
        dt = datetime(2026, 10, 30, 13, 40, tzinfo=JST)
        mid = jst_midnight_ts(dt.timestamp())
        self.assertEqual(
            datetime.fromtimestamp(mid, JST).strftime("%Y-%m-%d %H:%M"),
            "2026-10-30 00:00",
        )

    def test_window_splits_pre_midnight(self):
        mid = jst_midnight_ts(datetime(2026, 10, 30, 13, 0, tzinfo=JST).timestamp())
        rows = [
            {"ts": mid - 60, "pnl_bp": 9.0, "pnl_jpy": 11.0, "is_win": True},
            {"ts": mid + 60, "pnl_bp": 2.0, "pnl_jpy": 2.5, "is_win": True},
            {"ts": mid + 120, "pnl_bp": -1.0, "pnl_jpy": -1.2, "is_win": False},
        ]
        day = window_stats(rows, mid)
        self.assertEqual(day["total_trades"], 2)
        self.assertEqual(day["pnl_bp"], 1.0)

    def test_price_103_is_junk(self):
        self.assertTrue(is_ledger_junk({"price": 103.0, "pnl_bp": -291.26}))
        self.assertFalse(is_ledger_junk({"price": 12316001.0, "pnl_bp": -0.67}))
        self.assertFalse(is_ledger_junk({"pnl_bp": 1.0}))

    def test_window_drops_price_103(self):
        now = time.time()
        rows = [
            {"ts": now - 10, "pnl_bp": 1.5, "pnl_jpy": 1.9, "is_win": True, "price": 12300000.0},
            {"ts": now - 5, "pnl_bp": -291.26, "pnl_jpy": 0.0, "is_win": False, "price": 103.0},
        ]
        s = window_stats(rows, now - 60)
        self.assertEqual(s["total_trades"], 1)
        self.assertEqual(s["pnl_bp"], 1.5)

    def test_zero_pnl_is_scratch_not_win(self):
        now = time.time()
        rows = [
            {"ts": now - 10, "pnl_bp": 0.0, "pnl_jpy": 0.0, "is_win": True},
            {"ts": now - 9, "pnl_bp": 1.0, "pnl_jpy": 1.0, "is_win": True},
            {"ts": now - 8, "pnl_bp": -1.0, "pnl_jpy": -1.0, "is_win": False},
        ]
        s = window_stats(rows, now - 60)
        self.assertEqual(s["total_trades"], 3)
        self.assertEqual(s["win_trades"], 1)
        self.assertEqual(s["scratch_trades"], 1)
        self.assertEqual(s["win_rate_pct"], 33.3)

    def test_clock_hour_at_hourly_send(self):
        now = datetime(2026, 11, 2, 17, 0, 2, tzinfo=JST).timestamp()
        h0, h1, label = jst_one_hour_window(now)
        self.assertEqual(label, "16:00–17:00 JST")
        start = datetime.fromtimestamp(h0, JST)
        end = datetime.fromtimestamp(h1, JST)
        self.assertEqual(start.strftime("%H:%M:%S"), "16:00:00")
        self.assertEqual(end.strftime("%H:%M:%S"), "17:00:00")
        rows = [
            {"ts": h0 - 1, "pnl_bp": 9.0, "pnl_jpy": 9.0},
            {"ts": h0, "pnl_bp": 1.0, "pnl_jpy": 1.0},
            {"ts": h1 - 1, "pnl_bp": 2.0, "pnl_jpy": 2.0},
            {"ts": h1, "pnl_bp": 8.0, "pnl_jpy": 8.0},
            {"ts": h0 + 60, "pnl_bp": -291.26, "pnl_jpy": 0.0, "price": 103.0},
        ]
        s = window_stats(rows, h0, h1)
        self.assertEqual(s["total_trades"], 2)
        self.assertEqual(s["pnl_bp"], 3.0)

    def test_payload_has_1h_and_midnight(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mm = root / "mm.jsonl"
            mmx2 = root / "mmx2.jsonl"
            mm5 = root / "mm5.jsonl"
            ms1 = root / "ms1.jsonl"
            ms1x2 = root / "ms1x2.jsonl"
            tf1a = root / "tf1a.jsonl"
            tf2a = root / "tf2a.jsonl"
            tf_state = root / "tf1a_state.json"
            mm.write_text(
                json.dumps({"ts": now - 100, "pnl_bp": 1.5, "pnl_jpy": 1.9, "is_win": True}) + "\n",
                encoding="utf-8",
            )
            for p in (mmx2, mm5, ms1, ms1x2, tf1a, tf2a):
                p.write_text("", encoding="utf-8")
            tf_state.write_text(
                json.dumps({"TF2B_WOBI5": {"position": "buy"}}),
                encoding="utf-8",
            )
            with patch("antigravity.quant_pipeline.honest_discord.MM_LEDGER", mm), patch(
                "antigravity.quant_pipeline.honest_discord.MMX2_LEDGER", mmx2
            ), patch("antigravity.quant_pipeline.honest_discord.MM5_LEDGER", mm5), patch(
                "antigravity.quant_pipeline.honest_discord.MS1_LEDGER", ms1
            ), patch(
                "antigravity.quant_pipeline.honest_discord.MS1X2_LEDGER", ms1x2
            ), patch(
                "antigravity.quant_pipeline.honest_discord.TF1A_LEDGER", tf1a
            ), patch(
                "antigravity.quant_pipeline.honest_discord.TF2A_LEDGER", tf2a
            ), patch(
                "antigravity.quant_pipeline.honest_discord.MM_STATE", root / "nope.json"
            ), patch(
                "antigravity.quant_pipeline.honest_discord.MMX2_STATE", root / "nope.json"
            ), patch(
                "antigravity.quant_pipeline.honest_discord.MM5_STATE", root / "nope.json"
            ), patch(
                "antigravity.quant_pipeline.honest_discord.MS1_STATE", root / "nope.json"
            ), patch(
                "antigravity.quant_pipeline.honest_discord.MS1X2_STATE", root / "nope.json"
            ), patch(
                "antigravity.quant_pipeline.honest_discord.TF1A_STATE", tf_state
            ), patch(
                "antigravity.quant_pipeline.honest_discord.TF2A_STATE", root / "nope.json"
            ):
                rep = collect_honest_hourly(now)
        self.assertEqual(rep["WOBIMM4_HONEST"]["stats_1h"]["pnl_bp"], 1.5)
        self.assertEqual(rep["TF1A_WOBI_HONEST"]["position"], "buy")
        self.assertIn("WOBIMM5_HONEST", rep)
        self.assertIn("TF2A_WOBI_HONEST", rep)
        payload = build_honest_hourly_payload(rep, "hourly")
        self.assertEqual(payload["username"], "HONEST 10-Strategy Reporter")
        fields = payload["embeds"][0]["fields"]
        self.assertTrue(fields[0]["name"].startswith("1時間 "))
        self.assertEqual(fields[1]["name"], "Repair A/B Δ (1h)")
        self.assertEqual(fields[2]["name"], "MS1_ENTRY_S123 A/B (1h · 合算外)")
        self.assertEqual(fields[3]["name"], "0:00 JST からの累積 (Daily)")
        self.assertIn("WOBIMM4 (MM base)", fields[0]["value"])
        self.assertIn("WOBIMM5 (MM Pos-EV+AE)", fields[0]["value"])
        self.assertIn("TF2A (TF HS force)", fields[0]["value"])
        self.assertIn("MM4→MM5", fields[1]["value"])
        self.assertIn("TF1A→TF2A", fields[1]["value"])
        for f in fields:
            self.assertLessEqual(len(f["value"]), 1024)


if __name__ == "__main__":
    unittest.main()
