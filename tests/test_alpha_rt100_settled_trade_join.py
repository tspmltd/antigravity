# -*- coding: utf-8 -*-
"""Unit tests for Alpha↔RT100 settled trade join helpers."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = ROOT / "scripts" / "research" / "alpha_rt100_settled_trade_join.py"

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"


def _load():
    name = "alpha_rt100_settled_trade_join"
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


def test_px_pnl_bp(m):
    assert abs(m.px_pnl_bp("BUY", 100.0, 100.1) - 10.0) < 1e-6
    assert abs(m.px_pnl_bp("SELL", 100.0, 99.9) - 10.0) < 1e-6


def test_join_greedy_within_tol(m):
    a = [
        m.SettledRT("alpha", "P2_VR1_3STATE", "BUY", 100.0, 200.0, 100.0, 100.1, 10.0),
        m.SettledRT("alpha", "P2_VR1_3STATE", "BUY", 300.0, 400.0, 100.0, 99.9, -10.0),
    ]
    r = [
        m.SettledRT("rt100_lb", "P2_VR1_3STATE", "BUY", 100.0, 210.0, 100.0, 100.05, 5.0),
        m.SettledRT("rt100_lb", "P2_VR1_3STATE", "BUY", 300.0, 900.0, 100.0, 99.9, -10.0),  # far
    ]
    j = m.join_trades(a, r, tol_s=30.0)
    assert len(j["matched"]) == 1
    assert j["matched"][0]["delta_bp"] == 5.0
    assert j["unmatched_alpha_n"] == 1
    assert j["unmatched_rt_n"] == 1
