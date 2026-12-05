#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_discord_reporter.py — Unit Tests for Discord Webhook Integration & Throttling."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
), "GOVERNANCE_VIOLATION"

from scripts.research.discord_reporter import (
    DEFAULT_WEBHOOK,
    RATE_LIMIT_INTERVAL_SEC,
    _throttle_rate_limit,
    get_default_webhook,
    send_research_embed,
    send_step4_verification_ping,
)


class TestDiscordReporter(unittest.TestCase):
    def test_01_webhook_url_resolution(self) -> None:
        """1. Webhook URL が指定 URL に解決されること。"""
        specified_url = (
            "https://discord.com/api/webhooks/1570612187016339536/"
            "IrcGwpQ_R2VoKK67bKHHngRXFxTIzwr_nifzNU_knydNKMFkQzfhhI7ZBcv4-w5G7DUy"
        )
        # Check default URL
        self.assertEqual(DEFAULT_WEBHOOK, specified_url)

        # Check resolution via environment variable
        with patch.dict(os.environ, {"AGY_RESEARCH_DISCORD_WEBHOOK": specified_url}):
            self.assertEqual(get_default_webhook(), specified_url)

    def test_02_rate_limit_throttling(self) -> None:
        """2. 連続送信時に 2.0 秒以上のスロットリングが強制されること。"""
        self.assertEqual(RATE_LIMIT_INTERVAL_SEC, 2.0)

        # Call once to set timestamp
        _throttle_rate_limit()
        t0 = time.time()
        # Call second time immediately; should sleep to enforce 2.0s
        _throttle_rate_limit()
        elapsed = time.time() - t0
        self.assertGreaterEqual(elapsed, 1.95)

    def test_03_governance_invariants(self) -> None:
        """3. ガバナンス定数が常にハードロックされていること。"""
        from scripts.research import discord_reporter

        self.assertEqual(discord_reporter.WIRE, "NO")
        self.assertEqual(discord_reporter.ENFORCE, 0)
        self.assertEqual(discord_reporter.LIVE, "OFF")
        self.assertEqual(discord_reporter.AUTO_APPLY, "OFF")
        self.assertIs(discord_reporter.AUTO_APPLY_LIVE, False)

    @patch("urllib.request.urlopen")
    def test_04_send_embed_payload_and_http_status(self, mock_urlopen: MagicMock) -> None:
        """4. Embed ペイロードが正しく構築され HTTP 204 が返ること。"""
        mock_resp = MagicMock()
        mock_resp.status = 204
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        status = send_research_embed(
            cycles=[
                {
                    "hypothesis_id": "H1_TEST",
                    "n_oos": 100,
                    "net_delta_bp": 5.0,
                    "p_value": 0.001,
                    "verdict": "PASS",
                }
            ],
            top_features=["wobi_l1"],
            next_hypotheses=["Next test hypothesis"],
            stdout_sha8="12345678",
            webhook_url="https://mock.discord/webhook",
        )
        self.assertEqual(status, 204)
        self.assertTrue(mock_urlopen.called)


if __name__ == "__main__":
    unittest.main()
