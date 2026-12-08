# -*- coding: utf-8 -*-
"""Unit tests for runtime100 Discord digest new layout (1h/24h/1M)."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# Observation lock for import-side env
os.environ.setdefault("LIVE", "OFF")
os.environ.setdefault("WIRE", "NO")
os.environ.setdefault("AUTO_APPLY_LIVE", "False")
os.environ.setdefault("ENABLE_REAL_TRADING", "false")

from scripts.portfolio_runtime import runtime100_discord_digest as dig  # noqa: E402

JST = timezone(timedelta(hours=9))


def test_clip_discord_respects_1900():
    text = "x" * 2500
    out = dig._clip_discord(text)
    assert len(out) <= dig.DISCORD_CONTENT_MAX
    assert out.endswith("…(truncated)")


def test_fmt_bp_missing_is_dash():
    assert dig._fmt_bp(None, has_data=False) == "--"
    assert dig._fmt_bp(1.25, has_data=True) == "+1.2bp"


def test_collect_alerts_none_when_healthy():
    alerts = dig.collect_alerts(
        feeder="active",
        shadow="active",
        alpha={"alive": True, "ticks_1h": 10, "errors": 0, "halted": 0},
        sh_hb={
            "ts_jst": datetime.now(JST).isoformat(),
            "ipc_gaps": 0,
            "cycle_cpu_ms": 1.0,
            "err": None,
        },
        lb_1h={"taker": 0},
        lb_cum_taker=0,
        host={"load1": 0.2, "ncpu": 2, "mem_avail_pct": 50.0, "disk_used_pct": 40.0},
    )
    assert alerts == []


def test_collect_alerts_alpha_stop_and_taker(tmp_path, monkeypatch):
    monkeypatch.setattr(dig, "SHADOW_DIR", tmp_path)
    # Seed prior digest gaps so lifetime=2 alone does not alert; delta does.
    (tmp_path / "digest_ipc_gaps_state.json").write_text(
        '{"ipc_gaps": 0, "frames": 0}', encoding="utf-8"
    )
    alerts = dig.collect_alerts(
        feeder="active",
        shadow="active",
        alpha={"alive": False, "ticks_1h": 0, "errors": 0, "halted": 0},
        sh_hb={
            "ts_jst": datetime.now(JST).isoformat(),
            "ipc_gaps": 2,
            "frames": 100,
            "cycle_cpu_ms": 1.0,
            "err": None,
        },
        lb_1h={"taker": 3},
        lb_cum_taker=3,
        host={"load1": 0.2, "ncpu": 2, "mem_avail_pct": 50.0, "disk_used_pct": 40.0},
    )
    joined = " | ".join(alerts)
    assert "Alpha=STOP(tick=0)" in joined
    assert "ipc_gaps_delta=2" in joined
    assert "ipc_gaps=2" not in joined  # lifetime-only alert removed
    assert "lane_b_taker_orders(1h)=3" in joined


def test_analyze_lane_b_windows_and_shadow_layout(tmp_path, monkeypatch):
    now = datetime(2026, 12, 6, 7, 0, 0, tzinfo=JST)
    shadow_dir = tmp_path / "unified_shadow"
    shadow_dir.mkdir()
    intents = shadow_dir / "runtime100_intents.jsonl"
    lane_b = shadow_dir / "lane_b_intents.jsonl"

    # Minimal TF open→close within 1h
    t0 = (now - timedelta(minutes=30)).isoformat()
    t1 = (now - timedelta(minutes=10)).isoformat()
    rows = [
        {
            "ts_jst": t0,
            "per_strategy": {"TF_OVERHEAT_STALL_900": 0.001, "TF_BREAKOUT_FLOW_EV_900": 0, "TF_TAKER_TREND_VR20_IMB85_120": 0, "MS1x2_PROT_MODEL_D": 0},
            "intents": [
                {
                    "strategy_id": "TF_OVERHEAT_STALL_900",
                    "reason": "ENTRY_QUOTE",
                    "side": "BUY",
                    "limit_price": 10_000_000,
                }
            ],
        },
        {
            "ts_jst": t1,
            "per_strategy": {"TF_OVERHEAT_STALL_900": 0, "TF_BREAKOUT_FLOW_EV_900": 0, "TF_TAKER_TREND_VR20_IMB85_120": 0, "MS1x2_PROT_MODEL_D": 0},
            "intents": [
                {
                    "strategy_id": "TF_OVERHEAT_STALL_900",
                    "reason": "EXIT_FLOW_SURGE",
                    "side": "SELL",
                    "limit_price": 10_001_000,
                }
            ],
        },
    ]
    intents.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    lane_b.write_text(
        json.dumps(
            {
                "ts_jst": t1,
                "intents": [],
                "actions": ["FILL_EXIT:P1_MS1_CSR521:pnl=+2.5bp"],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (shadow_dir / "heartbeat.json").write_text(
        json.dumps(
            {
                "ts_jst": now.isoformat(),
                "LIVE": "OFF",
                "WIRE": "NO",
                "ipc_gaps": 0,
                "cycle_cpu_ms": 1.2,
                "err": None,
                "lane_b": {"lane_b_taker_orders": 0},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(dig, "SHADOW_DIR", shadow_dir)
    monkeypatch.setattr(dig, "_systemctl_is_active", lambda u: "active")
    monkeypatch.setattr(dig, "_now_jst", lambda: now)
    monkeypatch.setattr(
        dig,
        "analyze_alpha_windows",
        lambda **kwargs: {
            "windows": {
                w: {"pnl_jpy": 1.5 if w == "1h" else 2.0, "has_data": True, "n": 1, "by_sid_pnl": {}, "by_sid_n": {}}
                for w in ("1h", "24h", "1M")
            },
            "alive": True,
            "pid": 1,
            "ticks_1h": 100,
            "halted": 0,
            "errors": 0,
            "has_data": True,
        },
    )
    monkeypatch.setattr(
        dig,
        "analyze_live_bp_windows",
        lambda **kwargs: {w: dig._empty_window_bp() for w in ("1h", "24h", "1M")},
    )
    monkeypatch.setattr(
        dig,
        "_host_pressure",
        lambda: {"load1": 0.1, "ncpu": 2, "mem_avail_pct": 60.0, "disk_used_pct": 40.0},
    )
    monkeypatch.setattr(dig, "ALPHA_PID", tmp_path / "missing.pid")

    msg = dig.build_shadow_report()
    assert msg.startswith("📊 [1h]")
    assert "LIVE=OFF / WIRE=NO" in msg
    assert "レーンA (TF):" in msg
    assert "レーンB (MM):" in msg
    assert "Alpha (6str):" in msg
    assert "⚠️ 要注意:" in msg
    assert "• 異常なし" in msg
    assert "📋 個別戦略成績" in msg
    assert "💬 1時間経過コメント:" in msg
    assert "📈 TF戦略コメント:" in msg
    assert "🏦 MM戦略コメント:" in msg
    assert len(msg) <= dig.DISCORD_CONTENT_MAX
    # TF BUY 10_000_000 → 10_001_000 = +1.0bp
    assert "+1.0bp" in msg
    assert "+2.5bp" in msg
