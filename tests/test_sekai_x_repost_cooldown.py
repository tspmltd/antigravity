"""
tests/test_sekai_x_repost_cooldown.py: 世界株同一銘柄のX再送クールダウン厳格化
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from news_pipeline.sekai_kabuka_realtime_sentinel import RealtimeMoverSentinel


class TestSekaiXRepostCooldown(unittest.TestCase):
    def setUp(self):
        with patch.object(RealtimeMoverSentinel, "_load_price_cache", return_value={}):
            with patch.object(RealtimeMoverSentinel, "_load_notified_states", return_value={}):
                with patch.object(RealtimeMoverSentinel, "_load_x_states", return_value={}):
                    with patch.object(RealtimeMoverSentinel, "_setup_japanese_font"):
                        self.s = RealtimeMoverSentinel(poll_interval_sec=60.0)

    def test_first_post_allowed(self):
        ev = {"event_type": "初動", "level": 1.0, "pct_change": 1.2}
        self.assertTrue(self.s._should_post_symbol_to_x("SOL", ev, now_ts=1_000_000.0))

    def test_blocks_within_two_hours_even_on_milestone(self):
        self.s.x_posted_states["SOL"] = {"time": 1_000_000.0, "level": 1.0, "pct": 1.2}
        ev = {"event_type": "変動拡大", "level": 2.0, "pct_change": 2.1}
        # 7分後 (旧仕様では許可されていた)
        self.assertFalse(self.s._should_post_symbol_to_x("SOL", ev, now_ts=1_000_000.0 + 420))
        # 2時間未満
        self.assertFalse(self.s._should_post_symbol_to_x("SOL", ev, now_ts=1_000_000.0 + 7199))
        # 2時間経過 +1.0pt拡大
        self.assertTrue(self.s._should_post_symbol_to_x("SOL", ev, now_ts=1_000_000.0 + 7200))

    def test_small_milestone_not_enough(self):
        self.s.x_posted_states["SOL"] = {"time": 1_000_000.0, "level": 1.0, "pct": 1.2}
        ev = {"event_type": "変動拡大", "level": 1.5, "pct_change": 1.6}  # +0.5pt < 1.0
        self.assertFalse(self.s._should_post_symbol_to_x("SOL", ev, now_ts=1_000_000.0 + 7200))

    def test_reversal_after_one_hour(self):
        self.s.x_posted_states["SOL"] = {"time": 1_000_000.0, "level": 1.5, "pct": 1.6}
        ev = {"event_type": "急反転", "level": -1.0, "pct_change": -1.2}
        self.assertFalse(self.s._should_post_symbol_to_x("SOL", ev, now_ts=1_000_000.0 + 1800))
        self.assertTrue(self.s._should_post_symbol_to_x("SOL", ev, now_ts=1_000_000.0 + 3600))

    def test_keizoku_keikai_never_on_x(self):
        ev = {"event_type": "⏱ 継続警戒 (1.5%水準)", "level": 1.5, "pct_change": 1.6}
        self.assertFalse(self.s._should_post_symbol_to_x("SOL", ev, now_ts=1_000_000.0))


if __name__ == "__main__":
    unittest.main()
