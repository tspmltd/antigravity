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


def _base_fl(n: int, *, mid=None, bb=None, ba=None, q=0.05, micro=-1.0):
    t = np.arange(n, dtype=np.float64)
    if mid is None:
        mid = np.full(n, 100.5)
    if bb is None:
        bb = mid - 0.5
    if ba is None:
        ba = mid + 0.5
    return {
        "t_sec": t,
        "mid": np.asarray(mid, dtype=np.float64),
        "bb": np.asarray(bb, dtype=np.float64),
        "ba": np.asarray(ba, dtype=np.float64),
        "queue_depletion_rate_bid": np.full(n, q, dtype=np.float64),
        "queue_depletion_rate_ask": np.full(n, q, dtype=np.float64),
        "micro_dev": np.full(n, micro, dtype=np.float64),
        "book_replenish_ratio": np.ones(n, dtype=np.float64),
        "liquidity_evaporate_tail": np.zeros(n, dtype=np.float64),
        "cancel_spike_no_taker": np.zeros(n, dtype=np.float64),
        "spread_bp": np.ones(n, dtype=np.float64),
    }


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


def test_exit_never_raw_mid(m):
    """Defect1: realized exit px must be bid or ask tip, never mid."""
    n = 30
    mid = np.full(n, 100.5)
    fl = _base_fl(n, mid=mid, bb=mid - 0.5, ba=mid + 0.5, q=0.0)
    # soft path with no queue → escalate taker at bid for long
    j, px, fee, kind = m.realize_exit(fl, 1.0, 5, urgent=False, end_exclusive=n)
    assert abs(px - 100.5) > 1e-9
    assert px in (100.0, 101.0) or px == float(fl["bb"][j]) or px == float(fl["ba"][j])
    assert kind.startswith("TAKER") or kind.startswith("MAKER")
    j2, px2, fee2, kind2 = m.realize_exit(fl, 1.0, 5, urgent=True, end_exclusive=n)
    assert px2 == float(fl["bb"][5])  # long taker sells bid
    assert fee2 == m.TAKER_FEE_BP
    assert kind2 == "TAKER"


def test_max_repeg_freeze_does_not_pull(m):
    n = 40
    fl = _base_fl(
        n,
        mid=np.full(n, 100.5),
        bb=np.arange(100.0, 100.0 + n, dtype=np.float64),
        ba=np.arange(101.0, 101.0 + n, dtype=np.float64),
        q=0.0,
    )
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
        end_exclusive=n,
    )
    assert agg.pulls == 0
    assert agg.placed == 1


def test_single_occupancy_no_overlap(m):
    """Defect2: COOLDOWN alone must not allow 30 concurrent books — busy_until after exit."""
    n = 400
    mid = 100.0 + 0.001 * np.arange(n)
    fl = _base_fl(n, mid=mid, bb=mid - 0.5, ba=mid + 0.5, q=0.2, micro=-1.0)
    edges = np.zeros(n)
    # dense edges every 5s — would overlap heavily under old COOLDOWN-only scheme
    for i in range(0, 200, 5):
        edges[i] = 1.0
    agg = m.simulate_tfoh_exits(
        fl,
        edges,
        0,
        n,
        hold_cap_s=900.0,
        reverse_bp=99.0,
        min_hold_before_rev_s=9999.0,
        entry_ticks_off=0,
        quote_hold_s=30.0,
        baseline_horizon_s=200.0,
        end_exclusive=n,
    )
    # With 200s hold + 30s cool, placements should be << edge count
    assert agg.placed < 25
    assert agg.placed >= 1


def test_tfoh_fill_rate_counts_unfilled(m):
    """Defect4: unfilled attempts must increment placed so fill_rate can be < 1."""
    n = 80
    mid = np.full(n, 100.5)
    fl = _base_fl(n, mid=mid, bb=mid - 0.5, ba=mid + 0.5, q=0.0, micro=-1.0)  # no depletion → no fill
    edges = np.zeros(n)
    edges[5] = 1.0
    agg = m.simulate_tfoh_exits(
        fl,
        edges,
        0,
        n,
        hold_cap_s=90.0,
        reverse_bp=99.0,
        min_hold_before_rev_s=9999.0,
        entry_ticks_off=0,
        quote_hold_s=10.0,
        baseline_horizon_s=900.0,
        end_exclusive=n,
    )
    assert agg.placed == 1
    assert agg.fills == 0
    assert agg.summary()["fill_rate"] == 0.0


def test_end_exclusive_blocks_fold_peek(m):
    """Defect3: path/exit must not read past end_exclusive."""
    n = 200
    mid = 100.0 + 0.01 * np.arange(n)
    fl = _base_fl(n, mid=mid, bb=mid - 0.5, ba=mid + 0.5, q=0.2)
    edges = np.zeros(n)
    edges[5] = 1.0
    f1 = 40  # fold ends early; horizon 900 would otherwise peek
    agg = m.simulate_tfoh_exits(
        fl,
        edges,
        0,
        f1,
        hold_cap_s=900.0,
        reverse_bp=99.0,
        min_hold_before_rev_s=9999.0,
        entry_ticks_off=0,
        quote_hold_s=20.0,
        baseline_horizon_s=900.0,
        end_exclusive=f1,
    )
    if agg.holds:
        # exit time index cannot exceed f1-1 → hold bounded by fold span
        assert float(np.max(agg.holds)) <= float(fl["t_sec"][f1 - 1] - fl["t_sec"][5]) + 1e-9


def test_nan_micro_skipped_in_edges(m):
    """Defect5: NaN micro_dev must not become 0.0 signal."""
    n = 20
    fl = _base_fl(n, q=0.0, micro=np.nan)
    fl["micro_dev"] = np.full(n, np.nan)
    edges = m.build_edges(fl, "fade")
    assert int(np.sum(edges != 0)) == 0


def test_hold_cap_shortens_mean_hold(m):
    n = 200
    t = np.arange(n, dtype=np.float64)
    mid = 100.0 + 0.01 * t
    fl = _base_fl(n, mid=mid, bb=mid - 0.5, ba=mid + 0.5, q=0.05, micro=-1.0)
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
        end_exclusive=n,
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
        end_exclusive=n,
    )
    if base.fills and capped.fills:
        assert float(np.mean(capped.holds)) <= float(np.mean(base.holds)) + 1e-9


def test_train_select_helper_ignores_weaker(m):
    base = {
        "policy": "A0_baseline",
        "N": 50,
        "Net_bp": 10.0,
        "bp_per_fill": 1.0,
        "fill_rate": 0.5,
        "MaxDD_bp": -5.0,
    }
    weak = {
        "policy": "A1_weak",
        "N": 50,
        "Net_bp": 5.0,
        "bp_per_fill": 0.5,
        "fill_rate": 0.5,
        "MaxDD_bp": -5.0,
    }
    strong = {
        "policy": "A2_strong",
        "N": 50,
        "Net_bp": 20.0,
        "bp_per_fill": 2.0,
        "fill_rate": 0.5,
        "MaxDD_bp": -4.0,
    }
    assert m._select_on_train([base, weak, strong], "A0") == "A2_strong"
