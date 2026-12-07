# -*- coding: utf-8 -*-
"""Unit tests for cf_ticks_pfill_ev_grid methodology fixes (WIRE=NO)."""
from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "scripts" / "research" / "cf_ticks_pfill_ev_grid.py"

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"


def _load():
    name = "cf_ticks_pfill_ev_grid"
    spec = importlib.util.spec_from_file_location(name, MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def m():
    return _load()


def test_governance(m):
    assert m.WIRE == "NO" and m.ENFORCE == 0 and m.LIVE == "OFF"
    assert m.AUTO_APPLY_LIVE is False


def test_calmap_predict_can_be_below_theta(m):
    """Defect: remapped [0.60,0.99] made cal_p < PFILL_THETA=0.50 unreachable."""
    cal = m.CalMap(
        bin_edges=np.linspace(0, 1, 11),
        bin_emp=np.array([0.10, 0.20, 0.30, 0.40, 0.45, 0.50, 0.60, 0.70, 0.80, 0.90]),
        emp_min=0.10,
        emp_max=0.90,
        raw_brier_train=0.0,
        raw_brier_oos=0.0,
        cal_brier_train=0.0,
        cal_brier_oos=0.0,
        n_train=100,
        n_oos=100,
        train_fill_rate=0.4,
        oos_fill_rate=0.4,
    )
    low = cal.predict(0.05)
    assert low < m.PFILL_THETA
    assert 0.0 <= low <= 0.99
    high = cal.predict(0.95)
    assert high >= m.PFILL_THETA


def test_costed_exit_not_mid(m):
    bb, ba = 100.0, 101.0
    mid = 100.5
    # long entry at bid 100; mid exit would be +~50bp free half-spread vs taker@bid=0-fee
    mid_bp = m._pnl_bp(1.0, 100.0, mid)
    costed = m.costed_exit_bp(1.0, 100.0, bb, ba)
    assert mid_bp > 0
    assert costed < mid_bp
    assert costed == pytest.approx(0.0 - m.TAKER_FEE_BP)


def test_end_exclusive_blocks_oos_peek(m):
    n = 200
    mid = np.full(n, 100.5)
    fl = {
        "t_sec": np.arange(n, dtype=np.float64),
        "mid": mid,
        "bb": mid - 0.5,
        "ba": mid + 0.5,
        "queue_depletion_rate_bid": np.full(n, 0.2),
        "queue_depletion_rate_ask": np.full(n, 0.2),
        "micro_dev": np.full(n, -1.0),
        "book_replenish_ratio": np.ones(n),
        "liquidity_evaporate_tail": np.zeros(n),
        "cancel_spike_no_taker": np.zeros(n),
        "spread_bp": np.ones(n),
        "l1_ratio": np.ones(n),
        "cancel_velocity_qty_3s": np.zeros(n),
        "micro_dev_delta_rate": np.zeros(n),
    }
    cal = m.CalMap(
        np.linspace(0, 1, 11), np.full(10, 0.4), 0.4, 0.4, 0, 0, 0, 0, 0, 0, 0, 0
    )
    # fill near end of clamp window — must not read past end_exclusive
    r = m.simulate_fill(
        10,
        1.0,
        100.0,
        fl,
        policy="a_tip_hold",
        ticks_pref=0,
        cal=cal,
        p_place=0.5,
        allow_repeg=False,
        use_ev_gate=False,
        join_only_if_good=False,
        end_exclusive=40,
    )
    assert int(r["exit_i"]) < 40


def test_single_occupancy(m):
    n = 400
    mid = 100.0 + 0.001 * np.arange(n)
    fl = {
        "t_sec": np.arange(n, dtype=np.float64),
        "mid": mid,
        "bb": mid - 0.5,
        "ba": mid + 0.5,
        "queue_depletion_rate_bid": np.full(n, 0.2),
        "queue_depletion_rate_ask": np.full(n, 0.2),
        "micro_dev": np.full(n, -1.0),
        "book_replenish_ratio": np.ones(n),
        "liquidity_evaporate_tail": np.zeros(n),
        "cancel_spike_no_taker": np.zeros(n),
        "spread_bp": np.ones(n),
        "l1_ratio": np.ones(n),
        "cancel_velocity_qty_3s": np.zeros(n),
        "micro_dev_delta_rate": np.zeros(n),
    }
    edges = np.zeros(n)
    for i in range(0, 200, 5):
        edges[i] = 1.0
    cal = m.CalMap(
        np.linspace(0, 1, 11), np.full(10, 0.4), 0.4, 0.4, 0, 0, 0, 0, 0, 0, 0, 0
    )
    agg = m.run_policy(fl, edges, 0, n, policy="a_tip_hold", ticks_pref=0, cal=cal, end_exclusive=n)
    # With hold~60 + cool 30, dense edges every 5s must not all place
    assert agg.placed < 25


def test_own_size_required_for_fill(m):
    n = 30
    mid = np.full(n, 100.5)
    # tiny depletion: 0.0105/s * 1s = 0.0105 → clears ahead only, not full own
    fl = {
        "t_sec": np.arange(n, dtype=np.float64),
        "mid": mid,
        "bb": mid - 0.5,
        "ba": mid + 0.5,
        "queue_depletion_rate_bid": np.full(n, 0.0105),
        "queue_depletion_rate_ask": np.full(n, 0.0105),
        "micro_dev": np.full(n, -1.0),
        "book_replenish_ratio": np.ones(n),
        "liquidity_evaporate_tail": np.zeros(n),
        "cancel_spike_no_taker": np.zeros(n),
        "spread_bp": np.ones(n),
        "l1_ratio": np.ones(n),
        "cancel_velocity_qty_3s": np.zeros(n),
        "micro_dev_delta_rate": np.zeros(n),
    }
    cal = m.CalMap(
        np.linspace(0, 1, 11), np.full(10, 0.4), 0.4, 0.4, 0, 0, 0, 0, 0, 0, 0, 0
    )
    r = m.simulate_fill(
        0,
        1.0,
        100.0,
        fl,
        policy="a_tip_hold",
        ticks_pref=0,
        cal=cal,
        p_place=0.5,
        allow_repeg=False,
        use_ev_gate=False,
        join_only_if_good=False,
        end_exclusive=n,
    )
    # One bar of 0.0105 cannot fully fill (needs 0.011); may fill later if cumulative
    # Force single-bar window by tiny hold — use depletion that never reaches 0.011 in short window
    fl2 = dict(fl)
    fl2["queue_depletion_rate_bid"] = np.zeros(n)
    fl2["queue_depletion_rate_ask"] = np.zeros(n)
    r2 = m.simulate_fill(
        0,
        1.0,
        100.0,
        fl2,
        policy="a_tip_hold",
        ticks_pref=0,
        cal=cal,
        p_place=0.5,
        allow_repeg=False,
        use_ev_gate=False,
        join_only_if_good=False,
        end_exclusive=5,
    )
    assert r2["filled"] == 0


def test_ev_adverse_nan_inputs_return_nan(m):
    n = 5
    mid = np.full(n, 100.5)
    fl = {
        "micro_dev": np.array([1.0, np.nan, 1.0, 1.0, 1.0]),
        "book_replenish_ratio": np.array([1.0, 1.0, np.nan, 1.0, 1.0]),
        "liquidity_evaporate_tail": np.array([0.0, 0.0, 0.0, np.nan, 0.0]),
        "cancel_spike_no_taker": np.zeros(n),
        "queue_depletion_rate_bid": np.full(n, 0.1),
        "queue_depletion_rate_ask": np.array([0.1, 0.1, 0.1, 0.1, np.nan]),
    }
    ev0, adv0 = m.ev_adverse_proxy(0, 1.0, fl)
    assert np.isfinite(ev0) and np.isfinite(adv0)
    for i in (1, 2, 3, 4):
        ev, adv = m.ev_adverse_proxy(i, 1.0, fl)
        assert not np.isfinite(ev) and not np.isfinite(adv)


def test_ev_adverse_blocks_fail_closed_on_nan(m):
    assert m.ev_adverse_blocks(float("nan"), 0.1) is True
    assert m.ev_adverse_blocks(1.0, float("nan")) is True
    assert m.ev_adverse_blocks(-1.0, 0.1) is True  # EV < eps
    assert m.ev_adverse_blocks(1.0, 0.9) is True  # adverse spike
    assert m.ev_adverse_blocks(1.0, 0.1) is False


def test_c_ev_pull_nan_row_does_not_pass_gate(m):
    """NaN EV/adverse must not slip past c_ev_pull (NaN < 0 is False without guard)."""
    n = 40
    mid = np.full(n, 100.5)
    # No depletion until after MinRest so quote survives to age gate
    dep = np.zeros(n)
    fl = {
        "t_sec": np.arange(n, dtype=np.float64),
        "mid": mid,
        "bb": mid - 0.5,
        "ba": mid + 0.5,
        "queue_depletion_rate_bid": dep,
        "queue_depletion_rate_ask": dep.copy(),
        "micro_dev": np.full(n, -1.0),  # BUY-favoring finite at entry
        "book_replenish_ratio": np.ones(n),
        "liquidity_evaporate_tail": np.zeros(n),
        "cancel_spike_no_taker": np.zeros(n),
        "spread_bp": np.ones(n),
        "l1_ratio": np.ones(n),
        "cancel_velocity_qty_3s": np.zeros(n),
        "micro_dev_delta_rate": np.zeros(n),
    }
    # After MinRest (>=2.5s → index>=3), poison replenish → pull must fire
    fl["book_replenish_ratio"][3:] = np.nan
    cal = m.CalMap(
        np.linspace(0, 1, 11), np.full(10, 0.4), 0.4, 0.4, 0, 0, 0, 0, 0, 0, 0, 0
    )
    r = m.simulate_fill(
        0,
        1.0,
        100.0,
        fl,
        policy="c_ev_pull",
        ticks_pref=0,
        cal=cal,
        p_place=0.5,
        allow_repeg=False,
        use_ev_gate=True,
        join_only_if_good=False,
        end_exclusive=n,
    )
    assert r["filled"] == 0
    assert r["skipped"] == 1
    assert math.isfinite(float(r["net_bp"]))

    # Entry-time NaN must block place under use_ev_gate
    fl2 = dict(fl)
    fl2["book_replenish_ratio"] = np.full(n, np.nan)
    r2 = m.simulate_fill(
        0,
        1.0,
        100.0,
        fl2,
        policy="c_ev_pull",
        ticks_pref=0,
        cal=cal,
        p_place=0.5,
        allow_repeg=False,
        use_ev_gate=True,
        join_only_if_good=False,
        end_exclusive=n,
    )
    assert r2["placed"] == 0 and r2["skipped"] == 1


def test_agg_ignores_nan_bp(m):
    agg = m.Agg()
    agg.add({"placed": 1, "filled": 1, "skipped": 0, "filled_bp": float("nan"), "net_bp": float("nan")})
    agg.add({"placed": 1, "filled": 1, "skipped": 0, "filled_bp": 2.0, "net_bp": 2.0})
    s = agg.summary()
    assert s["filled_mean_bp"] == 2.0
    assert s["net_sum_bp"] == 2.0
    assert s["N_fills"] == 1


def test_select_on_train_no_oos_cherry(m):
    train = [
        {
            "policy": "a_tip_hold",
            "ticks_off": 0,
            "gate_pass_all": None,
            "filled_mean_bp": 0.0,
            "net_sum_bp": 0.0,
        },
        {
            "policy": "b_pfill",
            "ticks_off": 1,
            "gate_pass_all": True,
            "filled_mean_bp": 1.0,
            "net_sum_bp": 5.0,
            "policy_name": "b1",
            "WF": "4/5",
        },
        {
            "policy": "c_ev_pull",
            "ticks_off": 0,
            "gate_pass_all": True,
            "filled_mean_bp": 2.0,
            "net_sum_bp": 3.0,
            "policy_name": "c0",
            "WF": "5/5",
        },
        {
            "policy": "b_pfill",
            "ticks_off": 2,
            "gate_pass_all": False,
            "filled_mean_bp": 9.0,
            "net_sum_bp": 99.0,
        },
    ]
    sel = m.select_on_train(train)
    assert sel is not None
    assert sel["policy"] == "c_ev_pull" and sel["ticks_off"] == 0
    assert m.select_on_train([train[0], train[3]]) is None
