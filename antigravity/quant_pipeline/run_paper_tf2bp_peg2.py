#!/usr/bin/env python3
"""
TF2BP_PEG2 Paper Trading Runner
================================
TF2BP Baseline + PEG2-B (Maker Offset Entry, CANCEL_AND_WAIT, Baseline Exit)
実市場の板情報（shared_feeder / WebSocket）に基づく完全な仮想売買デーモン。

⚠️ 【運用規則】
  - LIVE変更禁止 / 実注文禁止 (Paper Trading Only)
  - 監査ログ: data/mm_research/paper_audit_peg2.jsonl
  - 状態ファイル: data/paper_tf2bp_peg2_state.json
  - ログ: logs/paper_tf2bp_peg2.log
"""

from __future__ import annotations
import os
import sys
import time
import json
import signal
import argparse
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional

BASE_DIR = "/home/azureuser/antigravity"
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from antigravity.quant_pipeline.event_bus import EventBus
from antigravity.quant_pipeline.parquet_logger import ParquetBatchLogger
from antigravity.quant_pipeline.ingestion import MarketDataIngestion
from antigravity.quant_pipeline.feeder_board_source import FeederBoardSource
from antigravity.strategies.tf2bp_peg2_strategy import TF2BP_PEG2_Strategy
from antigravity.quant_pipeline.liquidity_absorption_sentinel import LiquidityAbsorptionSentinel

JST = timezone(timedelta(hours=9))
STATE_PATH = os.path.join(BASE_DIR, "data", "paper_tf2bp_peg2_state.json")
LOG_PATH = os.path.join(BASE_DIR, "logs", "paper_tf2bp_peg2.log")
PID_PATH = os.path.join(BASE_DIR, "data", "paper_tf2bp_peg2.pid")


class PaperRunnerPEG2:
    def __init__(self, symbol: str = "FX_BTC_JPY", poll_interval_sec: float = 1.0):
        self.symbol = symbol
        self.poll_interval_sec = poll_interval_sec
        self.running = True

        self.strategy = TF2BP_PEG2_Strategy()
        # Liquidity Absorption Sentinel (D2 OBSERVE Sidecar: WIRE=NO, OBSERVE=1)
        self.sentinel = LiquidityAbsorptionSentinel(enable_observe=True, wire_orders=False)

        self.bus = EventBus()
        self.logger = ParquetBatchLogger(flush_interval_sec=30.0, batch_size=100)
        self.ingestion = MarketDataIngestion(self.bus, self.logger, product_code=self.symbol)

        # FeederBoardSource (IPC from shared market feeder)
        self.feeder_source = FeederBoardSource(self.ingestion)

        self.start_time = time.time()
        self.last_state_save = 0.0

        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        os.makedirs(os.path.dirname(PID_PATH), exist_ok=True)

        # PID 保存
        with open(PID_PATH, "w") as f:
            f.write(str(os.getpid()))

    def stop(self):
        self.running = False

    def run(self):
        print(f"[{datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}] Starting TF2BP_PEG2 Paper Trading Trial...")
        print(f"  Symbol: {self.symbol}")
        print(f"  Strategy: {self.strategy.strategy_name} ({self.strategy.version})")
        print(f"  Execution: Maker Offset Ratio={self.strategy.params['maker_offset_ratio']}, Timeout={self.strategy.params['maker_timeout_sec']}s (CANCEL_AND_WAIT)")
        print(f"  Exit: Trail Stop {self.strategy.params['trail_stop_bp']}bp, TP {self.strategy.params['target_bp']}bp (AgingGuard=STRICTLY_PROHIBITED)")
        print(f"  State: {STATE_PATH}")
        print(f"  Audit: data/mm_research/paper_audit_peg2.jsonl")

        self.feeder_source.start()

        def _sig_handler(sig, frame):
            print(f"\n[{datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}] Shutting down PEG2 Paper Runner...", flush=True)
            self.stop()

        signal.signal(signal.SIGINT, _sig_handler)
        signal.signal(signal.SIGTERM, _sig_handler)

        last_snap = None
        while self.running:
            try:
                now = time.time()
                snap = self.feeder_source.get(timeout=self.poll_interval_sec)
                if snap is not None:
                    last_snap = snap

                if last_snap is not None:
                    best_bid = float(last_snap.best_bid or 0.0)
                    best_ask = float(last_snap.best_ask or 0.0)
                    mid = float(last_snap.mid_price or 0.0)
                    if mid == 0.0 and best_bid > 0 and best_ask > 0:
                        mid = (best_bid + best_ask) / 2.0
                    imb = float(last_snap.imbalance or 0.0)
                    vol_bid = float(last_snap.taker_volume_bid or 0.0)
                    vol_ask = float(last_snap.taker_volume_ask or 0.0)
                    bid_d1 = float(getattr(last_snap, "bid_depth_1", 0.0) or 0.0)
                    ask_d1 = float(getattr(last_snap, "ask_depth_1", 0.0) or 0.0)
                    tot_bid = float(getattr(last_snap, "total_bid_depth", 0.0) or 0.0)
                    tot_ask = float(getattr(last_snap, "total_ask_depth", 0.0) or 0.0)
                    refill = float(getattr(last_snap, "refill_rate", 0.0) or 0.0)
                    cancel = float(getattr(last_snap, "cancel_rate", 0.0) or 0.0)

                    if best_bid > 0 and best_ask > 0 and best_bid < best_ask:
                        # 1. Update Strategy
                        res = self.strategy.update(
                            current_time=now,
                            best_bid=best_bid,
                            best_ask=best_ask,
                            taker_volume_bid=vol_bid,
                            taker_volume_ask=vol_ask,
                            imbalance=imb,
                            regime="noise",
                        )
                        if res:
                            act = res.get("action")
                            print(f"[{datetime.now(JST).strftime('%H:%M:%S')}] [PEG2_PAPER] Event: {res}", flush=True)
                            if act == "entry":
                                # Position opened: notify Sentinel
                                self.sentinel.on_position_entry(
                                    trade_id=self.strategy.total_trades + 1,
                                    entry_price=self.strategy.entry_price,
                                    entry_time=self.strategy.entry_time,
                                    side=self.strategy.position_side or "BUY",
                                )
                            elif act == "exit":
                                # Position closed: record Sentinel shadow comparison
                                if self.strategy.trades_history:
                                    last_trade = self.strategy.trades_history[-1]
                                    self.sentinel.on_position_exit(last_trade)

                        # 2. Sentinel Tick Observation (While position held)
                        if self.strategy.position_side is not None and self.strategy.entry_price > 0:
                            s_trig = self.sentinel.observe_tick(
                                current_time=now,
                                mid_price=mid,
                                best_bid=best_bid,
                                best_ask=best_ask,
                                bid_depth_1=bid_d1,
                                ask_depth_1=ask_d1,
                                total_bid_depth=tot_bid,
                                total_ask_depth=tot_ask,
                                taker_volume_bid=vol_bid,
                                taker_volume_ask=vol_ask,
                                refill_rate=refill,
                                cancel_rate=cancel,
                                entry_price=self.strategy.entry_price,
                                entry_time=self.strategy.entry_time,
                                side=self.strategy.position_side,
                            )
                            if s_trig:
                                print(f"[{datetime.now(JST).strftime('%H:%M:%S')}] [SENTINEL_SHADOW_TRIGGER] {s_trig['trigger_type']} | "
                                      f"Est PnL={s_trig['shadow_pnl_bp']:+.1f}bp | Reason: {s_trig['trigger_reason']}", flush=True)

                    # 定期状態保存 (10秒ごと)
                    if now - self.last_state_save >= 10.0:
                        self._save_state(mid, best_bid, best_ask)
                        self.last_state_save = now

                time.sleep(0.5)

            except Exception as e:
                print(f"[ERROR] Exception in paper main loop: {e}", file=sys.stderr, flush=True)
                time.sleep(2.0)

        self.feeder_source.stop()
        if os.path.exists(PID_PATH):
            try:
                os.remove(PID_PATH)
            except Exception:
                pass
        print(f"[{datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}] PEG2 Paper Runner stopped cleanly.", flush=True)

    def _save_state(self, mid: float, bid: float, ask: float):
        stats = self.strategy.get_stats()
        state = {
            "timestamp": int(time.time() * 1000),
            "updated_at_jst": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
            "elapsed_hours": round((time.time() - self.start_time) / 3600.0, 2),
            "mid_price": mid,
            "best_bid": bid,
            "best_ask": ask,
            "spread_bp": round((ask - bid) / mid * 10_000.0, 2) if mid else 0.0,
            "strategy": stats,
            "recent_trades": self.strategy.trades_history[-10:],
        }
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_PATH)


def main():
    parser = argparse.ArgumentParser(description="TF2BP_PEG2 Paper Trading Runner")
    parser.add_argument("--symbol", default="FX_BTC_JPY", help="Target symbol")
    parser.add_argument("--interval", type=float, default=1.0, help="Loop interval sec")
    args = parser.parse_args()

    runner = PaperRunnerPEG2(symbol=args.symbol, poll_interval_sec=args.interval)
    runner.run()


if __name__ == "__main__":
    main()
