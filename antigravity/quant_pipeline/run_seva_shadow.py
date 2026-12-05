#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CSR-EV002 / CSR-595d: DEV x SEVA Integrated Shadow Runner (WIRE=NO)
===================================================================
Mission:
    リアルタイム市場フィードからOrderbook, Flow, Liquidity, Risk, News 各特徴量を集約し、
    毎秒:
      1. DEV Agent: 客観的市場物理量から未来方向（UP/DOWN/NEUTRAL）および予想リターンを推論
      2. SEVA: 各戦略の純期待値（Expected Value bp）および信頼度を算出
      3. 直交結合エンジン: 「DEV YES ∧ SEVA YES」の2重ゲート意思決定を判定・記録
    
    発注は一切行わない（WIRE=NO・純粋シャドウ運用）。
    Head of Agent（監視監督）による監査および将来のCIO（資本配分）へのデータフィードを担う。

Output:
    - data/mm_research/seva/seva_shadow_ranking.jsonl
    - data/seva_shadow_state.json
    - logs/seva_shadow.log
"""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.event_bus import EventBus
from antigravity.quant_pipeline.ingestion import LiveBoardFeed, MarketDataIngestion
from antigravity.quant_pipeline.parquet_logger import ParquetBatchLogger
from antigravity.quant_pipeline.feeder_board_source import (
    FeederBoardSource,
    resolve_market_source,
    SOURCE_SHARED,
)
from antigravity.quant_pipeline.quant_discord_notifier import QuantDiscordNotifier
from antigravity.quant_pipeline.strategy_expected_value_agent import StrategyExpectedValueAgent
from antigravity.quant_pipeline.dev_agent import DevAgent, combine_dev_and_seva
from antigravity.quant_pipeline.adverse_score_engine import AdverseScoreEngine
from antigravity.quant_pipeline.liquidity_vacuum_agent import LiquidityVacuumAgent
from antigravity.quant_pipeline.market_shock_sentinel import MarketShockSentinel

JST = timezone(timedelta(hours=9))
OUT = AG / "data" / "mm_research" / "seva"
RANKING_PATH = OUT / "seva_shadow_ranking.jsonl"
STATE_PATH = AG / "data" / "seva_shadow_state.json"
PID_PATH = AG / "data" / "seva_shadow.pid"
LOG_PATH = AG / "logs" / "seva_shadow.log"
STOP_FLAG = AG / "data" / "SEVA_SHADOW_STOP.flag"


def _jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _iso() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def _log(msg: str) -> None:
    line = f"[{_jst()}] {msg}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def _append_ranking(row: Dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with RANKING_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


class SevaShadowRunner:
    """CSR-EV002 / CSR-595d DEV x SEVA Integrated Shadow Runner"""

    def __init__(
        self,
        *,
        symbol: str = "FX_BTC_JPY",
        interval_sec: float = 1.0,
        report_interval_sec: float = 900.0,
        market_source: str = "shared_feeder",
    ):
        self.symbol = symbol
        self.interval_sec = float(interval_sec)
        self.report_interval_sec = float(report_interval_sec)
        self.market_source = resolve_market_source(market_source)
        self.running = True
        self.t0 = time.time()
        self.last_report = self.t0
        self.last_state_save = 0.0
        self.bus = EventBus()
        self.logger = ParquetBatchLogger(flush_interval_sec=60.0, batch_size=200)

        self.ingestion = MarketDataIngestion(self.bus, self.logger, product_code=symbol)
        if self.market_source == SOURCE_SHARED:
            self.feed: Any = FeederBoardSource(self.ingestion)
        else:
            self.feed = LiveBoardFeed(self.ingestion, product_code=symbol)

        # コアエンジン初期化
        self.seva = StrategyExpectedValueAgent(
            model_dir=str(OUT / "models"),
            min_ev_bp=0.20,
            min_confidence=0.65,
        )
        self.dev_agent = DevAgent()

        self.adverse_engine = AdverseScoreEngine()
        self.vacuum_agent = LiquidityVacuumAgent()
        self.market_shock = MarketShockSentinel()
        self.discord = QuantDiscordNotifier()

        # 統計
        self.total_evaluations = 0
        self.strategy_allowed_counts = {"TF2BP": 0, "SpreadCaptureMM": 0, "InventorySkewMM": 0, "UMM": 0}
        self.top_strategy_counts = {"TF2BP": 0, "SpreadCaptureMM": 0, "InventorySkewMM": 0, "UMM": 0, "None": 0}
        self.joint_action_counts = {"EXECUTE": 0, "PASS": 0}
        self.dev_direction_counts = {"UP": 0, "DOWN": 0, "NEUTRAL": 0}

        _log(f"SevaShadowRunner initialized: symbol={symbol}, source={self.market_source}")
        _log(f"  SEVA models loaded: {list(self.seva.models.keys())}")
        _log(f"  DEV Agent ready: {self.dev_agent.is_ready}")

    def _build_features(self, snap: Any, now: float) -> Dict[str, float]:
        """リアルタイムスナップショットと防御エージェント群から特徴量を抽出 (SEVA + DEV Fact Only)"""
        best_bid = getattr(snap, "best_bid", 0.0) or 0.0
        best_ask = getattr(snap, "best_ask", 0.0) or 0.0
        bid_depth_1 = getattr(snap, "bid_depth_1", 0.0) or 0.0
        ask_depth_1 = getattr(snap, "ask_depth_1", 0.0) or 0.0
        total_bid_depth = getattr(snap, "total_bid_depth", 0.0) or 0.0
        total_ask_depth = getattr(snap, "total_ask_depth", 0.0) or 0.0
        imbalance = getattr(snap, "imbalance", 0.0) or 0.0
        taker_bid = getattr(snap, "taker_volume_bid", 0.0) or 0.0
        taker_ask = getattr(snap, "taker_volume_ask", 0.0) or 0.0
        taker_agg = getattr(snap, "taker_aggressiveness", 0.0) or 0.0
        cancel_rate = getattr(snap, "cancel_rate", 0.0) or 0.0
        refill_rate = getattr(snap, "refill_rate", 0.0) or 0.0
        latency = getattr(snap, "latency_ms", 15.0) or 15.0
        micro_dev = getattr(snap, "micro_dev", 0.0) or 0.0

        spread_bp = ((best_ask - best_bid) / best_bid * 10000.0) if best_bid > 0 else 2.0
        depth_ratio = (total_bid_depth / total_ask_depth) if total_ask_depth > 0 else 1.0

        # 防御レイヤー連携
        vac = self.vacuum_agent.on_tick(snap, now=now)
        vac_score = vac.get("vacuum_score", 0.0)

        adv_dict = self.adverse_engine.calculate_adverse_score(
            ae_1s=None,
            ae_3s=None,
            mae_bp=None,
            toxic_score=max(0.0, (latency - 20.0) * 0.5 + cancel_rate * 30.0),
            capture_rate_pct=60.0,
            latency_ms=latency,
            inventory_btc=0.0,
            holding_time_sec=0.0,
            micro_dev=micro_dev,
        )
        adv_score = adv_dict.get("adverse_score", 30.0)
        toxic_score = adv_dict.get("toxic_score", 25.0)

        shock = self.market_shock.get_current_shock()

        # DEV Fact Only 特徴量
        tip_thin_bid = 1.0 if bid_depth_1 < 0.05 else 0.0
        tip_thin_ask = 1.0 if ask_depth_1 < 0.05 else 0.0
        trend_strength = abs(micro_dev) / max(1.0, spread_bp)  # 物理ボラティリティ指標

        return {
            # 共通
            "spread_bp": float(spread_bp),
            "imbalance": float(imbalance),
            "micro_dev": float(micro_dev),
            "depth_ratio": float(depth_ratio),
            "bid_depth_1": float(bid_depth_1),
            "ask_depth_1": float(ask_depth_1),
            "total_bid_depth": float(total_bid_depth),
            "total_ask_depth": float(total_ask_depth),
            "taker_volume_bid": float(taker_bid),
            "taker_volume_ask": float(taker_ask),
            "taker_aggressiveness": float(taker_agg),
            "pressure_score": float(imbalance * 50.0),
            "micro_accel": float(getattr(snap, "micro_accel", 0.0) or 0.0),
            "cancel_rate": float(cancel_rate),
            "refill_rate": float(refill_rate),
            "vacuum_score": float(vac_score),
            "latency_ms": float(latency),
            "toxic_score": float(toxic_score),
            "adverse_score": float(adv_score),
            "news_impact_score": float(shock.impact_score if hasattr(shock, "impact_score") else 0.0),
            "news_risk_level": 1.0 if shock.shock_active else 0.0,
            "news_alpha_flag": 0.0,
            # DEV Fact-Only 特徴量
            "feat_spread_bp": float(spread_bp),
            "feat_depth_ratio": float(depth_ratio),
            "feat_imbalance": float(imbalance),
            "feat_micro_dev": float(micro_dev),
            "feat_trend_strength": float(trend_strength),
            "feat_cancel_rate": float(cancel_rate),
            "feat_refill_rate": float(refill_rate),
            "feat_taker_aggressiveness": float(taker_agg),
            "feat_tip_thin_bid": float(tip_thin_bid),
            "feat_tip_thin_ask": float(tip_thin_ask),
            "feat_pressure": float(imbalance * 0.5),
        }

    def _save_state(self, latest_verdict: Any, dev_verdict: Any, combined_decision: Any) -> None:
        state = {
            "updated_at": _iso(),
            "uptime_sec": round(time.time() - self.t0, 1),
            "total_evaluations": self.total_evaluations,
            "top_strategy_counts": self.top_strategy_counts,
            "strategy_allowed_counts": self.strategy_allowed_counts,
            "joint_action_counts": self.joint_action_counts,
            "dev_direction_counts": self.dev_direction_counts,
            "latest_verdict": latest_verdict.to_dict() if latest_verdict else None,
            "latest_dev_verdict": dev_verdict.to_dict() if dev_verdict else None,
            "latest_joint_decision": combined_decision if combined_decision else None,
        }
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_PATH)

    def _send_periodic_report(self, latest_verdict: Any, dev_verdict: Any, combined_decision: Any) -> None:
        now = time.time()
        elapsed_min = (now - self.t0) / 60.0
        _log(f"--- [DEV x SEVA HOURLY REPORT] Elapsed: {elapsed_min:.1f}m | Total evals: {self.total_evaluations} ---")
        if latest_verdict:
            _log(f"  Current Top Strategy: {latest_verdict.top_strategy} (Max EV: {latest_verdict.max_ev_bp:+.2f}bp)")
            for s in latest_verdict.ranked_strategies:
                _log(f"    Rank {s.rank}: {s.strategy_name:<16} EV={s.ev_bp:+.2f}bp Conf={s.confidence*100:.0f}% Allowed={s.entry_allowed}")
        if dev_verdict:
            _log(f"  DEV Direction: {dev_verdict.direction} (Pred Return: {dev_verdict.predicted_return_bp:+.2f}bp | Conf: {dev_verdict.confidence*100:.1f}%)")
        if combined_decision:
            _log(f"  Joint Decision: Action={combined_decision['action']} | Reason={combined_decision['reason']}")

        # Discord 通知
        fields = []
        if dev_verdict and combined_decision:
            fields.append({
                "name": "🧭 DEV Direction Engine",
                "value": f"Dir: **`{dev_verdict.direction}`** | Pred: **{dev_verdict.predicted_return_bp:+.2f}bp**\nConf: **{dev_verdict.confidence*100:.1f}%**",
                "inline": False
            })
            act_icon = "🚀" if combined_decision["action"] == "EXECUTE" else "🛡️"
            fields.append({
                "name": f"{act_icon} DEV x SEVA Joint Decision",
                "value": f"Action: **`{combined_decision['action']}`**\nReason: `{combined_decision['reason']}`",
                "inline": False
            })

        if latest_verdict:
            for s in latest_verdict.ranked_strategies:
                status_icon = "🟢" if s.entry_allowed else "🔴"
                fields.append({
                    "name": f"#{s.rank} {s.strategy_name}",
                    "value": f"EV: **{s.ev_bp:+.2f} bp** | Conf: **{s.confidence*100:.0f}%**\nStatus: {status_icon} `{s.rejection_reason or 'ADMISSIBLE'}`",
                    "inline": True
                })

        try:
            self.discord.send_observation_report(
                title="🎯 CSR-595d: DEV x SEVA Integrated Rankings & Decisions",
                description=f"**DEV (Direction) × SEVA (Profitability)** 直交結合意思決定配信 (WIRE=NO)\n経過時間: {elapsed_min:.1f}分 | 累積評価: {self.total_evaluations:,}回",
                fields=fields,
            )
        except Exception as e:
            _log(f"Warning: Discord report failed: {e}")

        self.last_report = now

    def run(self) -> None:
        PID_PATH.parent.mkdir(parents=True, exist_ok=True)
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        _log(f"SevaShadowRunner started with PID {os.getpid()}")

        _log(f"Starting feed ({self.market_source})...")
        self.feed.start()
        _log("Feed started successfully. Entering DEV x SEVA evaluation loop.")

        last_snap = None
        last_eval_time = 0.0

        try:
            while self.running:
                if STOP_FLAG.exists():
                    _log("Stop flag detected. Terminating gracefully.")
                    break

                try:
                    snap = self.feed.get(timeout=self.interval_sec)
                except Exception:
                    time.sleep(0.1)
                    continue

                if snap is not None:
                    last_snap = snap

                if last_snap is None:
                    time.sleep(0.1)
                    continue

                now = time.time()
                # 1秒ごとに評価
                if now - last_eval_time >= self.interval_sec:
                    features = self._build_features(last_snap, now)
                    
                    # 1. SEVA 推論 (収益性)
                    seva_verdict = self.seva.evaluate_and_rank(features)
                    # 2. DEV Agent 推論 (方向性)
                    dev_verdict = self.dev_agent.predict(features)
                    # 3. 直交結合意思決定
                    combined_decision = combine_dev_and_seva(dev_verdict, seva_verdict)

                    self.total_evaluations += 1
                    top_strat = seva_verdict.top_strategy or "None"
                    self.top_strategy_counts[top_strat] = self.top_strategy_counts.get(top_strat, 0) + 1

                    for s in seva_verdict.ranked_strategies:
                        if s.entry_allowed:
                            self.strategy_allowed_counts[s.strategy_name] = self.strategy_allowed_counts.get(s.strategy_name, 0) + 1

                    self.dev_direction_counts[dev_verdict.direction] = self.dev_direction_counts.get(dev_verdict.direction, 0) + 1
                    self.joint_action_counts[combined_decision["action"]] = self.joint_action_counts.get(combined_decision["action"], 0) + 1

                    # ログ保存（10回に1回サンプリング）
                    if self.total_evaluations % 10 == 0:
                        row = seva_verdict.to_dict()
                        row["dev_direction"] = dev_verdict.direction
                        row["dev_pred_return_bp"] = dev_verdict.predicted_return_bp
                        row["joint_action"] = combined_decision["action"]
                        row["joint_reason"] = combined_decision["reason"]
                        _append_ranking(row)

                    # ステート更新（5秒毎、または初回）
                    if now - self.last_state_save >= 5.0 or self.total_evaluations == 1:
                        self._save_state(seva_verdict, dev_verdict, combined_decision)
                        self.last_state_save = now
                        _log(f"[DEVxSEVA] DEV: {dev_verdict.direction} ({dev_verdict.predicted_return_bp:+.2f}bp) | SEVA Top: {seva_verdict.top_strategy} (EV: {seva_verdict.max_ev_bp:+.2f}bp) | Joint: {combined_decision['action']}")

                    # 定期レポート
                    if now - self.last_report >= self.report_interval_sec:
                        self._send_periodic_report(seva_verdict, dev_verdict, combined_decision)

                    last_eval_time = now

                time.sleep(0.02)

        except KeyboardInterrupt:
            _log("Received KeyboardInterrupt. Exiting.")
        except Exception as e:
            _log(f"Fatal error in SevaShadowRunner: {e}")
            raise
        finally:
            try:
                self.feed.stop()
            except Exception:
                pass
            if PID_PATH.exists():
                PID_PATH.unlink()
            _log("SevaShadowRunner stopped.")


def main():
    parser = argparse.ArgumentParser(description="DEV x SEVA Integrated Shadow Runner (CSR-595d)")
    parser.add_argument("--interval", type=float, default=1.0, help="Inference interval seconds (default: 1.0)")
    parser.add_argument("--report-interval", type=float, default=900.0, help="Report interval seconds (default: 900.0)")
    parser.add_argument("--source", type=str, default="shared_feeder", help="Market data source")
    args = parser.parse_args()

    runner = SevaShadowRunner(
        symbol="FX_BTC_JPY",
        interval_sec=args.interval,
        report_interval_sec=args.report_interval,
        market_source=args.source,
    )
    runner.run()


if __name__ == "__main__":
    main()
