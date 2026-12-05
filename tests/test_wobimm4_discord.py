"""WOBIMM4 hourly Discord payload — no network."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from antigravity.quant_pipeline.mm_discord import MM_DISCORD_WEBHOOK_URL, mm_discord_webhook_url
from antigravity.quant_pipeline.tf2b_discord import TF2B_DISCORD_WEBHOOK_URL
from antigravity.quant_pipeline.run_dryrun_wobimm4 import build_wobimm4_discord_payload
from antigravity.quant_pipeline.run_dryrun_wobimm import _window_stats_mm


class TestWobimm4Discord(unittest.TestCase):
    def test_payload_has_1h_and_24h(self):
        m = {
            "ts_jst": "2026-10-29 20:10:00 JST",
            "elapsed_hours": 2.4,
            "pnl_bp": 12.5,
            "pnl_jpy": 15.8,
            "win_rate_pct": 70.0,
            "total_trades": 10,
            "net_lots": 0,
            "working": None,
            "posts": 20,
            "fills": 18,
            "cancels": 8,
            "cover_waits": 1,
            "flatten_waits": 3,
            "live_disagrees": 2,
            "adverse_cuts": 0,
            "edge_pulls": 4,
            "stats_1h": {
                "pnl_bp": 3.2,
                "pnl_jpy": 4.0,
                "win_rate_pct": 66.7,
                "win_trades": 2,
                "total_trades": 3,
                "ev_bp": 1.0667,
            },
            "stats_24h": {
                "pnl_bp": 12.5,
                "pnl_jpy": 15.8,
                "win_rate_pct": 70.0,
                "win_trades": 7,
                "total_trades": 10,
                "ev_bp": 1.25,
                "max_dd_bp": -3.1,
            },
        }
        payload = build_wobimm4_discord_payload(m, "hourly")
        self.assertEqual(payload["username"], "WOBIMM4")
        embed = payload["embeds"][0]
        self.assertIn("HOURLY", embed["title"])
        names = [f["name"] for f in embed["fields"]]
        self.assertTrue(any("1h" in n for n in names))
        self.assertTrue(any("24h" in n for n in names))
        joined = "\n".join(f["value"] for f in embed["fields"])
        self.assertIn("+3.20 bp", joined)
        self.assertIn("+12.50 bp", joined)

    def test_window_stats_empty(self):
        st = _window_stats_mm([], 1.0)
        self.assertEqual(st["total_trades"], 0)
        self.assertEqual(st["pnl_bp"], 0.0)

    def test_mm_webhook_env_override(self):
        with patch.dict(os.environ, {"DISCORD_MM_WEBHOOK_URL": "https://discord.com/api/webhooks/1/test"}):
            self.assertEqual(mm_discord_webhook_url(), "https://discord.com/api/webhooks/1/test")

    def test_tf2b_webhook_is_not_mm_channel(self):
        self.assertIn("1565319186300014655", MM_DISCORD_WEBHOOK_URL)
        self.assertIn("1562675909276991543", TF2B_DISCORD_WEBHOOK_URL)
        self.assertNotEqual(TF2B_DISCORD_WEBHOOK_URL, MM_DISCORD_WEBHOOK_URL)


if __name__ == "__main__":
    unittest.main()
