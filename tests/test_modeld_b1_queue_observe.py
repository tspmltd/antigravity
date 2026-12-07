# -*- coding: utf-8 -*-
"""Unit tests for ModelD B1 queue-reach observe helpers."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "scripts" / "research" / "modeld_b1_queue_observe.py"

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"


def _load():
    name = "modeld_b1_queue_observe"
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
    assert m.AUTO_APPLY == "OFF" and m.AUTO_APPLY_LIVE is False


def test_cf_limit_tip0_vs_skew(m):
    assert m.cf_limit(100.0, True, 0) == 100.0
    assert m.cf_limit(100.0, True, 1) == 99.0
    assert m.cf_limit(100.0, False, 0) == 100.0
    assert m.cf_limit(100.0, False, 1) == 101.0


def test_would_fill_requires_own_size(m):
    """Defect2: after draining ahead 0.010, must still consume own SIZE 0.001."""
    # 0.0105 clears ahead + 0.0005 own → NOT full fill
    prints = [(1.0, "SELL", 99.0, 0.0105)]
    pt = np.array([1.0])
    filled, _, touch = m.would_fill(pt, prints, 0.0, 2.0, True, 100.0)
    assert touch == 0.0105
    assert not filled

    # exactly QUEUE_NEED=0.011 → fill
    prints2 = [(1.0, "SELL", 99.0, 0.011)]
    filled2, fu, _ = m.would_fill(pt, prints2, 0.0, 2.0, True, 100.0)
    assert filled2 and fu == 1.0


def test_queue_reach_label(m):
    prints = [(1.0, "SELL", 99.0, 0.02)]
    pt = np.array([1.0])
    touch, n = m.touch_at_limit(pt, prints, 0.0, 2.0, True, 100.0)
    assert n == 1 and touch >= m.QUEUE_NEED
    filled, fu, _ = m.would_fill(pt, prints, 0.0, 2.0, True, 100.0)
    assert filled and fu == 1.0


def test_nonreach_small_print(m):
    prints = [(1.0, "SELL", 99.0, 0.001)]
    pt = np.array([1.0])
    touch, _ = m.touch_at_limit(pt, prints, 0.0, 2.0, True, 100.0)
    assert touch < m.QUEUE_NEED
    filled, _, _ = m.would_fill(pt, prints, 0.0, 2.0, True, 100.0)
    assert not filled


def test_timeline_repeg_resets_queue(m):
    """Defect2: chase/repeg must reset ahead+own; volume split across limits does not stack."""
    # Two limits; 0.0105 at each — without reset would almost fill; with reset neither leg fills
    prints = [
        (1.0, "SELL", 100.0, 0.0105),  # at tip
        (3.0, "SELL", 101.0, 0.0105),  # after chase up
    ]
    pt = np.array([p[0] for p in prints])
    timeline = [(0.5, 100.0), (2.5, 101.0)]
    filled, _, touch, _ = m.would_fill_timeline(pt, prints, timeline, 5.0, True, skew_s=0.0)
    assert not filled
    assert touch == pytest.approx(0.021)

    # Same limit continuous: volume stacks → fill
    timeline2 = [(0.5, 100.0), (2.5, 100.0)]
    prints2 = [
        (1.0, "SELL", 100.0, 0.0105),
        (3.0, "SELL", 100.0, 0.0105),
    ]
    pt2 = np.array([p[0] for p in prints2])
    filled2, fu, _, _ = m.would_fill_timeline(pt2, prints2, timeline2, 5.0, True, skew_s=0.0)
    assert filled2 and fu == 3.0


def test_decision_uses_all_not_reach_subset(m):
    """Defect1: gates must key off ALL chains, not reach_B1 conditioned."""
    b0 = {
        "N_chains": 100,
        "reach_rate": 0.10,
        "fill_rate_of_chains": 0.05,
        "Net_bp": -10.0,
        "bp_per_fill": -2.0,
        "N_fills": 5,
    }
    # B1 better only on a hypothetical reach subset, but worse on ALL
    b1_worse_all = {
        "N_chains": 100,
        "reach_rate": 0.08,
        "fill_rate_of_chains": 0.04,
        "Net_bp": -20.0,
        "bp_per_fill": -3.0,
        "N_fills": 4,
    }
    d = m.decide_b1_vs_b0(b1_worse_all, b0)
    assert d["gate_basis"] == "B1_ALL_vs_B0_ALL"
    assert d["verdict"] != "OBSERVE_POSITIVE_KEEP_LIMITED"
    assert d["promote"] is False

    b1_better = {
        "N_chains": 100,
        "reach_rate": 0.20,
        "fill_rate_of_chains": 0.10,
        "Net_bp": 5.0,
        "bp_per_fill": -1.5,
        "N_fills": 10,
    }
    d2 = m.decide_b1_vs_b0(b1_better, b0)
    assert d2["verdict"] == "OBSERVE_POSITIVE_KEEP_LIMITED"


def test_occupancy_skips_overlap(m):
    """Defect3: overlapping fills must not both enter Net/MaxDD."""
    evs = [
        {"fill_unix": 100.0, "bp": 1.0},
        {"fill_unix": 110.0, "bp": 2.0},  # within MARK+wait+cool of first
        {"fill_unix": 100.0 + m.MARK_S + m.EXIT_MAKER_WAIT_S + m.COOLDOWN_S + 1.0, "bp": 3.0},
    ]
    kept = m.apply_occupancy(evs)
    assert len(kept) == 2
    assert kept[0]["bp"] == 1.0
    assert kept[1]["bp"] == 3.0


def test_markout_not_raw_mid(m):
    """Defect3: costed markout subtracts taker fee path — not free mid."""
    n = 120
    fl = {
        "t_sec": np.arange(1000.0, 1000.0 + n, dtype=np.float64),
        "mid": np.full(n, 100.5),
        "bb": np.full(n, 100.0),
        "ba": np.full(n, 101.0),
    }
    # fill at 1000+5 → mark at +60
    prints = [(1005.0 + i, "SELL", 100.0, 0.001) for i in range(70)]
    pt = np.array([p[0] for p in prints])
    bp, src = m.markout_bp_costed(fl, pt, prints, True, 100.0, 1005.0)
    assert bp is not None
    assert "mid" not in src.lower() or "proxy" not in src.lower()
    # long entry 100, taker exit at bid ~100 → ~0 - 3bp fee
    assert bp <= 0.0


def test_no_future_leak_assert(m):
    with pytest.raises(AssertionError):
        m.assert_no_leak(["fwd_ret"])
