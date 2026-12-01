# -*- coding: utf-8 -*-
"""TF dryrun unit smoke — governance + allowlist + no CH_*."""
from __future__ import annotations

import numpy as np

from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.pfill import (
    PFILL_THETA,
    REPEG_COOLDOWN_S,
    estimate_p_fill,
    should_exit_pfill_repeg,
)
from scripts.research.tape_feature_lab.stage1_ic import FORCE_CROSS_SLIP_BP
from scripts.research.tf_dryrun import AUTO_APPLY_LIVE, ENFORCE, LIVE, WIRE
from scripts.research.tf_dryrun.engine import StrategyEngine
from scripts.research.tf_dryrun.strategies import (
    FEATURE_NAMES,
    TF_DRYRUN_ALLOWLIST,
    TF_STRATEGIES,
    TfStrategySpec,
)


def test_governance_locks():
    assert WIRE == "NO"
    assert ENFORCE == 0
    assert LIVE == "OFF"
    assert AUTO_APPLY_LIVE is False
    assert FORCE_CROSS_SLIP_BP == -1.5


def test_allowlist_no_ch():
    assert len(TF_DRYRUN_ALLOWLIST) == 10
    assert len(TF_STRATEGIES) == 10
    assert not any(x.startswith("CH_") for x in TF_DRYRUN_ALLOWLIST)
    ids = {s.strategy_id for s in TF_STRATEGIES}
    assert ids == set(TF_DRYRUN_ALLOWLIST)


def test_features_and_horizons():
    assert FEATURE_NAMES == (
        "bollinger_band_reentry",
        "breakout_flow_900s",
        "overheat_stall_rev",
        "regime_flow_1s",
        "rsi_extreme_stall",
        "taker_trend_10s_vr20_imb85_long",
    )
    by = {s.strategy_id: s for s in TF_STRATEGIES}
    assert by["TF_BB_REENTRY_900"].horizon_s == 900
    assert by["TF_BB_REENTRY_900"].tp_bp == 15.0
    assert by["TF_BB_REENTRY_900"].profile == "maker_exit_pfill_repeg_wide"
    assert by["TF_OVERHEAT_STALL_900"].profile == "maker_exit_pfill_repeg_wide"
    assert by["TF_RSI_STALL_1200"].profile == "maker_exit_pfill_repeg_wide"
    assert by["TF_BB_REENTRY_1200"].profile == "maker_patient"
    assert by["TF_BB_REENTRY_1200"].tp_bp == 8.0
    assert by["TF_BB_REENTRY_1200"].sl_bp == -20.0
    assert by["TF_OVERHEAT_STALL_900"].feature == "overheat_stall_rev"
    assert by["TF_RSI_STALL_1200"].feature == "rsi_extreme_stall"
    assert by["TF_REGIME_FLOW_600"].feature == "regime_flow_1s"
    assert by["TF_REGIME_FLOW_600"].horizon_s == 600
    assert by["TF_REGIME_FLOW_600"].profile == "maker_exit_pfill_repeg_wide"
    assert by["TF_REGIME_FLOW_600"].tp_bp == 15.0
    assert by["TF_REGIME_FLOW_600"].sl_bp == -35.0
    assert by["TF_REGIME_FLOW_900"].feature == "regime_flow_1s"
    assert by["TF_REGIME_FLOW_900"].horizon_s == 900
    assert by["TF_REGIME_FLOW_900"].profile == "maker_exit_pfill_repeg_wide"
    assert by["TF_REGIME_FLOW_900"].tp_bp == 15.0
    assert by["TF_REGIME_FLOW_900"].sl_bp == -35.0
    assert by["TF_BREAKOUT_FLOW_900"].feature == "breakout_flow_900s"
    assert by["TF_BREAKOUT_FLOW_900"].horizon_s == 900
    assert by["TF_BREAKOUT_FLOW_900"].sl_bp == -90.0
    assert by["TF_BREAKOUT_FLOW_900"].profile == "maker_exit_pfill_repeg_wide"
    assert by["TF_BREAKOUT_FLOW_900"].ev_mode is False
    assert by["TF_BREAKOUT_FLOW_EV_900"].feature == "breakout_flow_900s"
    assert by["TF_BREAKOUT_FLOW_EV_900"].horizon_s == 900
    assert by["TF_BREAKOUT_FLOW_EV_900"].sl_bp == -90.0
    assert by["TF_BREAKOUT_FLOW_EV_900"].ev_mode is True
    assert by["TF_TAKER_TREND_VR20_IMB85_120"].feature == "taker_trend_10s_vr20_imb85_long"
    assert by["TF_TAKER_TREND_VR20_IMB85_120"].horizon_s == 120
    assert by["TF_REGIME_FLOW_1S_600"].feature == "regime_flow_1s"
    assert by["TF_REGIME_FLOW_1S_600"].profile == "maker_patient"


def test_exit_pfill_repeg_triggers_kill_and_respects_cooldown():
    assert PFILL_THETA == 0.50
    assert REPEG_COOLDOWN_S == 2.5
    p_low = estimate_p_fill(
        side="SELL",
        quote_px=101.0,
        bb=100.0,
        ba=102.0,  # 1 tick off → decays
        queue_left=1.0,
        own_left=0.001,
        opp_vel=0.0,
        rem_ttl_s=10.0,
    )
    assert p_low < PFILL_THETA
    assert should_exit_pfill_repeg(p_low, now=100.0, last_repeg_t=-1e18)
    assert not should_exit_pfill_repeg(p_low, now=101.0, last_repeg_t=100.0)  # CD


def test_engine_exit_repeg_path_wires_no():
    spec = TfStrategySpec(
        strategy_id="TF_TEST_EXIT_PFILL",
        feature="bollinger_band_reentry",
        horizon_s=30,
        profile="maker_exit_pfill_repeg_wide",
        tp_bp=15.0,
        sl_bp=-35.0,
    )
    eng = StrategyEngine(spec=spec)
    assert eng.exit_pfill_repeg is True
    n = 80
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = np.full(n, 10_000_000.0)
    # ramp mid up so a BUY fill can hit TP quickly after entry
    mid = mid + np.linspace(0, 5000, n)
    chunk = TapeChunk(
        wall_ms=wall,
        mid=mid,
        bb=mid - 50,
        ba=mid + 50,
        bb_sz=np.full(n, 0.001),
        ba_sz=np.full(n, 0.001),
        spread_bp=np.full(n, 1.0),
        micro_skew_bp=np.zeros(n),
        bid_depth5=np.full(n, 0.001),
        ask_depth5=np.full(n, 0.001),
        print_buy_qty=np.full(n, 0.05),
        print_sell_qty=np.full(n, 0.05),
        print_buy_n=np.ones(n),
        print_sell_n=np.ones(n),
        path="test",
        n=n,
    )
    feat = np.zeros(n)
    feat[0] = 1.0
    eng.process_chunk(chunk, feat, start_i=0)
    # governance unchanged through engine path
    assert WIRE == "NO"
    assert FORCE_CROSS_SLIP_BP == -1.5


def test_ev_mode_spec_and_stagnation():
    from scripts.research.tf_dryrun.engine import Pos
    from scripts.research.tf_dryrun.strategies import specs_by_id

    spec = specs_by_id()["TF_BREAKOUT_FLOW_EV_900"]
    assert spec.ev_mode is True
    eng = StrategyEngine(spec=spec)
    assert eng.pos is None

    # Simulate position in stagnation
    eng.pos = Pos(side="BUY", entry_px=10_000_000.0, entry_t=0.0, mfe_bp=2.0)
    n = 10
    wall = (np.arange(n) * 200).astype(np.int64) + 200_000  # now = 200s (>180s)
    mid = np.full(n, 9_999_000.0)  # unreal < 0
    chunk = TapeChunk(
        wall_ms=wall,
        mid=mid,
        bb=mid - 50,
        ba=mid + 50,
        bb_sz=np.full(n, 0.001),
        ba_sz=np.full(n, 0.001),
        spread_bp=np.full(n, 1.0),
        micro_skew_bp=np.zeros(n),
        bid_depth5=np.full(n, 0.001),
        ask_depth5=np.full(n, 0.001),
        print_buy_qty=np.zeros(n),
        print_sell_qty=np.zeros(n),
        print_buy_n=np.zeros(n),
        print_sell_n=np.zeros(n),
        path="test",
        n=n,
    )
    feat = np.zeros(n)
    eng.process_chunk(chunk, feat, start_i=0)
    # Stagnation triggers want_maker_exit and stagnation_exit
    assert eng.pos is not None
    assert eng.pos.want_maker_exit is True
    assert eng.pos.stagnation_exit is True


def test_trade_to_ledger_row_includes_code_tag():
    from scripts.research.tf_dryrun.engine import ClosedTrade, trade_to_ledger_row

    tr = ClosedTrade(
        strategy_id="TF_BB_REENTRY_900",
        feature="bollinger_band_reentry",
        horizon_s=900,
        profile="maker_exit_pfill_repeg_wide",
        side="BUY",
        entry_ts=1_700_000_000.0,
        exit_ts=1_700_000_100.0,
        entry_px=10_000_000.0,
        exit_px=10_001_000.0,
        pnl_bp=1.0,
        hold_s=100.0,
        exit_kind="TP",
        mfe_bp=2.0,
        mae_bp=-0.5,
    )
    row = trade_to_ledger_row(tr)
    assert "code_tag" in row
    assert str(row["code_tag"]).startswith("tf_ops_v1+")
    assert row["WIRE"] == "NO"
    assert row["force_cross_slip_bp"] == -1.5
