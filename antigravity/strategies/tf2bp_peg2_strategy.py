"""
TF2BP_PEG2 — PAPER TRADING TRIAL (PEG2-B: CANCEL_AND_WAIT)
===========================================================
承認ゲート: PROMOTE_TO_PAPER (2026-10-13)

構成アーキテクチャ:
  1. Signal Layer:    TF2BP State B (High Imbalance) 【Baselineと完全一致】
  2. Execution Layer: Maker Offset Entry (ratio=0.97, timeout=3.0s, CANCEL_AND_WAIT)
  3. Exit Layer:      Baseline Trail Stop (4bp) + TP (15bp) 【Baselineと完全一致】

⚠️ 【運用規則】
  - LIVE変更禁止 / 実注文禁止 / Paper Trading Only
  - AgingGuard は恒久禁止 (完全排除)
  - 3秒未約定は CANCEL_AND_WAIT (成行追っかけ禁止・安全待機)
  - 監査ログ: data/mm_research/paper_audit_peg2.jsonl
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

JST = timezone(timedelta(hours=9))
AUDIT_PATH = "/home/azureuser/antigravity/data/mm_research/paper_audit_peg2.jsonl"


class TF2BP_PEG2_Strategy:
    """TF2BP Baseline + PEG2-B (CANCEL_AND_WAIT) Paper Trading 実装。"""

    def __init__(self, parameters: Optional[Dict[str, Any]] = None):
        self.strategy_name = "TF2BP_PEG2_PAPER"
        self.version = "peg2_paper_v1_0"
        self.frozen_mode = True
        self.environment = "PAPER_TRADING_ONLY"
        self.last_user_directive = (
            "PAPER_DEPLOYMENT: TF2BP Baseline + Maker Entry (CANCEL_AND_WAIT) · Exit=BaselineExact · AgingGuard=FORBIDDEN"
        )

        self.params = {
            # Signal Layer (Baseline exact)
            "micro_mom_bp": 2.0,
            "flow_window": 5,
            "reverse_noise_max": 0.25,
            "imbalance_high_threshold": 0.20,
            # Execution Layer (Maker Offset)
            "maker_offset_ratio": 0.97,
            "maker_timeout_sec": 3.0,
            "spread_guard_max_bp": 4.5,
            "fallback_mode": "CANCEL_AND_WAIT",
            "order_size_btc": 0.001,
            # Exit Layer (Baseline exact)
            "target_bp": 15.0,
            "trail_stop_bp": 4.0,
            "trail_arm_mfe_bp": 4.0,
            "min_hold_before_trail_sec": 8.0,
            "max_hold_sec": 1200.0,
        }
        if parameters:
            self.params.update(parameters)

        self.price_history: List[float] = []
        self.flow_history: List[float] = []
        
        # 注文・ポジション状態
        self.pending_order: Optional[Dict[str, Any]] = None
        self.position_side: Optional[str] = None
        self.entry_price: float = 0.0
        self.entry_time: float = 0.0
        self.peak_price: float = 0.0
        self.peak_mfe_bp: float = 0.0
        self.peak_mae_bp: float = 0.0
        self.trail_armed: bool = False
        self._mid_path: List[Tuple[float, float]] = []

        # 執行統計 (Execution Metrics)
        self.maker_order_count: int = 0
        self.maker_fill_count: int = 0
        self.maker_timeout_count: int = 0
        self.maker_cancel_count: int = 0
        self.spread_guard_skips: int = 0

        # 成績統計 (PnL Metrics)
        self.total_trades: int = 0
        self.win_trades: int = 0
        self.loss_trades: int = 0
        self.total_pnl: float = 0.0
        self.total_pnl_bp: float = 0.0
        self.trades_history: List[Dict[str, Any]] = []

        os.makedirs(os.path.dirname(AUDIT_PATH), exist_ok=True)

    def update(
        self,
        current_time: float,
        best_bid: float,
        best_ask: float,
        taker_volume_bid: float = 0.0,
        taker_volume_ask: float = 0.0,
        imbalance: Optional[float] = None,
        cancel_rate: Optional[float] = None,
        regime: str = "noise",
    ) -> Optional[Dict[str, Any]]:
        """毎ティック評価・状態更新"""
        if best_bid <= 0 or best_ask <= 0 or best_bid >= best_ask:
            return None

        mid = (best_bid + best_ask) / 2.0
        spread_bp = (best_ask - best_bid) / mid * 10_000.0
        flow_imbalance = taker_volume_bid - taker_volume_ask

        self.price_history.append(mid)
        self.flow_history.append(flow_imbalance)
        if len(self.price_history) > 300:
            self.price_history.pop(0)
            self.flow_history.pop(0)

        # 1. 保有ポジションのエグジット判定 (Baseline Trail Stop + TP 15bp / AgingGuard完全排除)
        if self.position_side is not None:
            return self._evaluate_exit(current_time, best_bid, best_ask, mid)

        # 2. 未約定指値 (Pending Maker Order) の約定判定 & 3秒タイムアウト判定
        if self.pending_order is not None:
            return self._evaluate_pending_maker(current_time, best_bid, best_ask, mid)

        # 3. 新規エントリーシグナル判定 (State B: High Imbalance)
        return self._evaluate_signal(current_time, best_bid, best_ask, mid, spread_bp, imbalance, regime)

    def _evaluate_signal(
        self,
        current_time: float,
        best_bid: float,
        best_ask: float,
        mid: float,
        spread_bp: float,
        imbalance: Optional[float],
        regime: str,
    ) -> Optional[Dict[str, Any]]:
        # スプレッドガード
        if spread_bp > self.params["spread_guard_max_bp"]:
            self.spread_guard_skips += 1
            return None

        # State B シグナル判定: 買い優勢の High Imbalance (既定は BUY)
        imb = imbalance if imbalance is not None else 0.0
        # 10sモメンタム
        mom = 0.0
        if len(self.price_history) >= 6:
            mom = (mid - self.price_history[-6]) / self.price_history[-6] * 10_000.0

        # State B エントリー条件
        signal_side = None
        if imb >= self.params["imbalance_high_threshold"] and mom >= -0.5:
            signal_side = "BUY"

        if not signal_side:
            return None

        # Maker Offset 指値価格の算出
        ratio = self.params["maker_offset_ratio"]
        if signal_side == "BUY":
            # Best Bid の少し内側に指値を配置
            limit_price = best_bid + (mid - best_bid) * (1.0 - ratio)
        else:
            limit_price = best_ask - (best_ask - mid) * (1.0 - ratio)

        self.pending_order = {
            "side": signal_side,
            "limit_price": limit_price,
            "created_time": current_time,
            "spread_bp": spread_bp,
            "imbalance": imb,
            "regime": regime,
            "timeout_time": current_time + self.params["maker_timeout_sec"],
        }
        self.maker_order_count += 1

        self._audit_event("ORDER_POSTED", {
            "side": signal_side,
            "limit_price": limit_price,
            "mid_price": mid,
            "spread_bp": spread_bp,
            "imbalance": imb,
            "regime": regime,
        })
        return {"action": "order_posted", "side": signal_side, "price": limit_price}

    def _evaluate_pending_maker(
        self, current_time: float, best_bid: float, best_ask: float, mid: float
    ) -> Optional[Dict[str, Any]]:
        order = self.pending_order
        side = order["side"]
        px = order["limit_price"]
        delay_ms = (current_time - order["created_time"]) * 1000.0

        # 約定判定: 買い指値なら市場 Best Bid >= 指値、または取引成立
        filled = False
        if side == "BUY" and best_bid >= px:
            filled = True
        elif side == "SELL" and best_ask <= px:
            filled = True

        if filled:
            # 約定成立！
            self.position_side = side
            self.entry_price = px
            self.entry_time = current_time
            self.peak_price = px
            self.peak_mfe_bp = 0.0
            self.peak_mae_bp = 0.0
            self.trail_armed = False
            self._mid_path = [(current_time, mid)]
            self.pending_order = None
            self.maker_fill_count += 1

            self._audit_event("MAKER_FILLED", {
                "side": side,
                "fill_price": px,
                "fill_delay_ms": delay_ms,
                "spread_bp": order["spread_bp"],
            })
            return {"action": "entry", "side": side, "price": px, "delay_ms": delay_ms}

        # 3秒タイムアウト判定 -> CANCEL_AND_WAIT
        if current_time >= order["timeout_time"]:
            self.maker_timeout_count += 1
            self.maker_cancel_count += 1
            self.pending_order = None

            self._audit_event("ORDER_TIMEOUT_CANCEL", {
                "side": side,
                "limit_price": px,
                "waited_sec": current_time - order["created_time"],
                "fallback": "CANCEL_AND_WAIT",
            })
            return {"action": "order_canceled", "reason": "TIMEOUT_3S"}

        return None

    def _evaluate_exit(
        self, current_time: float, best_bid: float, best_ask: float, mid: float
    ) -> Optional[Dict[str, Any]]:
        self._mid_path.append((current_time, mid))
        hold_sec = current_time - self.entry_time
        side = self.position_side
        entry = self.entry_price

        # 含み損益 (bp)
        if side == "BUY":
            cur_pnl_bp = (mid - entry) / entry * 10_000.0
            if mid > self.peak_price:
                self.peak_price = mid
        else:
            cur_pnl_bp = (entry - mid) / entry * 10_000.0
            if mid < self.peak_price or self.peak_price == 0.0:
                self.peak_price = mid

        if cur_pnl_bp > self.peak_mfe_bp:
            self.peak_mfe_bp = cur_pnl_bp
        if cur_pnl_bp < self.peak_mae_bp:
            self.peak_mae_bp = cur_pnl_bp

        # Baseline Exit ロジック (Trail Stop + TP 15bp / AgingGuardなし)
        exit_reason = None
        exit_px = mid

        # A. Take Profit (+15.0bp)
        if cur_pnl_bp >= self.params["target_bp"]:
            exit_reason = "TAKE_PROFIT_15BP"
            exit_px = best_bid if side == "BUY" else best_ask

        # B. Trail Stop (4.0bp Arm, 4.0bp Pullback)
        if not exit_reason:
            if self.peak_mfe_bp >= self.params["trail_arm_mfe_bp"] and hold_sec >= self.params["min_hold_before_trail_sec"]:
                self.trail_armed = True

            if self.trail_armed:
                pullback_bp = self.peak_mfe_bp - cur_pnl_bp
                if pullback_bp >= self.params["trail_stop_bp"]:
                    exit_reason = "TRAIL_STOP_HIT"
                    exit_px = best_bid if side == "BUY" else best_ask

        # C. Max Hold Time (1200秒タイムアウト)
        if not exit_reason and hold_sec >= self.params["max_hold_sec"]:
            exit_reason = "MAX_HOLD_TIMEOUT"
            exit_px = best_bid if side == "BUY" else best_ask

        if exit_reason:
            realized_pnl_bp = (exit_px - entry) / entry * 10_000.0 if side == "BUY" else (entry - exit_px) / entry * 10_000.0
            realized_pnl_jpy = realized_pnl_bp / 10_000.0 * entry * self.params["order_size_btc"]

            self.total_trades += 1
            if realized_pnl_bp > 0:
                self.win_trades += 1
            else:
                self.loss_trades += 1
            self.total_pnl += realized_pnl_jpy
            self.total_pnl_bp += realized_pnl_bp

            trade_record = {
                "trade_id": self.total_trades,
                "side": side,
                "entry_price": entry,
                "exit_price": exit_px,
                "entry_time": self.entry_time,
                "exit_time": current_time,
                "hold_sec": hold_sec,
                "pnl_bp": realized_pnl_bp,
                "pnl_jpy": realized_pnl_jpy,
                "mfe_bp": self.peak_mfe_bp,
                "mae_bp": self.peak_mae_bp,
                "exit_reason": exit_reason,
            }
            self.trades_history.append(trade_record)

            self._audit_event("POSITION_EXIT", trade_record)

            # リセット
            self.position_side = None
            self.entry_price = 0.0
            self.entry_time = 0.0
            self.peak_price = 0.0
            self.peak_mfe_bp = 0.0
            self.peak_mae_bp = 0.0
            self.trail_armed = False
            self._mid_path = []

            return {"action": "exit", "reason": exit_reason, "pnl_bp": realized_pnl_bp}

        return None

    def _audit_event(self, event_type: str, data: Dict[str, Any]):
        rec = {
            "strategy": self.strategy_name,
            "version": self.version,
            "event": event_type,
            "timestamp": datetime.now(JST).isoformat(),
            "data": data,
        }
        try:
            with open(AUDIT_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def get_stats(self) -> Dict[str, Any]:
        fill_rate = (self.maker_fill_count / self.maker_order_count * 100.0) if self.maker_order_count else 0.0
        win_rate = (self.win_trades / self.total_trades * 100.0) if self.total_trades else 0.0
        return {
            "strategy": self.strategy_name,
            "total_trades": self.total_trades,
            "win_trades": self.win_trades,
            "loss_trades": self.loss_trades,
            "win_rate_pct": round(win_rate, 2),
            "total_pnl_bp": round(self.total_pnl_bp, 2),
            "total_pnl_jpy": round(self.total_pnl, 2),
            "maker_order_count": self.maker_order_count,
            "maker_fill_count": self.maker_fill_count,
            "maker_timeout_count": self.maker_timeout_count,
            "maker_cancel_count": self.maker_cancel_count,
            "maker_fill_rate_pct": round(fill_rate, 2),
            "position": self.position_side or "NONE",
        }
