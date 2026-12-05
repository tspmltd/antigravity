#!/usr/bin/env python3
"""
Liquidity Absorption Sentinel (D2 OBSERVE Sidecar)
==================================================
Monitors real-time positions for PEG2-B in shadow mode.
Enforces:
  - WIRE=NO, OBSERVE=1 (Strictly NO live order submission)
  - Pullback Shield (Divine Rebound Protection)
  - Evaporated Book Bypass (Resolves Trade #58 False Hold)
  - Early Warning Ladder (Tier 1 Fast Shock / Tier 2 Slow Bleed)

Audit Log: data/mm_research/sentinel_shadow_observe.jsonl
"""

from __future__ import annotations
import os
import sys
import time
import json
from collections import deque
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, List

BASE_DIR = "/home/azureuser/antigravity"
DATA_DIR = os.path.join(BASE_DIR, "data", "mm_research")
LOG_PATH = os.path.join(DATA_DIR, "sentinel_shadow_observe.jsonl")
JST = timezone(timedelta(hours=9))

try:
    from antigravity.quant_pipeline.quant_discord_notifier import QuantDiscordNotifier
except Exception:
    QuantDiscordNotifier = None

from antigravity.quant_pipeline.liquidity_truth_layer import LiquidityTruthLayer, LiquidityTruthVerdict


class LiquidityAbsorptionSentinel:
    """
    Real-time Liquidity Absorption Sentinel (Observer Mode)
    Evaluates orderbook microstructure absorption capacity per tick.
    """

    def __init__(
        self,
        enable_observe: bool = True,
        wire_orders: bool = False,
        fast_rcut: float = -4.5,
        fast_pen: float = 3.5,
        fast_tot_bid: float = 22.0,
        slow_rcut: float = -8.0,
        slow_sma30: float = -0.04,
        tau_bleed_req: float = 3.0,
        shield_sma10_min: float = 0.02,
        shield_sma5_min: float = 0.04,
        evap_tot_bid: float = 12.0,
        evap_bid_d1: float = 0.05,
        rebound_cushion_min: float = 21.0,
    ):
        self.enable_observe = enable_observe
        self.wire_orders = wire_orders
        assert not self.wire_orders, "CRITICAL: wire_orders MUST be False! Live execution is strictly prohibited."

        # Parameters
        self.fast_rcut = fast_rcut
        self.fast_pen = fast_pen
        self.fast_tot_bid = fast_tot_bid
        self.slow_rcut = slow_rcut
        self.slow_sma30 = slow_sma30
        self.tau_bleed_req = tau_bleed_req
        self.shield_sma10_min = shield_sma10_min
        self.shield_sma5_min = shield_sma5_min
        self.rebound_cushion_min = rebound_cushion_min

        # Liquidity Truth Layer (Rebound Survivor Shield v1)
        self.truth_layer = LiquidityTruthLayer(
            cushion_core_min=rebound_cushion_min,
            adverse_taker_max=0.20,
            penetration_max=3.0,
            sma30_min=-0.08,
            heavy_cushion_min=25.0,
            heavy_pen_max=1.0,
            evaporated_cushion_max=1.0,
        )

        # State tracking (Window: up to 120s of ticks)
        self.tick_window = deque(maxlen=240)
        self.bleed_start_ts: Optional[float] = None
        self.current_trade_id: Optional[int] = None
        self.shadow_triggered: bool = False
        self.shadow_exit_info: Optional[Dict[str, Any]] = None

        os.makedirs(DATA_DIR, exist_ok=True)

    def on_position_entry(self, trade_id: int, entry_price: float, entry_time: float, side: str = "BUY"):
        """Called when a new position is established."""
        self.current_trade_id = trade_id
        self.shadow_triggered = False
        self.shadow_exit_info = None
        self.bleed_start_ts = None
        self._log_event("SHADOW_POSITION_ENTRY", {
            "trade_id": trade_id,
            "entry_price": entry_price,
            "entry_time": entry_time,
            "side": side,
        })

    def observe_tick(
        self,
        current_time: float,
        mid_price: float,
        best_bid: float,
        best_ask: float,
        bid_depth_1: float,
        ask_depth_1: float,
        total_bid_depth: float,
        total_ask_depth: float,
        taker_volume_bid: float,
        taker_volume_ask: float,
        refill_rate: float,
        cancel_rate: float,
        entry_price: float,
        entry_time: float,
        side: str = "BUY",
    ) -> Optional[Dict[str, Any]]:
        """
        Observes a single micro tick while a position is held.
        Returns trigger dict if Sentinel would have exited, else None.
        """
        if not self.enable_observe or entry_price <= 0:
            return None

        net_drift = refill_rate - cancel_rate
        self.tick_window.append({
            "ts": current_time,
            "mid": mid_price,
            "refill": refill_rate,
            "cancel": cancel_rate,
            "net_drift": net_drift,
            "bid_d1": bid_depth_1,
            "tot_bid": total_bid_depth,
            "t_ask": taker_volume_ask,
        })

        # Bleed persistence
        if net_drift < 0.0:
            if self.bleed_start_ts is None:
                self.bleed_start_ts = current_time
            tau_bleed = current_time - self.bleed_start_ts
        else:
            self.bleed_start_ts = None
            tau_bleed = 0.0

        # Calculate Rolling Net Drift Averages
        t_5s = current_time - 5.0
        t_10s = current_time - 10.0
        t_30s = current_time - 30.0

        v5 = [x["net_drift"] for x in self.tick_window if x["ts"] >= t_5s]
        v10 = [x["net_drift"] for x in self.tick_window if x["ts"] >= t_10s]
        v30 = [x["net_drift"] for x in self.tick_window if x["ts"] >= t_30s]

        sma5 = sum(v5) / len(v5) if v5 else 0.0
        sma10 = sum(v10) / len(v10) if v10 else 0.0
        sma30 = sum(v30) / len(v30) if v30 else 0.0

        # Drawdown calculation
        r_bp = (mid_price - entry_price) / entry_price * 10000.0 if side == "BUY" else (entry_price - mid_price) / entry_price * 10000.0
        sec = current_time - entry_time
        pen = taker_volume_ask / (bid_depth_1 + 1e-5) if side == "BUY" else taker_volume_bid / (ask_depth_1 + 1e-5)

        # Liquidity Truth Layer Evaluation
        cushion_val = total_bid_depth if side == "BUY" else total_ask_depth
        taker_impact = taker_volume_ask if side == "BUY" else taker_volume_bid
        d1 = bid_depth_1 if side == "BUY" else ask_depth_1

        truth = self.truth_layer.evaluate(
            cushion_btc=cushion_val,
            adverse_taker_btc=taker_impact,
            penetration=pen,
            sma30=sma30,
            bleed_duration_sec=tau_bleed,
            mae_bp=r_bp,
            bid_depth_1=d1,
        )

        # 1. Pullback & Rebound Survivor Shield
        shield_active = (sma10 > self.shield_sma10_min) or (sma5 > self.shield_sma5_min) or truth.should_block_exit

        # 2. Evaporated Book Bypass (Trade #58 fix)
        if truth.is_evaporated:
            shield_active = False

        if shield_active:
            return None  # Liquidity is alive (survivor_core) -> HOLD!

        # 3. Ladder Triggers
        # Tier 1: Fast Shock
        cond_fast_rcut = (r_bp <= self.fast_rcut)
        cond_fast_impact = (pen >= self.fast_pen) or (taker_volume_ask >= 0.40)
        cond_fast_cushion = (total_bid_depth <= self.fast_tot_bid)
        cond_fast_drift = (sma5 <= 0.0)

        trigger_type = None
        trigger_reason = None

        if cond_fast_rcut and cond_fast_impact and cond_fast_cushion and cond_fast_drift:
            trigger_type = "TIER_1_FAST_SHOCK"
            trigger_reason = f"FastCutoff={r_bp:.1f}bp, Pen={pen:.1f}x, BidDepth={total_bid_depth:.1f}BTC"

        # Tier 2: Slow Bleed Out
        elif (r_bp <= self.slow_rcut) and (sma30 <= self.slow_sma30) and (tau_bleed >= self.tau_bleed_req):
            trigger_type = "TIER_2_SLOW_BLEED"
            trigger_reason = f"SlowCutoff={r_bp:.1f}bp, SMA30={sma30:.3f}, BleedSec={tau_bleed:.1f}s"

        # 4. Final Fail-Safe: 価格 × だが 流動性 ○ (survivor_core) なら保持！
        if trigger_type and not self.shadow_triggered:
            if truth.survivor_core:
                return None  # Rebound Survivor Shield actively defends!

            self.shadow_triggered = True
            est_pnl_bp = round(r_bp - 0.5, 2)
            self.shadow_exit_info = {
                "trade_id": self.current_trade_id,
                "shadow_exit_time": current_time,
                "shadow_hold_sec": round(sec, 1),
                "shadow_pnl_bp": est_pnl_bp,
                "trigger_type": trigger_type,
                "trigger_reason": trigger_reason,
                "r_bp": round(r_bp, 2),
                "mid_price": mid_price,
                "total_bid_depth": round(total_bid_depth, 2),
                "sma5": round(sma5, 3),
                "sma10": round(sma10, 3),
                "sma30": round(sma30, 3),
            }
            self._log_event("SHADOW_EXIT_TRIGGER", self.shadow_exit_info)
            return self.shadow_exit_info

        return None

    def on_position_exit(self, actual_trade_record: Dict[str, Any]):
        """Called when actual position exits."""
        t_id = actual_trade_record.get("trade_id")
        actual_pnl = float(actual_trade_record.get("pnl_bp", 0.0))
        actual_hold = float(actual_trade_record.get("hold_sec", 0.0))
        actual_reason = actual_trade_record.get("exit_reason", "UNKNOWN")

        comparison = {
            "trade_id": t_id,
            "actual_pnl_bp": actual_pnl,
            "actual_hold_sec": actual_hold,
            "actual_exit_reason": actual_reason,
            "sentinel_triggered": self.shadow_triggered,
        }

        if self.shadow_triggered and self.shadow_exit_info is not None:
            shadow_pnl = self.shadow_exit_info["shadow_pnl_bp"]
            shadow_hold = self.shadow_exit_info["shadow_hold_sec"]
            delta_saved = round(shadow_pnl - actual_pnl, 2)
            lead_time_saved = round(actual_hold - shadow_hold, 1)
            is_false_exit = bool(actual_pnl > 0.0)

            comparison.update({
                "shadow_pnl_bp": shadow_pnl,
                "shadow_hold_sec": shadow_hold,
                "delta_saved_bp": delta_saved,
                "lead_time_saved_sec": lead_time_saved,
                "is_false_exit": is_false_exit,
                "trigger_type": self.shadow_exit_info["trigger_type"],
                "trigger_reason": self.shadow_exit_info["trigger_reason"],
            })

            tag = "❌ FALSE_EXIT" if is_false_exit else ("✅ LOSS_SAVED" if delta_saved > 0 else "🟡 DRAW")
            print(f"[{datetime.now(JST).strftime('%H:%M:%S')}] [SENTINEL_OBSERVE] Trade #{t_id} {tag} | "
                  f"Actual={actual_pnl:+.1f}bp ({actual_hold:.0f}s) | "
                  f"Shadow={shadow_pnl:+.1f}bp ({shadow_hold:.0f}s) | "
                  f"ΔSaved={delta_saved:+.1f}bp | LeadTime={lead_time_saved:.0f}s", flush=True)
        else:
            comparison.update({
                "shadow_pnl_bp": actual_pnl,
                "shadow_hold_sec": actual_hold,
                "delta_saved_bp": 0.0,
                "lead_time_saved_sec": 0.0,
                "is_false_exit": False,
                "trigger_type": "NONE",
            })

        self._log_event("SHADOW_POSITION_COMPARISON", comparison)

        # Notify Discord if enabled
        if QuantDiscordNotifier is not None and self.enable_observe:
            try:
                notifier = QuantDiscordNotifier()
                notifier.post_sentinel_trade_event(comparison)
            except Exception as e:
                print(f"[WARN] Failed to send sentinel trade event to Discord: {e}", file=sys.stderr)

        # Reset
        self.current_trade_id = None
        self.shadow_triggered = False
        self.shadow_exit_info = None
        self.bleed_start_ts = None

    def _log_event(self, event_type: str, data: Dict[str, Any]):
        rec = {
            "source": "LiquidityAbsorptionSentinel",
            "mode": "OBSERVE_ONLY_WIRE_NO",
            "event": event_type,
            "timestamp": datetime.now(JST).isoformat(),
            "data": data,
        }
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass
