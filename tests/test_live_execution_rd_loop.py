#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for LIVE execution R&D loop (offline, LIVE=OFF)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False

from scripts.research import live_execution_rd_loop as rd  # noqa: E402


JST = timezone(timedelta(hours=9))


class TestMetrics(unittest.TestCase):
    def test_avg_win_loss_payoff(self):
        avg_w, avg_l, payoff = rd._avg_win_loss([1.5, 1.5, -5.0, -3.0])
        self.assertAlmostEqual(avg_w, 1.5)
        self.assertAlmostEqual(avg_l, -4.0)
        self.assertAlmostEqual(payoff, 1.5 / 4.0)

    def test_sl_prot_slippage(self):
        rows = [
            {"exit_reason": "SL (ret=-4.00bp age=10s)", "pnl_bp": -5.0},
            {"exit_reason": "PROT_CAP_EXIT (ret=-3.50bp warn_age=1s)", "pnl_bp": -4.5},
            {"exit_reason": "TP (ret=+2.00bp age=5s)", "pnl_bp": 2.0},
        ]
        slip = rd._sl_prot_slippage_bp(rows)
        # (-5 - -4) + (-4.5 - -3.5) / 2 = (-1 + -1)/2 = -1
        self.assertAlmostEqual(slip, -1.0)

    def test_resting_small_loss_rate(self):
        rows = [
            {"exit_reason": "RESTING_EXIT", "pnl_bp": -0.5},
            {"exit_reason": "RESTING_EXIT", "pnl_bp": 0.5},
            {"exit_reason": "TP", "pnl_bp": 1.5},
            {"exit_reason": "SL (ret=-4bp)", "pnl_bp": -4.0},
        ]
        self.assertAlmostEqual(rd._resting_small_loss_rate(rows), 0.25)

    def test_compare_window_synthetic(self):
        start = datetime(2026, 11, 16, 16, 30, tzinfo=JST)
        end = datetime(2026, 11, 16, 18, 15, tzinfo=JST)
        live = [
            {
                "ts": start.timestamp() + 60,
                "pnl_bp": 1.5,
                "exit_reason": "TP_RESTING (age=10s)",
                "px_src": "GETEXECUTIONS",
            },
            {
                "ts": start.timestamp() + 120,
                "pnl_bp": -5.0,
                "exit_reason": "SL (ret=-4.00bp age=20s)",
                "px_src": "GETEXECUTIONS",
            },
        ]
        with mock.patch.object(rd, "_dry_rows_in_window", return_value=[
            {"ret_bp": 7.0, "exit_tag": "TP"},
            {"ret_bp": -4.0, "exit_tag": "SL"},
        ]), mock.patch.object(rd, "_cancel_rate", return_value=0.81):
            m = rd.compare_rows(
                live,
                [
                    {"ret_bp": 7.0, "exit_tag": "TP"},
                    {"ret_bp": -4.0, "exit_tag": "SL"},
                ],
                window_start=start.isoformat(),
                window_end=end.isoformat(),
            )
            m["cancel_rate"] = 0.81
        self.assertEqual(m["live"]["n"], 2)
        self.assertEqual(m["dry"]["n"], 2)
        self.assertAlmostEqual(m["live"]["payoff_ratio"], 1.5 / 5.0)
        self.assertAlmostEqual(m["dry"]["payoff_ratio"], 7.0 / 4.0)
        self.assertEqual(m["cancel_rate"], 0.81)
        self.assertIn("sl_prot_slippage_bp", m)
        self.assertIn("tp_cap_loss_bp", m)
        self.assertIn("fee_and_cross_slip_bp", m)
        self.assertIn("resting_small_loss_rate", m)
        self.assertIn("px_src_rate", m)

    def test_clamp_whitelist(self):
        wl = rd._clamp_whitelist(
            {
                "min_hold_sec": 99.0,
                "use_fixed_tp_resting": True,
                "emergency_cross_ticks": 99,
                "entry_reprice_cooldown_sec": 0.1,
                "early_cut_bp": -9.0,
                "trail_arm_mfe_bp": 99.0,
                "favorable_only_min_hold": True,
            }
        )
        self.assertEqual(wl["min_hold_sec"], 15.0)
        self.assertEqual(wl["emergency_cross_ticks"], 5)
        self.assertEqual(wl["entry_reprice_cooldown_sec"], 2.0)
        self.assertTrue(wl["use_fixed_tp_resting"])
        self.assertIn("entry_spread_max_bp", wl)
        self.assertEqual(wl["entry_spread_max_bp"], 2.5)
        self.assertEqual(wl["cancel_velocity_10s_max"], 1.6)
        self.assertEqual(wl["touch_opp_min"], 0.004)
        self.assertEqual(wl["adverse_mom_1s_max_bp"], 0.2)
        self.assertEqual(wl["adverse_mom_max_bp"], 0.5)
        self.assertEqual(wl["chase_mom_1s_max_bp"], 0.457)
        self.assertEqual(wl["adverse_tape_max"], 0.008)
        self.assertEqual(wl["early_cut_bp"], -3.5)
        self.assertEqual(wl["trail_arm_mfe_bp"], 5.0)
        self.assertTrue(wl["favorable_only_min_hold"])
        self.assertEqual(wl["ih_min_hold_sec"], 10.0)
        self.assertEqual(wl["ih_min_dd_bp"], 1.5)

    def test_review_cadence_defaults(self):
        self.assertEqual(rd.DEFAULT_REVIEW_TRADES, 15)
        self.assertEqual(rd.DEFAULT_REVIEW_MINUTES, 180)
        self.assertEqual(rd.DEFAULT_MIN_N, 15)

    def test_asym_exit_cf_and_bottleneck(self):
        rows = [
            {
                "pnl_bp": -4.0,
                "mfe_bp": 0.2,
                "mae_bp": -2.0,
                "t_to_mfe_sec": 5.0,
                "t_to_mae_sec": 2.0,
                "exit_reason": "SL (ret=-3.50bp)",
            },
            {
                "pnl_bp": -4.0,
                "mfe_bp": 0.1,
                "mae_bp": -2.5,
                "t_to_mfe_sec": 4.0,
                "t_to_mae_sec": 1.0,
                "exit_reason": "SL (ret=-3.50bp)",
            },
            {
                "pnl_bp": 1.5,
                "mfe_bp": 2.5,
                "mae_bp": -0.2,
                "t_to_mfe_sec": 3.0,
                "t_to_mae_sec": 1.0,
                "exit_reason": "TP (ret=+1.50bp)",
            },
        ]
        cf = rd.asym_exit_cf_summary(rows)
        self.assertGreater(cf["lift_bp"], 0.0)
        self.assertEqual(cf["never_fav_loss_n"], 2)
        metrics = {
            "live": {"n": 3, "avg_win_bp": 1.5, "payoff_ratio": 0.3},
            "dry": {"avg_win_bp": 1.5, "payoff_ratio": 1.0},
            "tp_cap_loss_bp": 0.0,
            "sl_prot_slippage_bp": 0.0,
            "cancel_rate": 0.1,
            "resting_small_loss_rate": 0.0,
            "asym_exit_cf": cf,
        }
        self.assertEqual(rd._bottleneck(metrics), "ASYM_EXIT")
        nxt = rd._step_tune(dict(rd.CYCLE2_PARAMS), "ASYM_EXIT")
        # CYCLE2 already has COMBO early_cut=-2.5 → tighten by +0.25
        self.assertEqual(nxt["early_cut_bp"], -2.25)
        self.assertEqual(nxt["trail_arm_mfe_bp"], 1.5)
        self.assertTrue(nxt["favorable_only_min_hold"])

    def test_append_ledger_not_experiment(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "live_execution_ledger.jsonl"
            row = {"cycle_id": "TEST", "status": "PROPOSED"}
            rd.append_ledger(row, path=path)
            lines = path.read_text().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["cycle_id"], "TEST")
            self.assertNotEqual(path.resolve(), rd.EXPERIMENT_LEDGER.resolve())

    def test_rollback_noop_when_previous_equals_current(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            params_path = td_path / "live_exec_params.json"
            ledger_path = td_path / "live_execution_ledger.jsonl"
            wl = {
                "min_hold_sec": 2.0,
                "use_fixed_tp_resting": False,
                "emergency_cross_ticks": 3,
                "entry_reprice_cooldown_sec": 6.0,
            }
            params = {
                "cycle_id": "EXEC_CYCLE_002_RESTING_HOLD",
                "hard_locks": dict(rd.HARD_LOCKS),
                "whitelist": dict(wl),
                "previous": dict(wl),  # identical → noop rollback
                "previous_metrics": {
                    "payoff_ratio": 0.9,
                    "ev_bp": 1.0,
                    "resting_small_loss_rate": 0.05,
                    "n": 30,
                },
            }
            params_path.write_text(json.dumps(params), encoding="utf-8")
            live_rows = [
                {
                    "ts": datetime(2026, 11, 16, 21, 30, tzinfo=JST).timestamp() + i,
                    "pnl_bp": -1.0 if i % 2 else 0.5,
                    "exit_reason": "RESTING_EXIT" if i % 2 else "TP (ret=+1.5bp)",
                    "px_src": "GETEXECUTIONS",
                }
                for i in range(25)
            ]
            metrics = {
                "live": {
                    "n": 25,
                    "payoff_ratio": 0.2,  # worse than previous 0.9
                    "ev_bp": -0.5,
                    "avg_win_bp": 0.5,
                    "avg_loss_bp": -1.0,
                },
                "dry": {"payoff_ratio": 1.0, "avg_win_bp": 4.0},
                "resting_small_loss_rate": 0.40,  # worse than previous 0.05
            }
            with mock.patch.object(rd, "PARAMS_PATH", params_path), mock.patch.object(
                rd, "EXEC_LEDGER", ledger_path
            ), mock.patch.object(
                rd, "evaluate_last_n", return_value={"ok": True, "n": 25, "metrics": metrics}
            ), mock.patch.object(rd, "_live_rows", return_value=live_rows):
                out = rd.auto_tune_bounded(
                    n=25,
                    min_n=20,
                    baseline_payoff=None,
                    baseline_ev=None,
                    baseline_resting=None,
                )
            self.assertEqual(out["action"], "AUTO_EXEC_ROLLBACK")
            self.assertTrue(out.get("noop"))
            lines = ledger_path.read_text(encoding="utf-8").splitlines()
            self.assertGreaterEqual(len(lines), 1)
            row = json.loads(lines[-1])
            self.assertEqual(row["status"], "AUTO_EXEC_ROLLBACK")
            self.assertTrue(row.get("noop"))

    def test_baselines_prefer_previous_metrics(self):
        params = {
            "previous_metrics": {
                "payoff_ratio": 0.5377,
                "ev_bp": -0.9134,
                "resting_small_loss_rate": 0.2727,
            }
        }
        p, e, r = rd._baselines_from_previous_metrics(
            params,
            baseline_payoff=0.2681,
            baseline_ev=-2.0317,
            baseline_resting=0.1667,
        )
        self.assertAlmostEqual(p, 0.5377)
        self.assertAlmostEqual(e, -0.9134)
        self.assertAlmostEqual(r, 0.2727)

    def test_normalize_go_telemetry_row(self):
        raw = {
            "realized_bp": -4.5,
            "realized_jpy": -4.5,
            "exit_ts_jst": "2026-11-18T10:00:00+09:00",
            "side": "BUY",
            "exit_reason": "SL (ret=-4.00bp)",
            "wobi": 0.4,
            "ofi": 0.1,
            "spread_bp": 1.2,
            "source": "go_trades_telemetry",
        }
        n = rd._normalize_trade_row(raw)
        self.assertAlmostEqual(n["pnl_bp"], -4.5)
        self.assertEqual(n["entry_side"], "BUY")
        self.assertEqual(n["px_src"], "GO_TELEMETRY")
        self.assertIn("ts", n)

    def test_win_loss_feature_summary(self):
        rows = [
            {"pnl_bp": 1.5, "wobi": 0.5, "spread_bp": 1.0, "exit_reason": "TP (ret=+1.5bp)"},
            {"pnl_bp": 1.0, "wobi": 0.4, "spread_bp": 1.1, "exit_reason": "RESTING_EXIT"},
            {"pnl_bp": -5.0, "wobi": 0.1, "spread_bp": 2.5, "exit_reason": "SL (ret=-4bp)"},
            {"pnl_bp": -4.0, "wobi": 0.05, "spread_bp": 2.2, "exit_reason": "SL (ret=-4bp)"},
        ]
        s = rd.win_loss_feature_summary(rows)
        self.assertEqual(s["wins"], 2)
        self.assertEqual(s["losses"], 2)
        self.assertIn("wobi", s["features"])
        self.assertTrue(s["top_loss_feature_deltas"])

    def test_decide_auton_restart_caps_consec_loss(self):
        d0 = rd.decide_auton_restart(
            stop_reason="STOP_CONSEC_LOSS 8>=8",
            consec_auton_restarts=0,
            tests_ok=True,
            hard_pnl=False,
        )
        self.assertTrue(d0["restart"])
        self.assertEqual(d0["consec_auton_restarts"], 1)
        d3 = rd.decide_auton_restart(
            stop_reason="STOP_CONSEC_LOSS 8>=8",
            consec_auton_restarts=3,
            tests_ok=True,
            hard_pnl=False,
        )
        self.assertFalse(d3["restart"])
        self.assertTrue(d3["halt"])
        hard = rd.decide_auton_restart(
            stop_reason="STOP_PNL_BP -81<=-80",
            consec_auton_restarts=0,
            tests_ok=True,
            hard_pnl=True,
        )
        self.assertTrue(hard["halt"])
        clean = rd.decide_auton_restart(
            stop_reason="",
            consec_auton_restarts=2,
            tests_ok=True,
            hard_pnl=False,
        )
        self.assertTrue(clean["restart"])
        self.assertEqual(clean["consec_auton_restarts"], 0)

    def test_notify_daemon_event_disable_flag_no_network(self):
        prev = os.environ.get("DISABLE_DISCORD_NOTIFY")
        os.environ["DISABLE_DISCORD_NOTIFY"] = "1"
        try:
            out = rd.notify_daemon_event("[TEST] offline", "unit", color=0x3498DB)
            self.assertTrue(out.get("ok"))
            self.assertEqual(out.get("http_status"), 204)
        finally:
            if prev is None:
                os.environ.pop("DISABLE_DISCORD_NOTIFY", None)
            else:
                os.environ["DISABLE_DISCORD_NOTIFY"] = prev

    def test_load_post_live_discord_without_package_init(self):
        fn = rd._load_post_live_discord()
        self.assertTrue(callable(fn))

    def test_write_go_flag_stopped_sigterms_live_pids(self):
        with tempfile.TemporaryDirectory() as td:
            flag = Path(td) / "GO_WOBIMM_LIVE.flag"
            with mock.patch.object(rd, "GO_FLAG", flag), mock.patch.object(
                rd, "list_go_live_prot_pids", return_value=[424242]
            ), mock.patch.object(rd.os, "kill") as kill:
                rd.write_go_flag(
                    status="STOPPED", reason="AUTO_EXEC_ROLLBACK", operator="unit"
                )
                text = flag.read_text(encoding="utf-8")
                self.assertIn("status=STOPPED", text)
                self.assertIn("reason=AUTO_EXEC_ROLLBACK", text)
                self.assertNotIn("go_native_", text)
                kill.assert_called_once()
                self.assertEqual(kill.call_args[0][0], 424242)

    def test_daemon_watch_resets_consec_worsen(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "daemon_state.json"
            state_path.write_text(
                json.dumps({"consec_worsen": 3, "total_cycles": 19}),
                encoding="utf-8",
            )
            go_flag = Path(td) / "GO_WOBIMM_LIVE.flag"
            go_flag.write_text("status=ACTIVE\nreason=unit\n", encoding="utf-8")
            with mock.patch.object(rd, "DAEMON_STATE_PATH", state_path), mock.patch.object(
                rd, "_live_rows", return_value=[]
            ), mock.patch.object(rd, "GO_FLAG", go_flag), mock.patch.object(
                rd, "live_process_alive", return_value=False
            ), mock.patch.object(
                rd, "run_session_evaluate_and_tune", return_value={"result": {}}
            ), mock.patch.object(rd, "notify_daemon_event", return_value={"ok": True}), mock.patch.object(
                rd, "load_params", return_value={"cycle_id": "T"}
            ), mock.patch.object(rd, "resolve_live_trade_path", return_value=Path(td) / "t.jsonl"):
                rc = rd.daemon_watch_go(
                    target_trades=15, max_minutes=1, notify_discord=False, poll_sec=1
                )
                self.assertEqual(rc, 1)  # GO_LIVE_GONE
                st = rd.load_daemon_state()
                self.assertEqual(int(st.get("consec_worsen") or 0), 0)


if __name__ == "__main__":
    unittest.main()
