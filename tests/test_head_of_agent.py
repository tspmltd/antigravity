#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for Head of Agent current-SoT aggregator."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from antigravity.quant_pipeline.head_of_agent import (
    HeadOfAgent,
    gather_all_metrics,
    gather_experiment_ledger,
    gather_unified_liveparity,
    read_go_live_status,
)

JST = timezone(timedelta(hours=9))


class TestHeadOfAgentSoT(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["DISABLE_DISCORD_NOTIFY"] = "1"
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.go = self.root / "GO_WOBIMM_LIVE.flag"
        self.telem = self.root / "trades_telemetry.jsonl"
        self.ev = self.root / "latest_ev_research_report.json"
        self.unified = self.root / "unified_ledger.jsonl"
        self.tape = self.root / "liveparity_tape"
        self.exp = self.root / "experiment_ledger.jsonl"
        self.sentinel = self.root / "sentinel_audit_log.jsonl"
        self.out = self.root / "out"
        self.tape.mkdir(parents=True)
        self.out.mkdir(parents=True)

        self.go.write_text("status=STOPPED\nset=0\n", encoding="utf-8")
        with self.telem.open("w", encoding="utf-8") as f:
            for i in range(3):
                f.write(json.dumps({"entry_ts_jst": f"2026-11-20T10:0{i}:00+09:00"}) + "\n")
        self.ev.write_text(
            json.dumps(
                {
                    "ts_jst": "2026-11-20T12:00:00+09:00",
                    "verdict": "NO_POSITIVE_OOS_CANDIDATE",
                    "total_live_trades": 3,
                    "pass_candidates_count": 0,
                    "total_combinations_evaluated": 10,
                    "skipped_search": False,
                }
            ),
            encoding="utf-8",
        )

        from antigravity.quant_pipeline.run_unified_dryrun_platform import (
            SIM_MODEL_VERSION,
        )

        now = datetime(2026, 11, 20, 18, 0, tzinfo=JST)
        rows = [
            {
                "time": (now - timedelta(hours=1)).isoformat(),
                "strategy": "WOBIMM4",
                "ret_bp": -2.0,
                "sim_model": "liveparity_v1",
                "sim_model_version": SIM_MODEL_VERSION,
                "entry_time": (now - timedelta(hours=1, minutes=1)).isoformat(),
                "exit_time": (now - timedelta(hours=1)).isoformat(),
                "side": "BUY",
                "entry_px": 100.0,
                "exit_px": 99.98,
            },
            {
                "time": (now - timedelta(hours=2)).isoformat(),
                "strategy": "WOBIMM4_PROT",
                "ret_bp": 1.5,
                "sim_model": "liveparity_v1",
                "sim_model_version": SIM_MODEL_VERSION,
                "entry_time": (now - timedelta(hours=2, minutes=1)).isoformat(),
                "exit_time": (now - timedelta(hours=2)).isoformat(),
                "side": "BUY",
                "entry_px": 100.0,
                "exit_px": 100.015,
            },
            # CH clone of PROT fill — must not inflate representative N/sum
            {
                "time": (now - timedelta(hours=2)).isoformat(),
                "strategy": "CH_FAKE_WOBIMM4X2_HIGH_CANCEL",
                "ret_bp": 1.5,
                "sim_model": "liveparity_v1",
                "sim_model_version": SIM_MODEL_VERSION,
                "entry_time": (now - timedelta(hours=2, minutes=1)).isoformat(),
                "exit_time": (now - timedelta(hours=2)).isoformat(),
                "side": "BUY",
                "entry_px": 100.0,
                "exit_px": 100.015,
            },
            {
                "time": (now - timedelta(hours=3)).isoformat(),
                "strategy": "MS1x2",
                "ret_bp": 0.5,
                "sim_model": "legacy_ignored",
            },
            {
                "time": (now - timedelta(days=3)).isoformat(),
                "strategy": "OLD",
                "ret_bp": 99.0,
                "sim_model": "liveparity_v1",
                "sim_model_version": SIM_MODEL_VERSION,
            },
            # stale version must be skipped even if sim_model matches
            {
                "time": (now - timedelta(hours=1, minutes=30)).isoformat(),
                "strategy": "WOBIMM4",
                "ret_bp": 50.0,
                "sim_model": "liveparity_v1",
                "sim_model_version": "live282_v1_strict90",
            },
        ]
        with self.unified.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        # bak must never be read
        bak = self.root / "unified_ledger_pre_liveparity.jsonl.bak"
        bak.write_text(
            json.dumps(
                {
                    "time": now.isoformat(),
                    "strategy": "FAKE",
                    "ret_bp": 999.0,
                    "sim_model": "liveparity_v1",
                }
            )
            + "\n",
            encoding="utf-8",
        )

        hour_dir = self.tape / "date=2026-11-20" / "hour=17.jsonl"
        hour_dir.parent.mkdir(parents=True, exist_ok=True)
        hour_dir.write_text('{"x":1}\n{"x":2}\n', encoding="utf-8")

        with self.exp.open("w", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "ts_jst": (now - timedelta(hours=1)).isoformat(),
                        "agent_name": "LiveEVResearchAgent",
                        "hypothesis_id": "H1",
                        "verdict": "FAIL",
                        "oos_n": 40,
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "ts_jst": (now - timedelta(hours=2)).isoformat(),
                        "agent_name": "A",
                        "hypothesis_id": "H2",
                        "verdict": "PASS",
                        "oos_n": 50,
                    }
                )
                + "\n"
            )
            f.write(
                json.dumps(
                    {
                        "ts_jst": (now - timedelta(hours=3)).isoformat(),
                        "agent_name": "B",
                        "hypothesis_id": "H3",
                        "verdict": "NEED_MORE_DATA",
                        "oos_n": 10,
                    }
                )
                + "\n"
            )

        self.sentinel.write_text(
            json.dumps(
                {
                    "ts_jst": now.isoformat(),
                    "status": "SENTINEL_ALL_CLEAR (Known_Rejected=0, New_Alerts=0)",
                    "alert_count": 0,
                    "new_alert_count": 0,
                    "system": {"governance_intact": True},
                    "fim": {"unauthorized_changes": []},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.now = now

    def tearDown(self) -> None:
        self.td.cleanup()

    def test_go_flag_and_unified_filters(self) -> None:
        self.assertEqual(read_go_live_status(self.go)["status"], "STOPPED")
        u = gather_unified_liveparity(self.unified, now=self.now, window_hours=24)
        self.assertEqual(u["n"], 2)  # CH excluded
        self.assertEqual(u["n_ch_excluded"], 1)
        self.assertEqual(u["sum_ret_bp"], -0.5)
        self.assertEqual(u["prot"]["paired_n"], 1)
        self.assertEqual(u["normal"]["paired_n"], 1)
        self.assertAlmostEqual(u["prot_minus_normal_sum_bp"], 3.5, places=4)  # 1.5 - (-2)
        self.assertIn("median_bp", u)
        self.assertIn("leave_top3_net_bp", u)
        self.assertNotIn("FAKE", json.dumps(u))
        self.assertNotIn("CH_FAKE", json.dumps(u.get("top_strategies")))

    def test_experiment_verdict_normalization(self) -> None:
        e = gather_experiment_ledger(self.exp, now=self.now, window_hours=24)
        self.assertEqual(e["pass_n"], 1)
        self.assertEqual(e["fail_n"], 1)
        self.assertEqual(e["need_data_n"], 1)

    @patch("antigravity.quant_pipeline.head_of_agent._systemctl_is_active", return_value="active")
    def test_daily_embed_uses_fixture_numbers(self, _mock_svc) -> None:
        metrics = gather_all_metrics(
            now=self.now,
            go_flag_path=self.go,
            telem_path=self.telem,
            live_ev_path=self.ev,
            unified_ledger_path=self.unified,
            tape_dir=self.tape,
            experiment_ledger_path=self.exp,
            sentinel_log_path=self.sentinel,
        )
        agent = HeadOfAgent(out_dir=self.out)
        embed = agent.build_daily_embed(metrics)
        blob = json.dumps(embed, ensure_ascii=False)
        self.assertIn("STOPPED", blob)
        self.assertIn("N=3", blob)
        self.assertIn("NO_POSITIVE_OOS_CANDIDATE", blob)
        self.assertIn("liveparity_v1", blob)
        self.assertIn("PASS=`1`", blob)
        self.assertIn("FAIL=`1`", blob)
        self.assertIn("NEED_DATA=`1`", blob)
        # frozen legacy markers must not appear
        for banned in ("3399.36", "1515.55", "93 FakeBO", "Liquidity Vacuum", "PEG_v3"):
            self.assertNotIn(banned, blob)
        ok = agent.send_daily_summary(dry_run=True, metrics=metrics)
        self.assertTrue(ok)
        saved = json.loads((self.out / "latest_daily_metrics.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["unified_24h"]["n"], 2)
        self.assertEqual(saved["live_safety"]["trades_telemetry_n"], 3)


if __name__ == "__main__":
    unittest.main()
