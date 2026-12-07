# -*- coding: utf-8 -*-
"""Unit tests for ModelD dwell/flow + hold/exit CF (WIRE=NO)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "scripts" / "research" / "modeld_dwell_flow_hold_exit_cf.py"

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"


def _load():
    name = "modeld_dwell_flow_hold_exit_cf"
    spec = importlib.util.spec_from_file_location(name, MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def m():
    return _load()


def _fl(n=200, q=0.05, micro=-1.0):
    t = np.arange(n, dtype=np.float64)
    mid = 100.0 + 0.01 * t
    return {
        "t_sec": t,
        "mid": mid,
        "bb": mid - 0.5,
        "ba": mid + 0.5,
        "queue_depletion_rate_bid": np.full(n, q),
        "queue_depletion_rate_ask": np.full(n, q),
        "micro_dev": np.full(n, micro),
        "book_replenish_ratio": np.ones(n),
        "liquidity_evaporate_tail": np.zeros(n),
        "cancel_spike_no_taker": np.zeros(n),
        "spread_bp": np.ones(n),
    }


def test_governance(m):
    assert m.WIRE == "NO" and m.ENFORCE == 0 and m.LIVE == "OFF"
    assert m.AUTO_APPLY == "OFF" and m.AUTO_APPLY_LIVE is False


def test_no_leak(m):
    with pytest.raises(AssertionError):
        m.assert_no_leak(["fwd_ret"])


def test_exit_not_mid(m):
    # long entry 100, mid 100.5 would inflate; taker@bid 100 - 3bp fee
    bp = m._pnl_bp(1.0, 100.0, m.taker_exit_px(1.0, 100.0, 101.0)) - m.TAKER_FEE_BP
    mid_bp = m._pnl_bp(1.0, 100.0, 100.5)
    assert bp < mid_bp


def test_oppvel_gate_reduces_places(m):
    fl = _fl(n=120, q=0.0, micro=-1.0)
    edges = np.zeros(120)
    edges[5] = 1.0
    edges[40] = 1.0
    # inject opp vel only at first edge
    fl["queue_depletion_rate_bid"][5] = 0.01
    a0 = m.simulate_entry_policy(
        fl, edges, 0, 120, ticks_off=0, min_opp_vel=0.0, quote_hold_s=30.0, mark_horizon_s=30.0, end_exclusive=120
    )
    a1 = m.simulate_entry_policy(
        fl, edges, 0, 120, ticks_off=0, min_opp_vel=0.002, quote_hold_s=30.0, mark_horizon_s=30.0, end_exclusive=120
    )
    assert a1.placed <= a0.placed


def test_hold_cap_shortens(m):
    fl = _fl(n=250, q=0.1, micro=-1.0)
    edges = np.zeros(250)
    edges[5] = 1.0
    base = m.simulate_hold_exit(
        fl,
        edges,
        0,
        250,
        ticks_off=0,
        quote_hold_s=30.0,
        baseline_horizon_s=900.0,
        hold_cap_s=900.0,
        adverse_micro=99.0,
        min_hold_before_adverse_s=9999.0,
        soft_flow_arm_s=1e9,
        soft_wait_s=60.0,
        end_exclusive=250,
    )
    capped = m.simulate_hold_exit(
        fl,
        edges,
        0,
        250,
        ticks_off=0,
        quote_hold_s=30.0,
        baseline_horizon_s=900.0,
        hold_cap_s=20.0,
        adverse_micro=99.0,
        min_hold_before_adverse_s=9999.0,
        soft_flow_arm_s=1e9,
        soft_wait_s=60.0,
        end_exclusive=250,
    )
    if base.fills and capped.fills:
        assert float(np.mean(capped.holds)) <= float(np.mean(base.holds)) + 1e-9


def test_end_exclusive(m):
    fl = _fl(n=200, q=0.2)
    edges = np.zeros(200)
    edges[5] = 1.0
    agg = m.simulate_hold_exit(
        fl,
        edges,
        0,
        40,
        ticks_off=0,
        quote_hold_s=20.0,
        baseline_horizon_s=900.0,
        hold_cap_s=900.0,
        adverse_micro=99.0,
        min_hold_before_adverse_s=9999.0,
        soft_flow_arm_s=1e9,
        soft_wait_s=60.0,
        end_exclusive=40,
    )
    if agg.holds:
        assert float(np.max(agg.holds)) <= float(fl["t_sec"][39] - fl["t_sec"][5]) + 1e-9
