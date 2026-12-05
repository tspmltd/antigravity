# -*- coding: utf-8 -*-
"""Tests for read-only signal interaction lab."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")


class TestSignalInteractionGovernance(unittest.TestCase):
    def test_auto_apply_live_false(self) -> None:
        from scripts.research import signal_interaction_agent as sia

        self.assertIs(sia.AUTO_APPLY_LIVE, False)
        self.assertEqual(sia.WIRE, "NO")
        self.assertEqual(sia.LIVE, "OFF")


class TestRegimeAndWindows(unittest.TestCase):
    def test_regime_bucketing_and_metrics(self) -> None:
        from scripts.research.signal_interaction_agent import (
            TradeEvent,
            _metrics,
            module_a_regime,
        )

        base = 1_700_000_000.0
        ev = []
        for i in range(40):
            ev.append(
                TradeEvent(
                    sid="TF_TAKER_TREND_VR20_IMB85_120",
                    side="BUY" if i % 2 == 0 else "SELL",
                    entry_ts=base + i * 60,
                    exit_ts=base + i * 60 + 30,
                    pnl_bp=2.0 if i % 3 else -1.0,
                    hold_s=30.0,
                    entry_px=9_600_000 + i * 100,
                    source="tf_dryrun",
                    lane="A",
                )
            )
        m = module_a_regime(ev)
        overall = m["by_signal"]["TF_TAKER_TREND_VR20_IMB85_120"]["overall"]
        self.assertEqual(overall["N"], 40)
        self.assertFalse(overall["flag_low_n"])
        self.assertIn("tod", m["by_signal"]["TF_TAKER_TREND_VR20_IMB85_120"])
        self.assertGreaterEqual(_metrics([1, -1, 2])["N"], 3)

    def test_confluence_and_conflict_windows(self) -> None:
        from scripts.research.signal_interaction_agent import (
            TradeEvent,
            module_b_confluence,
            module_c_conflict,
        )

        base = 1_800_000_000.0
        ev = [
            TradeEvent(
                "TF_TAKER_TREND_VR20_IMB85_120",
                "BUY",
                base,
                base + 100,
                5.0,
                100,
                9_700_000,
                "tf_dryrun",
                "A",
            ),
            TradeEvent(
                "TF_BREAKOUT_FLOW_EV_900",
                "BUY",
                base + 2.0,
                base + 200,
                3.0,
                200,
                9_700_100,
                "tf_dryrun",
                "A",
            ),
            TradeEvent(
                "TF_OVERHEAT_STALL_900",
                "SELL",
                base + 3.0,
                base + 150,
                4.0,
                150,
                9_700_050,
                "tf_dryrun",
                "A",
            ),
            TradeEvent(
                "MS1x2_PROT_MODEL_D",
                "SELL",
                base + 4.0,
                base + 90,
                -2.0,
                90,
                9_700_000,
                "unified_ledger",
                "B",
            ),
        ]
        # pad solos for metrics
        for i in range(35):
            ev.append(
                TradeEvent(
                    "TF_TAKER_TREND_VR20_IMB85_120",
                    "BUY",
                    base + 1000 + i * 10,
                    base + 1030 + i * 10,
                    1.0,
                    30,
                    9_700_000,
                    "tf_dryrun",
                    "A",
                )
            )
        b = module_b_confluence(ev)
        self.assertGreaterEqual(b["window_5s"]["n_pairs"], 1)
        c = module_c_conflict(ev)
        self.assertGreaterEqual(c["window_5s"]["n_pairs"], 1)
        # opposite pair TAKER vs OVERHEAT or BREAKOUT vs OVERHEAT
        self.assertTrue(any("OVERHEAT" in k for k in (c["window_5s"]["by_pair"] or {})))


class TestCounterfactualAndDiscordGuard(unittest.TestCase):
    def test_counterfactual_rules_score(self) -> None:
        from scripts.research.signal_interaction_agent import (
            TradeEvent,
            module_d_counterfactual,
        )

        base = 1_900_000_000.0
        tf = [
            TradeEvent(
                "TF_BREAKOUT_FLOW_EV_900",
                "BUY",
                base,
                base + 100,
                -8.0,
                100,
                9_700_000,
                "tf_dryrun",
                "A",
            ),
            TradeEvent(
                "TF_OVERHEAT_STALL_900",
                "SELL",
                base + 1.0,
                base + 50,
                2.0,
                50,
                9_700_000,
                "tf_dryrun",
                "A",
            ),
            TradeEvent(
                "TF_TAKER_TREND_VR20_IMB85_120",
                "BUY",
                base + 200,
                base + 260,
                3.0,
                60,
                9_700_000,
                "tf_dryrun",
                "A",
            ),
        ]
        mm = [
            TradeEvent(
                "MS1x2_PROT_MODEL_D",
                "SELL",
                base + 5.0,
                base + 40,
                -3.0,
                35,
                9_700_000,
                "unified_ledger",
                "B",
            ),
            TradeEvent(
                "MS1x2_PROT_MODEL_D",
                "BUY",
                base + 205.0,
                base + 240,
                -2.0,
                35,
                9_700_000,
                "unified_ledger",
                "B",
            ),
        ]
        d = module_d_counterfactual(tf + mm)
        self.assertIn("ranked", d)
        self.assertIsNotNone(d["top_rule"])
        self.assertIn("est_delta_bp", d["top_rule"])

    def test_refuse_live_webhook(self) -> None:
        from scripts.research import signal_interaction_agent as sia

        live = "https://discord.com/api/webhooks/111/LIVESECRET"
        research_same = live
        os.environ["DISCORD_LIVE_WEBHOOK_URL"] = live
        os.environ["AGY_RESEARCH_DISCORD_WEBHOOK"] = research_same
        # clear other research keys
        for k in (
            "RUNTIME100_DISCORD_WEBHOOK",
            "DISCORD_OBSERVATION_WEBHOOK_URL",
        ):
            os.environ.pop(k, None)
        with self.assertRaises(RuntimeError):
            sia.resolve_research_webhook()
        # distinct research ok
        os.environ["AGY_RESEARCH_DISCORD_WEBHOOK"] = (
            "https://discord.com/api/webhooks/222/RESEARCHSECRET"
        )
        url = sia.resolve_research_webhook()
        self.assertIn("/222/", url)
        for k in (
            "DISCORD_LIVE_WEBHOOK_URL",
            "AGY_RESEARCH_DISCORD_WEBHOOK",
        ):
            os.environ.pop(k, None)

    def test_write_reports_readonly_flags(self) -> None:
        from scripts.research.signal_interaction_agent import ReportBundle, write_reports

        b = ReportBundle(
            generated_jst="2026-12-02T00:00:00+09:00",
            japanese_summary="test",
            n_events={"total": 0},
        )
        # write to real OUT_DIR is ok (research path); ensure flags
        md, js = write_reports(b)
        self.assertTrue(md.exists())
        data = json.loads(js.read_text())
        self.assertIs(data["AUTO_APPLY_LIVE"], False)
        self.assertEqual(data["WIRE"], "NO")


if __name__ == "__main__":
    unittest.main()
