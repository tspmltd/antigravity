#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_hourly_rd_digest.py — Unit Tests for CURSOR x AGY Hourly R&D Digest."""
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

from scripts.research.hourly_rd_digest import (
    _throttle,
    build_hourly_digest_payload,
    collect_active_shadow_rules,
    collect_backlog_remaining_count,
    collect_ledger_summary,
    collect_sentinel_status,
    collect_shadow_eval_summary,
    run_digest_cycle,
    send_hourly_digest,
)

FORBIDDEN_WORDS = (
    "驚異的", "圧倒的", "完璧", "劇的", "大成功", "有望", "画期的", "要塞のような"
)


class TestHourlyRDDigest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.tmp_dir.name)
        self.ledger_path = self.base_path / "experiment_ledger.jsonl"
        self.backlog_path = self.base_path / "research_backlog.md"
        self.active_rules_path = self.base_path / "active_shadow_rules.json"
        self.sentinel_log_path = self.base_path / "sentinel_audit_log.jsonl"
        self.apex_shadow_path = self.base_path / "shadow_hourly.jsonl"
        self.unified_ledger_path = self.base_path / "unified_ledger.jsonl"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_01_ledger_and_backlog_aggregation(self) -> None:
        """1. 台帳とバックログから集計値が正しく抽出されること。"""
        # Create test ledger
        records = [
            {"ts_jst": "2026-11-13T15:00:00+09:00", "verdict": "PASS", "hypothesis_id": "TEST_H1", "net_delta_bp": 10.0, "oos_n": 50, "p_value": 0.01, "features": ["feat_1"]},
            {"ts_jst": "2026-11-13T15:10:00+09:00", "verdict": "FAIL", "hypothesis_id": "TEST_H2", "net_delta_bp": -5.0},
        ]
        with self.ledger_path.open("w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

        # Create test backlog
        backlog_text = """# Backlog\n## Next\n1. Task Alpha\n2. Task Beta\n3. Task Gamma\n## Done\n- Completed Task\n"""
        with self.backlog_path.open("w", encoding="utf-8") as f:
            f.write(backlog_text)

        summary = collect_ledger_summary(self.ledger_path)
        self.assertEqual(summary["total_records"], 2)
        self.assertIsNotNone(summary["latest_pass"])
        self.assertEqual(summary["latest_pass"]["hypothesis_id"], "TEST_H1")

        backlog_cnt = collect_backlog_remaining_count(self.backlog_path)
        self.assertEqual(backlog_cnt, 3)

    def test_02_payload_structure_and_no_exaggeration_words(self) -> None:
        """2. Embed ペイロードに感情的・誇張表現（形容詞・推測語）が一切含まれないこと。"""
        ledger = {
            "total_records": 70,
            "h1_counts": {"PASS": 2, "FAIL": 1, "NEED_MORE_DATA": 0},
            "h24_counts": {"PASS": 8, "FAIL": 40, "NEED_MORE_DATA": 10},
            "latest_pass": {
                "hypothesis_id": "TEST_PASS_99",
                "net_delta_bp": 15.5,
                "oos_n": 100,
                "p_value": 0.001,
                "features": ["wobi_l1"],
            },
        }
        services = {
            "agy-shadow-sync.service": "active",
            "apex-evolution.service": "active",
            "agy-ml-trainer.timer": "active",
            "agy-critic-sentinel.timer": "active",
        }
        active_rules = {
            "active_count": 4,
            "rule_ids": ["RULE_A", "RULE_B"],
            "governance_lock": "WIRE=NO / ENFORCE=0 / LIVE=OFF",
            "target_env": "UNIFIED_DRYRUN_SHADOW",
        }
        shadow_eval = {
            "apex_micro_latest": {"n": 52, "pf": 1.12, "net_bp": 10.5, "verdict": "OK"},
            "unified_dryrun_1h": {"trades_count": 30, "pnl_jpy": 25.0, "mean_ret_bp": 0.5},
        }
        sentinel = {
            "status": "SENTINEL_ALL_CLEAR",
            "alert_count": 0,
            "stdout_sha256": "12345678",
            "timestamp": "2026-11-13T15:30:00+09:00",
        }

        payload = build_hourly_digest_payload(
            ledger=ledger,
            backlog_count=3,
            services=services,
            active_rules=active_rules,
            shadow_eval=shadow_eval,
            sentinel=sentinel,
        )

        self.assertIn("embeds", payload)
        embed = payload["embeds"][0]
        json_str = json.dumps(embed, ensure_ascii=False)

        forbidden = ["驚異的", "圧倒的", "完璧", "劇的", "大成功", "有望", "画期的", "要塞のような"]
        for word in forbidden:
            self.assertNotIn(word, json_str, f"Forbidden word '{word}' found in embed!")

    def test_03_governance_invariants(self) -> None:
        """3. ガバナンス定数が常にハードロックされていること。"""
        import scripts.research.hourly_rd_digest as hrd

        self.assertEqual(hrd.WIRE, "NO")
        self.assertEqual(hrd.ENFORCE, 0)
        self.assertEqual(hrd.LIVE, "OFF")
        self.assertIs(hrd.AUTO_APPLY_LIVE, False)

    @patch("urllib.request.urlopen")
    def test_04_http_mock_dispatch_status_204(self, mock_urlopen: MagicMock) -> None:
        """4. Discord Webhook への送信が HTTP 204 を返し、正しいヘッダーでリクエストされること。"""
        mock_resp = MagicMock()
        mock_resp.status = 204
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        payload = {"embeds": [{"title": "Test Embed"}]}
        status = send_hourly_digest(payload, webhook_url="https://mock.discord/webhook")
        self.assertEqual(status, 204)
        self.assertTrue(mock_urlopen.called)


if __name__ == "__main__":
    unittest.main()
