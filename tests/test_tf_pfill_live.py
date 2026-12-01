# -*- coding: utf-8 -*-
"""Mock-API unit tests for TF LIVE OMS + gates (no real orders)."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pytest

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.live.tf_pfill_live import PFILL_THETA, REPEG_COOLDOWN_S, SIZE_BTC
from scripts.live.tf_pfill_live import discord_notify as discord_notify
from scripts.live.tf_pfill_live.gates import (
    CONFIRM_TOKEN,
    LIVE_CORE_STRATEGIES,
    LIVE_OPTIONAL_RSI,
    enabled_strategies,
    refuse_real_wire,
    rsi_enabled,
)
from scripts.live.tf_pfill_live.live_engine import TfLiveEngine
from scripts.live.tf_pfill_live.oms import TfLiveOms
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.pfill import should_exit_pfill_repeg


class MockBitFlyer:
    """In-memory venue: positions + ACTIVE child orders."""

    def __init__(self) -> None:
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.positions: List[Dict[str, Any]] = []
        self.sent: List[Dict[str, Any]] = []
        self.canceled: List[str] = []
        self.cancel_all_calls = 0
        self._seq = 0
        self.fail_next_send = False
        self.unknown_next_send = False

    def send_order(
        self,
        product_code: str = "FX_BTC_JPY",
        side: str = "BUY",
        size: float = 0.001,
        order_type: str = "LIMIT",
        price: Optional[float] = None,
    ) -> Dict[str, Any]:
        if self.unknown_next_send:
            self.unknown_next_send = False

            class OrderSubmitUnknownError(RuntimeError):
                pass

            raise OrderSubmitUnknownError("simulated_unknown")
        if self.fail_next_send:
            self.fail_next_send = False
            raise RuntimeError("simulated_reject")
        self._seq += 1
        oid = f"MOCK-{self._seq}"
        body = {
            "product_code": product_code,
            "side": side.upper(),
            "size": float(size),
            "child_order_type": order_type.upper(),
            "price": price,
        }
        self.sent.append(dict(body, child_order_acceptance_id=oid))
        if order_type.upper() == "MARKET":
            # immediate fill → update position, no resting order
            self._apply_fill(side.upper(), float(size), float(price or 0.0))
            return {"status": "SUBMITTED", "child_order_acceptance_id": oid}
        self.orders[oid] = {
            "child_order_acceptance_id": oid,
            "side": side.upper(),
            "size": float(size),
            "price": float(price or 0),
            "child_order_state": "ACTIVE",
            "product_code": product_code,
        }
        return {"status": "SUBMITTED", "child_order_acceptance_id": oid}

    def _apply_fill(self, side: str, size: float, price: float) -> None:
        signed = size if side == "BUY" else -size
        cur = 0.0
        for p in self.positions:
            cur += float(p["size"]) * (1 if p["side"] == "BUY" else -1)
        new_net = cur + signed
        if abs(new_net) < 5e-7:
            self.positions = []
        else:
            pos_side = "BUY" if new_net > 0 else "SELL"
            self.positions = [
                {
                    "side": pos_side,
                    "size": abs(new_net),
                    "price": price if price > 0 else 10_000_000.0,
                }
            ]

    def fill_order(self, acceptance_id: str, fill_px: Optional[float] = None) -> None:
        o = self.orders.pop(acceptance_id)
        self._apply_fill(o["side"], float(o["size"]), float(fill_px or o["price"]))

    def cancel_child_order(
        self,
        product_code: str = "FX_BTC_JPY",
        child_order_acceptance_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        assert child_order_acceptance_id
        self.canceled.append(child_order_acceptance_id)
        self.orders.pop(child_order_acceptance_id, None)
        return {"status": "CANCEL_SUBMITTED"}

    def cancel_all_child_orders(self, product_code: str = "FX_BTC_JPY") -> Dict[str, Any]:
        self.cancel_all_calls += 1
        self.canceled.extend(list(self.orders.keys()))
        self.orders.clear()
        return {"status": "CANCEL_ALL_SUBMITTED"}

    def get_positions(self, product_code: str = "FX_BTC_JPY") -> List[Dict[str, Any]]:
        return list(self.positions)

    def get_child_orders(
        self,
        product_code: str = "FX_BTC_JPY",
        child_order_state: str = "ACTIVE",
        child_order_acceptance_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        rows = list(self.orders.values())
        if child_order_acceptance_id:
            rows = [r for r in rows if r["child_order_acceptance_id"] == child_order_acceptance_id]
        return rows


def test_pfill_constants():
    assert PFILL_THETA == 0.50
    assert REPEG_COOLDOWN_S == 2.5
    assert SIZE_BTC == 0.001


def test_gates_refuse_when_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    flag = tmp_path / "GO_TF_LIVE.flag"
    flag.write_text("status=STOPPED\nwire=NO\nenable_rsi=0\n", encoding="utf-8")
    monkeypatch.delenv("ENABLE_REAL_TRADING", raising=False)
    monkeypatch.delenv("CONFIRM_GO", raising=False)
    assert refuse_real_wire(confirm_go=CONFIRM_TOKEN, path=flag) is not None
    assert enabled_strategies(flag) == list(LIVE_CORE_STRATEGIES)
    assert not rsi_enabled(flag)


def test_rsi_toggle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    flag = tmp_path / "GO_TF_LIVE.flag"
    flag.write_text("status=STOPPED\nwire=NO\nenable_rsi=1\n", encoding="utf-8")
    monkeypatch.delenv("TF_LIVE_ENABLE_RSI", raising=False)
    ids = enabled_strategies(flag)
    assert LIVE_OPTIONAL_RSI in ids
    assert set(LIVE_CORE_STRATEGIES).issubset(ids)


def test_double_order_prevention():
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    oms.reconcile()
    a = oms.post_limit("BUY", 10_000_000, role="entry")
    assert a is not None
    b = oms.post_limit("BUY", 10_000_001, role="entry")
    assert b is None
    assert oms.blocked_posts >= 1
    assert len(mock.orders) == 1


def test_lot_cap_blocks_oversize():
    mock = MockBitFlyer()
    with pytest.raises(ValueError):
        TfLiveOms(mock, size_btc=0.01, wire_armed=True)


def test_cancel_confirm_repeg_only_on_price_change():
    mock = MockBitFlyer()
    clock = {"t": 1000.0}

    def _sleep(s: float) -> None:
        clock["t"] += s

    oms = TfLiveOms(
        mock,
        wire_armed=True,
        sleep_fn=_sleep,
        time_fn=lambda: clock["t"],
    )
    # seed long position
    mock.positions = [{"side": "BUY", "size": 0.001, "price": 10_000_000}]
    oms.reconcile()
    first = oms.repeg_exit_if_price_changed(exit_side="SELL", new_price=10_000_100)
    assert first is not None
    assert first.price == 10_000_100
    n_sent = len(mock.sent)
    # same price → no cancel/resend
    same = oms.repeg_exit_if_price_changed(exit_side="SELL", new_price=10_000_100)
    assert same is first
    assert len(mock.sent) == n_sent
    # price change → cancel → confirm → resend
    second = oms.repeg_exit_if_price_changed(exit_side="SELL", new_price=10_000_200)
    assert second is not None
    assert second.price == 10_000_200
    assert first.acceptance_id in mock.canceled
    assert oms.n_exit_repeg >= 2
    assert len(mock.orders) == 1


def test_cancel_all_on_shutdown():
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    oms.reconcile()
    oms.post_limit("BUY", 9_999_000, role="entry")
    assert len(mock.orders) == 1
    res = oms.cancel_all()
    assert res["status"] == "CANCEL_ALL_SUBMITTED"
    assert mock.cancel_all_calls == 1
    assert len(mock.orders) == 0
    assert oms.working is None


def test_wire_disarmed_blocks_posts():
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=False, sleep_fn=lambda _s: None)
    oms.reconcile()
    assert oms.post_limit("BUY", 10_000_000, role="entry") is None
    assert len(mock.sent) == 0


def test_engine_exit_repeg_event():
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    eng = TfLiveEngine(
        oms=oms,
        strategy_ids=["TF_OVERHEAT_STALL_900", "TF_BB_REENTRY_900"],
    )
    # seed position in profit → want_maker_exit
    mock.positions = [{"side": "BUY", "size": 0.001, "price": 10_000_000}]
    n = 40
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = np.full(n, 10_000_000.0) + np.linspace(0, 3000, n)  # +30bp
    chunk = TapeChunk(
        wall_ms=wall,
        mid=mid,
        bb=mid - 50,
        ba=mid + 50,
        bb_sz=np.full(n, 0.001),
        ba_sz=np.full(n, 0.001),
        spread_bp=np.full(n, 1.0),
        micro_skew_bp=np.zeros(n),
        bid_depth5=np.full(n, 0.5),
        ask_depth5=np.full(n, 0.5),
        print_buy_qty=np.full(n, 0.01),
        print_sell_qty=np.zeros(n),  # low opp vel for SELL exit → low p_fill
        print_buy_n=np.ones(n),
        print_sell_n=np.zeros(n),
        path="test",
        n=n,
    )
    feats = {
        "overheat_stall_rev": np.zeros(n),
        "bollinger_band_reentry": np.zeros(n),
    }
    eng.pos = eng.pos  # noqa — ensure attribute
    from scripts.live.tf_pfill_live.live_engine import LivePos

    eng.pos = LivePos(
        strategy_id="TF_OVERHEAT_STALL_900",
        side="BUY",
        entry_px=10_000_000.0,
        entry_t=float(wall[0]) / 1000.0,
        want_maker_exit=True,
    )
    # force re-peg eligible
    eng.states["TF_OVERHEAT_STALL_900"].last_exit_repeg_t = -1e18
    events = eng.step_latest(chunk, feats)
    kinds = [e["event"] for e in events]
    assert any(k in ("EXIT_PFILL_REPEG", "EXIT_QUOTE") for k in kinds)
    assert should_exit_pfill_repeg(0.1, now=100.0, last_repeg_t=-1e18)


def test_sl_triggers_market_close():
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    eng = TfLiveEngine(oms=oms, strategy_ids=["TF_BB_REENTRY_900"])
    from scripts.live.tf_pfill_live.live_engine import LivePos

    n = 10
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    # deep adverse move for BUY
    mid = np.full(n, 10_000_000.0 * (1.0 - 50 / 1e4))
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
    mock.positions = [{"side": "BUY", "size": 0.001, "price": 10_000_000.0}]
    eng.pos = LivePos(
        strategy_id="TF_BB_REENTRY_900",
        side="BUY",
        entry_px=10_000_000.0,
        entry_t=float(wall[0]) / 1000.0,
    )
    feats = {"bollinger_band_reentry": np.zeros(n), "overheat_stall_rev": np.zeros(n)}
    events = eng.step_latest(chunk, feats)
    assert any(e["event"] == "SL_FORCE_CROSS" for e in events)
    assert any(s.get("child_order_type") == "MARKET" for s in mock.sent)


def test_entry_side_zero_repeg_counter_until_exit():
    """entry path must not increment n_exit_repeg."""
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    eng = TfLiveEngine(oms=oms, strategy_ids=["TF_OVERHEAT_STALL_900"])
    n = 20
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = np.full(n, 10_000_000.0)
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
    feats = {
        "overheat_stall_rev": np.zeros(n),
        "bollinger_band_reentry": np.zeros(n),
    }
    feats["overheat_stall_rev"][-1] = 1.0
    eng.step_latest(chunk, feats)
    assert oms.n_exit_repeg == 0
    assert eng.states["TF_OVERHEAT_STALL_900"].n_exit_repeg == 0


def test_bb_entry_fill_adopts_bb_not_overheat():
    """BB ENTRY_QUOTE fill must VENUE_ADOPT as TF_BB_REENTRY_900 (not list[0])."""
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    eng = TfLiveEngine(
        oms=oms,
        strategy_ids=["TF_OVERHEAT_STALL_900", "TF_BB_REENTRY_900"],
    )
    n = 5
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = np.full(n, 10_000_000.0)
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
    feats = {
        "overheat_stall_rev": np.zeros(n),
        "bollinger_band_reentry": np.zeros(n),
    }
    feats["bollinger_band_reentry"][-1] = 1.0  # only BB signals
    events = eng.step_latest(chunk, feats)
    assert any(e.get("event") == "ENTRY_QUOTE" and e.get("strategy_id") == "TF_BB_REENTRY_900" for e in events)
    assert oms.working is not None
    assert oms.working.strategy_id == "TF_BB_REENTRY_900"
    assert oms.pending_strategy_id == "TF_BB_REENTRY_900"
    # fill entry → ACTIVE gone, position appears → next cycle adopts BB
    mock.fill_order(oms.working.acceptance_id, fill_px=float(mid[-1] - 50))
    events2 = eng.step_latest(chunk, feats)
    assert any(e.get("event") == "VENUE_ADOPT" and e.get("strategy_id") == "TF_BB_REENTRY_900" for e in events2)
    assert eng.pos is not None
    assert eng.pos.strategy_id == "TF_BB_REENTRY_900"


def test_exit_repeg_increments_when_pfill_low_and_price_changes():
    """P_fill<0.50 + BBO move → EXIT_PFILL_REPEG and n_exit_repeg += 1."""
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    eng = TfLiveEngine(
        oms=oms,
        strategy_ids=["TF_OVERHEAT_STALL_900", "TF_BB_REENTRY_900"],
    )
    from scripts.live.tf_pfill_live.live_engine import LivePos

    n = 30
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = np.full(n, 10_000_000.0) + 3000.0  # already in TP
    # stale ask far above ba so ticks_off decays P_fill; then BBO moves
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
        print_buy_qty=np.zeros(n),  # no opp vel for SELL → p_at=0 → p_fill=0
        print_sell_qty=np.zeros(n),
        print_buy_n=np.zeros(n),
        print_sell_n=np.zeros(n),
        path="test",
        n=n,
    )
    mock.positions = [{"side": "BUY", "size": 0.001, "price": 10_000_000.0}]
    eng.pos = LivePos(
        strategy_id="TF_BB_REENTRY_900",
        side="BUY",
        entry_px=10_000_000.0,
        entry_t=float(wall[0]) / 1000.0,
        want_maker_exit=True,
    )
    eng.states["TF_BB_REENTRY_900"].last_exit_repeg_t = -1e18
    feats = {"overheat_stall_rev": np.zeros(n), "bollinger_band_reentry": np.zeros(n)}
    # first cycle: EXIT_QUOTE at BBO
    ev1 = eng.step_latest(chunk, feats)
    assert any(e["event"] == "EXIT_QUOTE" for e in ev1)
    assert eng.n_exit_quote_total == 1
    assert eng.states["TF_BB_REENTRY_900"].n_exit_repeg == 0
    assert oms.working is not None
    old_px = oms.working.price
    # move BBO so resting quote is off-BBO and price_changed
    mid2 = mid + 200.0
    chunk2 = TapeChunk(
        wall_ms=wall,
        mid=mid2,
        bb=mid2 - 50,
        ba=mid2 + 50,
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
    eng.states["TF_BB_REENTRY_900"].last_exit_repeg_t = -1e18
    ev2 = eng.step_latest(chunk2, feats)
    assert any(e["event"] == "EXIT_PFILL_REPEG" for e in ev2)
    assert eng.states["TF_BB_REENTRY_900"].n_exit_repeg >= 1
    assert eng.n_exit_repeg_total >= 1
    assert oms.n_exit_repeg >= 1
    hb = eng.heartbeat_blob()
    assert hb["oms"]["n_exit_quote"] >= 1
    assert hb["oms"]["n_exit_pfill_repeg"] >= 1
    assert oms.working is not None
    assert int(oms.working.price) != int(old_px) or oms.working.price == float(mid2[-1] + 50)


def _flat_chunk(n: int, t0_ms: int, dt_ms: int = 200) -> TapeChunk:
    wall = t0_ms + (np.arange(n) * dt_ms).astype(np.int64)
    mid = np.full(n, 10_000_000.0)
    return TapeChunk(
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


def test_mid_chunk_impulse_caught_on_second_cycle():
    """Single-bar (~0.2s) impulse between tips must yield ENTRY_QUOTE after catch-up."""
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    eng = TfLiveEngine(
        oms=oms,
        strategy_ids=["TF_OVERHEAT_STALL_900", "TF_BB_REENTRY_900"],
    )
    t0 = 1_700_000_000_000
    chunk1 = _flat_chunk(10, t0)
    feats1 = {
        "overheat_stall_rev": np.zeros(10),
        "bollinger_band_reentry": np.zeros(10),
    }
    # Cold start: tip-only ingest, no history fire
    ev1 = eng.step_latest(chunk1, feats1)
    assert not any(e.get("event") == "ENTRY_QUOTE" for e in ev1)
    assert eng.last_wall_ms == int(chunk1.wall_ms[-1])
    assert eng.states["TF_BB_REENTRY_900"].n_signals == 0

    # Extend with mid impulse then tip=0 (simulates slow cycle skipping the tip)
    n2 = 20
    chunk2 = _flat_chunk(n2, t0)
    feats2 = {
        "overheat_stall_rev": np.zeros(n2),
        "bollinger_band_reentry": np.zeros(n2),
    }
    impulse_i = 14  # not tip; tip_life ~0.2s bar
    assert impulse_i < n2 - 1
    feats2["bollinger_band_reentry"][impulse_i] = 1.0
    ev2 = eng.step_latest(chunk2, feats2)
    assert eng.states["TF_BB_REENTRY_900"].n_signals == 1
    assert any(
        e.get("event") == "ENTRY_QUOTE" and e.get("strategy_id") == "TF_BB_REENTRY_900"
        for e in ev2
    )
    assert oms.working is not None
    assert oms.working.side == "BUY"


def test_cold_start_does_not_fire_historical_impulse():
    """First cycle must ignore ring history impulses; only tip may arm."""
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    eng = TfLiveEngine(
        oms=oms,
        strategy_ids=["TF_OVERHEAT_STALL_900", "TF_BB_REENTRY_900"],
    )
    n = 50
    chunk = _flat_chunk(n, 1_700_000_000_000)
    feats = {
        "overheat_stall_rev": np.zeros(n),
        "bollinger_band_reentry": np.zeros(n),
    }
    feats["bollinger_band_reentry"][10] = 1.0  # deep in history
    feats["overheat_stall_rev"][20] = 1.0
    # tip stays 0
    ev = eng.step_latest(chunk, feats)
    assert not any(e.get("event") == "ENTRY_QUOTE" for e in ev)
    assert eng.states["TF_BB_REENTRY_900"].n_signals == 0
    assert eng.states["TF_OVERHEAT_STALL_900"].n_signals == 0
    assert eng.last_wall_ms == int(chunk.wall_ms[-1])
    hb = eng.heartbeat_blob()
    assert hb["n_rows"] == n
    assert hb["tip_wall_ms"] == eng.tip_wall_ms
    assert hb["last_wall_ms"] == eng.last_wall_ms


def test_known_160521_bb_and_160900_overheat_replay():
    """Replay known 2026-11-28 16:05:21 BB and 16:09:00 OVERHEAT single-bar pulses."""
    from datetime import datetime, timezone, timedelta

    JST = timezone(timedelta(hours=9))
    bb_ms = int(datetime(2026, 11, 28, 16, 5, 21, 136000, tzinfo=JST).timestamp() * 1000)
    oh_ms = int(datetime(2026, 11, 28, 16, 9, 0, 154000, tzinfo=JST).timestamp() * 1000)

    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    eng = TfLiveEngine(
        oms=oms,
        strategy_ids=["TF_OVERHEAT_STALL_900", "TF_BB_REENTRY_900"],
    )

    # Warm cursor just before BB pulse (cold tip has no signal)
    pre_n = 5
    pre_t0 = bb_ms - pre_n * 200
    chunk0 = _flat_chunk(pre_n, pre_t0)
    feats0 = {
        "overheat_stall_rev": np.zeros(pre_n),
        "bollinger_band_reentry": np.zeros(pre_n),
    }
    eng.step_latest(chunk0, feats0)
    assert eng.states["TF_BB_REENTRY_900"].n_signals == 0

    # Catch-up chunk spanning BB pulse (mid) with tip after pulse at 0
    # Build absolute wall times around bb_ms
    walls = np.array(
        [bb_ms - 400, bb_ms - 200, bb_ms, bb_ms + 200, bb_ms + 400],
        dtype=np.int64,
    )
    n = len(walls)
    mid = np.full(n, 9_505_000.0)
    chunk_bb = TapeChunk(
        wall_ms=walls,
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
        path="replay_bb",
        n=n,
    )
    feats_bb = {
        "overheat_stall_rev": np.zeros(n),
        "bollinger_band_reentry": np.zeros(n),
    }
    feats_bb["bollinger_band_reentry"][2] = 1.0  # exactly bb_ms bar
    ev_bb = eng.step_latest(chunk_bb, feats_bb)
    assert eng.states["TF_BB_REENTRY_900"].n_signals == 1
    assert any(
        e.get("event") == "ENTRY_QUOTE" and e.get("strategy_id") == "TF_BB_REENTRY_900"
        for e in ev_bb
    )
    # Clear working so OH can be tested independently
    assert oms.working is not None
    mock.cancel_child_order(child_order_acceptance_id=oms.working.acceptance_id)
    oms.working = None
    oms.pending_strategy_id = None
    eng.states["TF_BB_REENTRY_900"].last_sig_side = None

    # Advance cursor past BB; then ingest OH pulse
    walls_oh = np.array(
        [oh_ms - 400, oh_ms - 200, oh_ms, oh_ms + 200, oh_ms + 400],
        dtype=np.int64,
    )
    n_oh = len(walls_oh)
    mid_oh = np.full(n_oh, 9_461_000.0)
    chunk_oh = TapeChunk(
        wall_ms=walls_oh,
        mid=mid_oh,
        bb=mid_oh - 50,
        ba=mid_oh + 50,
        bb_sz=np.full(n_oh, 0.001),
        ba_sz=np.full(n_oh, 0.001),
        spread_bp=np.full(n_oh, 1.0),
        micro_skew_bp=np.zeros(n_oh),
        bid_depth5=np.full(n_oh, 0.001),
        ask_depth5=np.full(n_oh, 0.001),
        print_buy_qty=np.zeros(n_oh),
        print_sell_qty=np.zeros(n_oh),
        print_buy_n=np.zeros(n_oh),
        print_sell_n=np.zeros(n_oh),
        path="replay_oh",
        n=n_oh,
    )
    feats_oh = {
        "overheat_stall_rev": np.zeros(n_oh),
        "bollinger_band_reentry": np.zeros(n_oh),
    }
    feats_oh["overheat_stall_rev"][2] = 1.0
    ev_oh = eng.step_latest(chunk_oh, feats_oh)
    assert eng.states["TF_OVERHEAT_STALL_900"].n_signals == 1
    assert any(
        e.get("event") == "ENTRY_QUOTE" and e.get("strategy_id") == "TF_OVERHEAT_STALL_900"
        for e in ev_oh
    )


def test_discord_payload_formatters():
    entry = discord_notify.format_entry_message(
        strategy_id="TF_BB_REENTRY_900",
        side="BUY",
        entry_px=9_500_000.0,
        collateral_jpy=123456.0,
    )
    assert "TF_BB_REENTRY_900" in entry
    assert "BUY" in entry
    assert "9,500,000" in entry
    exit_msg = discord_notify.format_exit_message(
        strategy_id="TF_OVERHEAT_STALL_900",
        side="SELL",
        entry_px=9_500_000.0,
        exit_px=9_490_000.0,
        pnl_bp=10.5,
        exit_kind="SL_FORCE_CROSS",
        exit_repeg=2,
        collateral_jpy=120000.0,
    )
    assert "SL" in exit_msg
    assert "exit_repeg=`2`" in exit_msg
    assert "+10.50 bp" in exit_msg
    boot = discord_notify.format_boot_message(
        strategies=["TF_BB_REENTRY_900"],
        wire="YES",
        live="ON",
        size_btc=0.001,
        collateral_jpy=1.0,
    )
    assert "TF LIVE boot" in boot
    trades = [
        {
            "ts": 100.0,
            "strategy_id": "TF_BB_REENTRY_900",
            "pnl_bp": 5.0,
            "exit_kind": "TP_MAKER",
            "exit_repeg": 1,
        },
        {
            "ts": 200.0,
            "strategy_id": "TF_BB_REENTRY_900",
            "pnl_bp": -3.0,
            "exit_kind": "SL_FORCE_CROSS",
            "exit_repeg": 0,
        },
    ]
    summ = discord_notify.summarize_trades(
        trades, strategy_ids=["TF_BB_REENTRY_900", "TF_OVERHEAT_STALL_900"]
    )
    assert summ["by_strategy"]["TF_BB_REENTRY_900"]["N"] == 2
    assert summ["exit_kinds"]["TP_MAKER"] == 1
    assert summ["exit_kinds"]["SL"] == 1


def test_discord_post_exception_does_not_break_engine(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DISABLE_DISCORD_NOTIFY", raising=False)

    def _boom(*_a, **_k):
        raise RuntimeError("discord_down")

    monkeypatch.setattr(discord_notify, "post_discord", _boom)
    monkeypatch.setattr(discord_notify, "notify_exit", _boom)
    monkeypatch.setattr(discord_notify, "notify_entry", _boom)

    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    eng = TfLiveEngine(oms=oms, strategy_ids=["TF_BB_REENTRY_900"])
    from scripts.live.tf_pfill_live.live_engine import LivePos

    n = 10
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = np.full(n, 10_000_000.0 * (1.0 - 50 / 1e4))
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
    mock.positions = [{"side": "BUY", "size": 0.001, "price": 10_000_000.0}]
    eng.pos = LivePos(
        strategy_id="TF_BB_REENTRY_900",
        side="BUY",
        entry_px=10_000_000.0,
        entry_t=float(wall[0]) / 1000.0,
    )
    feats = {"bollinger_band_reentry": np.zeros(n), "overheat_stall_rev": np.zeros(n)}
    events = eng.step_latest(chunk, feats)
    assert any(e["event"] == "SL_FORCE_CROSS" for e in events)
    assert eng.pos is None


def test_discord_disable_skips_network(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DISABLE_DISCORD_NOTIFY", "1")
    called = {"n": 0}

    def _should_not(*_a, **_k):
        called["n"] += 1
        raise AssertionError("network should not be used")

    monkeypatch.setattr(discord_notify.urllib.request, "urlopen", _should_not)
    assert discord_notify.post_discord("x", blocking=True) == 0
    assert called["n"] == 0


def test_discord_blocking_post_uses_payload(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DISABLE_DISCORD_NOTIFY", raising=False)
    captured: Dict[str, Any] = {}

    class _Resp:
        status = 204

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return b""

    def _urlopen(req, timeout=0):  # noqa: ANN001
        captured["url"] = req.full_url
        captured["body"] = req.data
        captured["timeout"] = timeout
        return _Resp()

    monkeypatch.setattr(discord_notify.urllib.request, "urlopen", _urlopen)
    status = discord_notify.post_discord(
        discord_notify.format_boot_message(
            strategies=["TF_BB_REENTRY_900"],
            wire="YES",
            live="ON",
            size_btc=0.001,
            collateral_jpy=None,
        ),
        blocking=True,
        timeout_s=3.0,
    )
    assert status == 204
    assert "discord.com/api/webhooks/" in captured["url"]
    assert b"TF LIVE boot" in captured["body"]
    assert captured["timeout"] == 3.0


def test_ops_guards_feed_stale_hysteresis_and_maint():
    from datetime import datetime

    from scripts.live.tf_pfill_live.ops_guards import (
        current_code_tag,
        eval_ops_pause,
        in_bitflyer_maint_window,
    )

    tag = current_code_tag()
    assert tag.startswith("tf_ops_v1+")
    now = 1_700_000_100.0
    tip_fresh = int((now - 1.0) * 1000)
    tip_stale = int((now - 12.0) * 1000)
    tip_recover = int((now - 3.0) * 1000)

    st, meta = eval_ops_pause(tip_wall_ms=tip_fresh, prev_state="OK", now_ts=now)
    assert st == "OK"
    assert meta["tape_lag_s"] == 1.0

    st, _ = eval_ops_pause(tip_wall_ms=tip_stale, prev_state="OK", now_ts=now)
    assert st == "FEED_STALE"

    # hysteresis: still stale at 6s lag while prev=FEED_STALE
    tip_mid = int((now - 6.0) * 1000)
    st, _ = eval_ops_pause(tip_wall_ms=tip_mid, prev_state="FEED_STALE", now_ts=now)
    assert st == "FEED_STALE"

    st, _ = eval_ops_pause(tip_wall_ms=tip_recover, prev_state="FEED_STALE", now_ts=now)
    assert st == "OK"

    maint_dt = datetime(2026, 12, 2, 4, 0, tzinfo=discord_notify.JST)
    assert in_bitflyer_maint_window(maint_dt) is True
    st, meta = eval_ops_pause(
        tip_wall_ms=tip_fresh,
        prev_state="OK",
        now_ts=maint_dt.timestamp(),
        now_dt=maint_dt,
    )
    assert st == "MAINT"
    assert meta["maint"] is True


def test_ops_pause_blocks_entry_and_cancels_working():
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    eng = TfLiveEngine(oms=oms, strategy_ids=["TF_BB_REENTRY_900"])
    posted = oms.post_limit("BUY", 10_000_000, role="entry", strategy_id="TF_BB_REENTRY_900")
    assert posted is not None
    assert oms.working is not None

    evs = eng.set_ops_pause("FEED_STALE")
    assert eng.entries_paused is True
    assert eng.ops_state == "FEED_STALE"
    assert oms.working is None
    assert any(e.get("event") == "ENTRY_CANCEL_OPS" for e in evs)
    assert any(e.get("event") == "OPS_STATE" for e in evs)
    assert all("code_tag" in e for e in evs)

    # second call while paused: no duplicate OPS_STATE
    evs2 = eng.set_ops_pause("FEED_STALE")
    assert evs2 == []

    eng.set_ops_pause("OK")
    assert eng.entries_paused is False
    assert eng.ops_state == "OK"


def test_entries_paused_skips_entry_quote():
    mock = MockBitFlyer()
    oms = TfLiveOms(mock, wire_armed=True, sleep_fn=lambda _s: None)
    eng = TfLiveEngine(oms=oms, strategy_ids=["TF_BB_REENTRY_900"])
    eng.entries_paused = True
    eng.ops_state = "MAINT"
    n = 40
    t0 = 1_700_000_000_000
    wall = t0 + (np.arange(n) * 200).astype(np.int64)
    mid = np.full(n, 10_000_000.0)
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
    feat[-1] = 1.0
    events = eng.step_latest(chunk, {"bollinger_band_reentry": feat})
    assert not any(e.get("event") == "ENTRY_QUOTE" for e in events)
    assert oms.working is None


def test_summarize_trades_by_code_tag_and_ops_message():
    trades = [
        {"ts": 100.0, "strategy_id": "TF_BB_REENTRY_900", "pnl_bp": 2.0, "exit_kind": "TP", "exit_repeg": 0, "code_tag": "tf_ops_v1+aaa"},
        {"ts": 101.0, "strategy_id": "TF_BB_REENTRY_900", "pnl_bp": -1.0, "exit_kind": "SL", "exit_repeg": 1, "code_tag": "tf_ops_v1+bbb"},
        {"ts": 102.0, "strategy_id": "TF_OVERHEAT_STALL_900", "pnl_bp": 3.0, "exit_kind": "TP", "exit_repeg": 0, "code_tag": "tf_ops_v1+aaa"},
    ]
    summ = discord_notify.summarize_trades(
        trades, strategy_ids=["TF_BB_REENTRY_900", "TF_OVERHEAT_STALL_900"]
    )
    assert summ["by_code_tag"]["tf_ops_v1+aaa"]["N"] == 2
    assert summ["by_code_tag"]["tf_ops_v1+bbb"]["N"] == 1
    msg = discord_notify.format_ops_state_message(
        prev="OK",
        state="FEED_STALE",
        meta={"tape_lag_s": 12.5, "code_tag": "tf_ops_v1+test"},
    )
    assert "FEED_STALE" in msg
    assert "PAUSED" in msg
    assert discord_notify.notify_ops_state(prev="OK", state="MAINT", meta={}) == 0
