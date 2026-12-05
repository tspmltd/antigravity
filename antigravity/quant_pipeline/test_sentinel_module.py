#!/usr/bin/env python3
"""
Unit Test for LiquidityAbsorptionSentinel Module
"""

import os
import sys
import time

BASE_DIR = "/home/azureuser/antigravity"
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from antigravity.quant_pipeline.liquidity_absorption_sentinel import LiquidityAbsorptionSentinel

def test_sentinel():
    sentinel = LiquidityAbsorptionSentinel(enable_observe=True, wire_orders=False)
    now = time.time()

    # 1. Position Entry
    sentinel.on_position_entry(trade_id=999, entry_price=10_000_000.0, entry_time=now, side="BUY")
    assert sentinel.current_trade_id == 999
    print("Test 1: Position Entry Passed.")

    # 2. Healthy Pullback (SMA10 > 0.02) -> Should NOT trigger
    res = sentinel.observe_tick(
        current_time=now + 5.0,
        mid_price=9_995_000.0,  # -5.0bp
        best_bid=9_994_000.0,
        best_ask=9_996_000.0,
        bid_depth_1=1.0,
        ask_depth_1=1.0,
        total_bid_depth=30.0,
        total_ask_depth=30.0,
        taker_volume_bid=0.0,
        taker_volume_ask=0.1,
        refill_rate=0.6,
        cancel_rate=0.4,  # net_drift = +0.2 > 0
        entry_price=10_000_000.0,
        entry_time=now,
        side="BUY",
    )
    assert res is None, "Should not trigger during healthy pullback!"
    print("Test 2: Healthy Pullback Guard Passed.")

    # 3. Evaporated Book Shock (total_bid_depth = 5.0 < 12.0) -> Should Trigger Tier 1
    # Feed multiple ticks to build history
    first_trigger = None
    for i in range(1, 6):
        res = sentinel.observe_tick(
            current_time=now + 10.0 + i,
            mid_price=9_990_000.0,  # -10.0bp
            best_bid=9_989_000.0,
            best_ask=9_991_000.0,
            bid_depth_1=0.01,
            ask_depth_1=1.0,
            total_bid_depth=5.0,  # EVAPORATED!
            total_ask_depth=30.0,
            taker_volume_bid=0.0,
            taker_volume_ask=1.5,  # heavy sell
            refill_rate=0.1,
            cancel_rate=0.9,  # net_drift = -0.8
            entry_price=10_000_000.0,
            entry_time=now,
            side="BUY",
        )
        if res is not None and first_trigger is None:
            first_trigger = res

    assert first_trigger is not None, "Evaporated shock must trigger!"
    assert first_trigger["trigger_type"] == "TIER_1_FAST_SHOCK"
    print("Test 3: Evaporated Book Shock Passed.")

    # 4. Position Exit Comparison
    actual_trade = {
        "trade_id": 999,
        "entry_price": 10_000_000.0,
        "exit_price": 9_960_000.0,  # -40bp actual
        "pnl_bp": -40.0,
        "hold_sec": 1200.0,
        "exit_reason": "MAX_HOLD_TIMEOUT",
    }
    sentinel.on_position_exit(actual_trade)
    print("Test 4: Position Exit Comparison Passed.")
    print("\nALL SENTINEL TESTS PASSED!")

if __name__ == "__main__":
    test_sentinel()
