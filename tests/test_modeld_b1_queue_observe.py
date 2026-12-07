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


def test_queue_reach_label(m):
    # one SELL print of 0.02 BTC at/through BUY limit -> reach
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


def test_no_future_leak_assert(m):
    with pytest.raises(AssertionError):
        m.assert_no_leak(["fwd_ret"])
