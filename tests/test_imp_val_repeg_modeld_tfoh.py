# -*- coding: utf-8 -*-
"""Unit tests for offline improvement validation helpers (WIRE=NO)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "scripts" / "research" / "imp_val_repeg_modeld_tfoh.py"

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"


def _load():
    import sys

    name = "imp_val_repeg_modeld_tfoh"
    spec = importlib.util.spec_from_file_location(name, MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = mod  # required before dataclass processing under importlib
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def m():
    return _load()


def test_governance_locks(m):
    assert m.WIRE == "NO"
    assert m.ENFORCE == 0
    assert m.LIVE == "OFF"
    assert m.AUTO_APPLY == "OFF"
    assert m.AUTO_APPLY_LIVE is False


def test_no_leak_rejects_fwd(m):
    with pytest.raises(AssertionError):
        m.assert_no_leak(["micro_dev", "fwd_ret"])


def test_quote_px_ticks_off(m):
    assert m.quote_px(1.0, 100.0, 101.0, 0) == 100.0
    assert m.quote_px(1.0, 100.0, 101.0, 1) == 99.0
    assert m.quote_px(-1.0, 100.0, 101.0, 1) == 102.0


def test_max_repeg_freeze_does_not_pull(m):
    # synthetic book: tip moves every bar; freeze after 0 repeg should keep order resting
    n = 40
    fl = {
        "t_sec": np.arange(n, dtype=np.float64),
        "mid": np.full(n, 100.5),
        "bb": np.arange(100.0, 100.0 + n, dtype=np.float64),
        "ba": np.arange(101.0, 101.0 + n, dtype=np.float64),
        "queue_depletion_rate_bid": np.zeros(n),
        "queue_depletion_rate_ask": np.zeros(n),
        "micro_dev": np.zeros(n),
        "book_replenish_ratio": np.ones(n),
        "liquidity_evaporate_tail": np.zeros(n),
        "cancel_spike_no_taker": np.zeros(n),
        "spread_bp": np.ones(n),
    }
    edges = np.zeros(n)
    edges[0] = 1.0
    agg = m.simulate_quote_policy(
        fl,
        edges,
        0,
        n,
        min_rest_s=2.5,
        max_repeg=0,
        freeze_after_max=True,
        ticks_off=0,
        quote_hold_s=20.0,
        mark_horizon_s=5.0,
    )
    assert agg.pulls == 0
    assert agg.placed == 1


def test_hold_cap_shortens_mean_hold(m):
    n = 200
    t = np.arange(n, dtype=np.float64)
    # trending mid against a long after fill-friendly depletion
    mid = 100.0 + 0.01 * t
    fl = {
        "t_sec": t,
        "mid": mid,
        "bb": mid - 0.5,
        "ba": mid + 0.5,
        "queue_depletion_rate_bid": np.full(n, 0.05),
        "queue_depletion_rate_ask": np.full(n, 0.05),
        "micro_dev": np.full(n, -1.0),  # favors BUY fade side=+1 when micro<0
        "book_replenish_ratio": np.ones(n),
        "liquidity_evaporate_tail": np.zeros(n),
        "cancel_spike_no_taker": np.zeros(n),
        "spread_bp": np.ones(n),
    }
    edges = np.zeros(n)
    edges[5] = 1.0
    base = m.simulate_tfoh_exits(
        fl,
        edges,
        0,
        n,
        hold_cap_s=900.0,
        reverse_bp=99.0,
        min_hold_before_rev_s=9999.0,
        entry_ticks_off=0,
        quote_hold_s=30.0,
        baseline_horizon_s=900.0,
    )
    capped = m.simulate_tfoh_exits(
        fl,
        edges,
        0,
        n,
        hold_cap_s=20.0,
        reverse_bp=99.0,
        min_hold_before_rev_s=9999.0,
        entry_ticks_off=0,
        quote_hold_s=30.0,
        baseline_horizon_s=900.0,
    )
    if base.fills and capped.fills:
        assert float(np.mean(capped.holds)) <= float(np.mean(base.holds)) + 1e-9
