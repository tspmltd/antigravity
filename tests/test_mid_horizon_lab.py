"""Unit tests for mid_horizon_lab (offline, no ledger writes)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from scripts.research.mid_horizon_lab.common import (
    ROUND_TRIP_COST_BP,
    apply_round_trip_cost,
    corr_daily,
    daily_pnl_series,
    enforce_single_position,
    oos_gate,
    score_pnls,
    time_split_by_ts,
)
from scripts.research.mid_horizon_lab.explore_uncorrelated import (
    run_donchian,
    simulate_path,
)


WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False


def test_round_trip_cost_deduction():
    assert ROUND_TRIP_COST_BP == 3.0
    assert apply_round_trip_cost(10.0) == pytest.approx(7.0)
    assert apply_round_trip_cost(1.0) == pytest.approx(-2.0)


def test_oos_gate_rejects_n_lt_30():
    sc = {
        "N": 29,
        "median_bp": 1.0,
        "leave_top3_net_bp": 10.0,
        "PF": 2.0,
    }
    assert oos_gate(sc, 0.01) is False
    sc["N"] = 30
    assert oos_gate(sc, 0.01) is True
    assert oos_gate(sc, 0.05) is False


def test_time_split_causal():
    ts = np.arange(100, dtype=np.int64) * 60_000 + 1_700_000_000_000
    is_m, oos_m, train_max, test_min = time_split_by_ts(ts)
    assert train_max < test_min
    assert is_m.sum() > 0 and oos_m.sum() > 0
    assert ts[is_m].max() <= train_max
    assert ts[oos_m].min() >= test_min


def test_no_overlapping_positions_in_simulator():
    n = 80
    close = 100.0 + np.cumsum(np.random.default_rng(0).normal(0, 0.05, size=n))
    high = close + 0.1
    low = close - 0.1
    ts = np.arange(n, dtype=np.int64) * 60_000
    # spam long signals every bar
    sig = np.ones(n, dtype=np.int8)
    allow = np.ones(n, dtype=bool)
    trades = simulate_path(
        side_signal=sig,
        close=close,
        high=high,
        low=low,
        ts=ts,
        allow_mask=allow,
        trail_bp=50.0,
        max_hold=10,
        cost_bp=3.0,
    )
    assert len(trades) >= 1
    for a, b in zip(trades, trades[1:]):
        assert a.exit_i < b.entry_i


def test_enforce_single_position_helper():
    pairs = enforce_single_position([0, 2, 5], [4, 3, 8])
    assert pairs == [(0, 4), (5, 8)]


def test_cost_applied_inside_donchian_path():
    rng = np.random.default_rng(1)
    n = 200
    close = 10_000_000.0 + np.cumsum(rng.normal(0, 2000, size=n))
    high = close + 1000
    low = close - 1000
    # manufacture a clear breakout upward
    high[50:60] = close[50:60] + 50_000
    close[60] = float(np.max(high[50:60])) + 10_000
    high[60] = close[60] + 1000
    a = {
        "ts": np.arange(n, dtype=np.int64) * 300_000,
        "open": close.copy(),
        "high": high,
        "low": low,
        "close": close,
        "volume": np.ones(n),
        "buy_vol": np.ones(n),
        "sell_vol": np.zeros(n),
        "taker_imb": np.ones(n),
    }
    trades = run_donchian(
        a,
        lookback=10,
        trail_bp=30.0,
        max_hold=20,
        flow_confirm=False,
        allow=np.ones(n, dtype=bool),
    )
    # Reconstruct gross for first trade and ensure -3bp applied
    if trades:
        t = trades[0]
        gross = t.side * ((close[t.exit_i] / close[t.entry_i]) - 1.0) * 10000.0
        assert t.pnl_bp == pytest.approx(gross - 3.0, rel=1e-9, abs=1e-6)


def test_donchian_no_future_look_in_signal_window():
    """Signal at i uses high[i-lb:i] only — not high[i]."""
    n = 40
    close = np.full(n, 100.0)
    high = np.full(n, 100.0)
    low = np.full(n, 100.0)
    # future spike at i=20 should NOT create signal at i=19
    high[20] = 200.0
    close[20] = 200.0
    a = {
        "ts": np.arange(n, dtype=np.int64) * 60_000,
        "open": close.copy(),
        "high": high,
        "low": low,
        "close": close,
        "volume": np.ones(n),
        "buy_vol": np.ones(n),
        "sell_vol": np.zeros(n),
        "taker_imb": np.ones(n),
    }
    trades = run_donchian(
        a, lookback=5, trail_bp=50.0, max_hold=5, flow_confirm=False, allow=np.ones(n, bool)
    )
    # entry cannot be before the breakout bar that exceeds prior window
    for t in trades:
        assert t.entry_i >= 20


def test_corr_daily_computation():
    a = {"2026-01-01": 1.0, "2026-01-02": 2.0, "2026-01-03": -1.0, "2026-01-04": 0.5, "2026-01-05": 1.5}
    b = {"2026-01-01": 1.1, "2026-01-02": 1.8, "2026-01-03": -0.8, "2026-01-04": 0.4, "2026-01-05": 1.2}
    r = corr_daily(a, b)
    assert r is not None and r > 0.9
    # anti-correlated
    c = {k: -v for k, v in a.items()}
    r2 = corr_daily(a, c)
    assert r2 is not None and r2 < -0.9


def test_score_pnls_l3_and_wr():
    xs = [10.0, 9.0, 8.0, -1.0, -2.0]
    sc = score_pnls(xs)
    assert sc["N"] == 5
    assert sc["WR"] == pytest.approx(0.6)
    assert sc["leave_top3_net_bp"] == pytest.approx(sum(xs) - 10 - 9 - 8)
    assert sc["L3"] == sc["leave_top3_net_bp"]


def test_daily_pnl_series_buckets():
    # two trades same JST day
    ts0 = int((1_700_000_000 - 9 * 3600) * 1000)  # approx
    series = daily_pnl_series([ts0, ts0 + 3600_000], [1.0, 2.0])
    assert len(series) >= 1
    assert math.isclose(sum(series.values()), 3.0)


def test_gap_skipping_in_simulator():
    n = 30
    close = np.full(n, 100.0)
    high = np.full(n, 101.0)
    low = np.full(n, 99.0)
    ts = np.arange(n, dtype=np.int64) * 60_000
    # Introduce a 1-hour gap between index 10 and 11
    ts[11:] += 3600_000
    allow = np.ones(n, dtype=bool)

    # Signal at i=8, max_hold=10: holding period spans across 8..18, crossing the gap at 10->11
    sig1 = np.zeros(n, dtype=np.int8)
    sig1[8] = 1
    trades1 = simulate_path(
        side_signal=sig1,
        close=close,
        high=high,
        low=low,
        ts=ts,
        allow_mask=allow,
        max_hold=10,
        max_gap_ms=120_000,
        gap_action="skip",
    )
    # Trade crossed the gap, so it should be skipped
    assert len(trades1) == 0

    # Signal at i=3, max_hold=5: holding period is 3..8, completely before the gap at 10->11
    sig2 = np.zeros(n, dtype=np.int8)
    sig2[3] = 1
    trades2 = simulate_path(
        side_signal=sig2,
        close=close,
        high=high,
        low=low,
        ts=ts,
        allow_mask=allow,
        max_hold=5,
        max_gap_ms=120_000,
        gap_action="skip",
    )
    assert len(trades2) == 1
    assert trades2[0].entry_i == 3

