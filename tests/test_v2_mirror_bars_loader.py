"""Unit tests for v2 discovery Go MirrorTap (mirror_bars_1s) direct loader & schema ledger."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research import hybrid_taker_maker_bt as hbt
from scripts.research import v2_continuous_discovery_agent as v2


def _write_mirror_bars(tap_root: Path, n: int, *, start_sec: int = 1796800000) -> Path:
    d = tap_root / "mirror_bars_1s" / "date=2026-12-09"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "bars.jsonl"
    rows = []
    for i in range(n):
        bb = 7800000.0 + (i % 5) * 100.0
        ba = bb + 1000.0
        mid = 0.5 * (bb + ba)
        bb_sz = 0.10 + 0.02 * (i % 4)
        ba_sz = 0.15 + 0.01 * (i % 3)
        rows.append(
            {
                "t_sec": start_sec + i,
                "wall_ms": (start_sec + i) * 1000 + 250,
                "product": "FX_BTC_JPY",
                "mid": mid,
                "bb": bb,
                "ba": ba,
                "spread_bp": (ba - bb) / bb * 1e4,
                "bb_sz": bb_sz,
                "ba_sz": ba_sz,
                "l1_ratio": (bb_sz - ba_sz) / (bb_sz + ba_sz),
                "top5_bid_sz": 0.5,
                "top5_ask_sz": 0.6,
                "top10_bid_sz": 1.0,
                "top10_ask_sz": 1.1,
                "bid_wall_px": bb - 2000.0,
                "bid_wall_sz": 0.8,
                "ask_wall_px": ba + 2000.0,
                "ask_wall_sz": 0.9,
                "bid_vacuum_bp": 1.2,
                "ask_vacuum_bp": 1.5,
                "buy_vol_1s": 0.05 if i % 2 == 0 else 0.0,
                "sell_vol_1s": 0.03 if i % 3 == 0 else 0.0,
                "cancel_burst_5s": 0.25,
                "refill_5s": 0.50,
                "taker_buy_5s": 0.10,
                "taker_sell_5s": 0.15,
                "tap_drops": 0,
            }
        )
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return p


def test_load_mirror_bars_1s_causal_micro_parity(tmp_path: Path) -> None:
    _write_mirror_bars(tmp_path, 40)
    bar = hbt._load_mirror_bars_1s(max_hours=24, tap_root=tmp_path)

    assert bar["source"] == "mirror_bars_1s"
    assert bar["feat_source"] == "mirror_bars_1s_measured"
    assert bar["volume_source"] == "mirror_tap_public_ws"
    assert bar["volume_ok"] is True
    assert bar["unique_sec"] == 40
    assert bar["mean_gap_s"] == pytest.approx(1.0, abs=1e-3)
    assert bar["tap_drops_max"] == 0

    # Exact feature_primary.py formula parity checks (c5=0.25, r5=0.50, t5=0.25):
    assert bar["cancel_velocity_1s"][-1] == pytest.approx(0.05)
    assert bar["cancel_spike_no_taker"][-1] == pytest.approx(0.25 / (0.25 + 0.25 + 1e-12))
    assert bar["book_replenish_ratio"][-1] == pytest.approx(0.50 / 0.25)
    assert bar["book_regen_vs_evaporate"][-1] == pytest.approx(0.50 / 0.50)
    assert bar["liquidity_evaporate_tail"][-1] == pytest.approx(0.25 / 0.50)
    assert np.all(np.isfinite(bar["queue_depletion_rate_bid"]))
    assert np.all(np.isfinite(bar["queue_depletion_rate_ask"]))
    assert np.all(np.isfinite(bar["micro_dev_delta_rate"]))
    # All required LAKE_MICRO_COLS present
    for c in hbt.LAKE_MICRO_COLS:
        assert c in bar and len(bar[c]) == 40


def test_load_bars_auto_warmup_fallback_and_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_mirror_bars(tmp_path, 25)
    sentinel_fl = {"source": "feature_lake", "ts": np.arange(10, dtype=np.float64), "span_h": 1.0, "volume_source": "executions", "volume_coverage": 0.5, "volume_ok": True, "mean_gap_s": 3.5}
    monkeypatch.setattr(hbt, "_load_feature_lake_bars", lambda max_hours=72: sentinel_fl)
    monkeypatch.setattr(hbt, "CACHE", tmp_path / "no_fl_cache.npz")

    # Below threshold (25 < 100) -> falls back to feature_lake
    bar_fb = hbt.load_bars(source="auto", min_mirror_bars=100, max_hours=24, mirror_tap_root=tmp_path)
    assert bar_fb["source"] == "feature_lake"

    # Above threshold (25 >= 20) -> auto-selects mirror_bars_1s
    bar_mt = hbt.load_bars(source="auto", min_mirror_bars=20, max_hours=24, mirror_tap_root=tmp_path)
    assert bar_mt["source"] == "mirror_bars_1s"
    assert len(bar_mt["ts"]) == 25


def test_v2_schema_ledger_isolation_and_locks(tmp_path: Path) -> None:
    assert v2.WIRE == "NO"
    assert v2.ENFORCE == 0
    assert v2.LIVE == "OFF"
    assert v2.AUTO_APPLY is False
    assert v2.AUTO_APPLY_LIVE is False

    ver_fl, path_fl = v2.configure_source_schema("feature_lake", out_dir=tmp_path)
    assert ver_fl == "1.2-fl"
    assert path_fl == tmp_path / "tried_signatures_fl_v1.jsonl"

    ver_mt, path_mt = v2.configure_source_schema("mirror_bars_1s", out_dir=tmp_path)
    assert ver_mt == "1.3-mt"
    assert path_mt == tmp_path / "tried_signatures_mt_v1.jsonl"
    assert path_mt != path_fl
