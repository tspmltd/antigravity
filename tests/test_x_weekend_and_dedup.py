"""
tests/test_x_weekend_and_dedup.py: 土日投稿抑制 & 同一ニュース重複遮断
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

from news_pipeline.market_impact_scorer import MarketImpactScorer
from news_pipeline.x_notifier import (
    XNotifier,
    is_emergency_text,
    is_jst_weekend,
    normalize_tweet_text,
    tweet_fingerprint,
)

JST = timezone(timedelta(hours=9))


class TestXWeekendAndDedup(unittest.TestCase):
    def test_jst_weekend_detection(self):
        sat = datetime(2026, 9, 26, 12, 0, tzinfo=JST)  # Saturday
        sun = datetime(2026, 9, 27, 12, 0, tzinfo=JST)  # Sunday
        mon = datetime(2026, 9, 28, 12, 0, tzinfo=JST)  # Monday
        self.assertTrue(is_jst_weekend(sat))
        self.assertTrue(is_jst_weekend(sun))
        self.assertFalse(is_jst_weekend(mon))

    def test_emergency_keywords(self):
        self.assertTrue(is_emergency_text("大手企業の倒産が判明"))
        self.assertTrue(is_emergency_text("🛑【緊急・重要開示】粉飾疑義"))
        self.assertTrue(is_emergency_text("上場廃止決定のお知らせ"))
        self.assertFalse(is_emergency_text("自己株式取得に関するお知らせ"))
        self.assertFalse(is_emergency_text("👀【昼休みウォッチ】人気6銘柄"))

    def test_bankruptcy_classification(self):
        et, direction = MarketImpactScorer.classify_raw_disclosure(
            "民事再生手続開始申立てに関するお知らせ"
        )
        self.assertEqual(et, "倒産")
        self.assertEqual(direction, "down")
        mis = MarketImpactScorer.calculate_mis(
            __import__("news_pipeline.market_impact_scorer", fromlist=["MarketEvent"]).MarketEvent(
                event_type="倒産", name="テスト社", symbol="9999"
            )
        )
        self.assertGreaterEqual(mis, 85)

    def test_fingerprint_ignores_time_and_hashtags(self):
        a = "📢【東証開示速報】トヨタ（7203）（15:30）\n上方修正。\n#日本株 #適時開示"
        b = "📢【東証開示速報】トヨタ（7203）（16:05）\n上方修正。\n#日本株 #決算"
        self.assertEqual(tweet_fingerprint(a), tweet_fingerprint(b))
        self.assertTrue(len(normalize_tweet_text(a)) >= 12)

    def test_weekend_blocks_normal_allows_emergency(self):
        n = XNotifier(api_key="k", api_secret="s", access_token="t", access_token_secret="ts")
        with patch("news_pipeline.x_notifier.is_jst_weekend", return_value=True):
            self.assertTrue(n.should_skip_weekend("昼休みウォッチ 人気銘柄"))
            self.assertFalse(n.should_skip_weekend("大企業の倒産が発表", is_emergency=False))
            self.assertFalse(n.should_skip_weekend("通常開示", is_emergency=True))

    def test_duplicate_post_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            fp_path = os.path.join(td, "fps.json")
            with patch("news_pipeline.x_notifier.X_FINGERPRINT_PATH", fp_path):
                with patch("news_pipeline.x_notifier.X_DAILY_STATE_PATH", os.path.join(td, "daily.json")):
                    n = XNotifier(
                        api_key="k",
                        api_secret="s",
                        access_token="t",
                        access_token_secret="ts",
                    )
                    text = "📢【東証開示速報】ソニーＧ（6758）業績上方修正。"
                    n._remember_text(text)
                    self.assertTrue(n._is_duplicate_text(text))
                    self.assertTrue(
                        n._is_duplicate_text("📢【東証開示速報】ソニーＧ（6758）業績上方修正。#日本株")
                    )

                    mock_oauth = MagicMock()
                    mock_resp = MagicMock()
                    mock_resp.status_code = 201
                    mock_resp.json.return_value = {"data": {"id": "123"}}
                    mock_oauth.post.return_value = mock_resp
                    with patch.object(n, "_get_oauth_session", return_value=mock_oauth):
                        with patch("news_pipeline.x_notifier.is_jst_weekend", return_value=False):
                            self.assertIsNone(n.post_tweet(text))
                            mock_oauth.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
