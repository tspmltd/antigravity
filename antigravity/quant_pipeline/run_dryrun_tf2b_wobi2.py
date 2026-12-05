#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TF2B_WOBI2 Dry-Run — Next-Gen Predictive Microstructure Model (WIRE=NO).

Advancements over WOBI v1:
  1. 動的板変化速度・先読み (OFI & Queue Depletion Velocity: d_WOBI/dt, d_MicroDev/dt, Ask Wall Eating)
  2. 先読み自律エントリー (Autonomous Microstructure Preemptive Entry ahead of 10s bar)
  3. シグナル連打・分母水増し抑制 (Rejection Cooldown & Cluster State Tracking)
  4. 超短期1〜3秒ピーク利確 (High-Frequency Fast Harvest Engine: 1.2bp+ stall locking)
  5. 最適壁アンカリング発注 (Wall-Anchored Pricing)
  6. 3レーン同時対比トーナメント:
     - TF2B_WOBI2: 次世代先読みマイクロストラクチャーモデル
     - TF2B_WOBI_v1: 初代WOBIフィルターモデル
     - TF2BP_CTRL: 無選別TF2BPベースライン
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import os
import signal
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.adverse_score_engine import AdverseScoreEngine  # noqa: E402
from antigravity.quant_pipeline.event_bus import EventBus  # noqa: E402
from antigravity.quant_pipeline.feeder_board_source import (  # noqa: E402
    FeederBoardSource,
    resolve_market_source,
    SOURCE_SHARED,
)
from antigravity.quant_pipeline.ingestion import LiveBoardFeed, MarketDataIngestion  # noqa: E402
from antigravity.quant_pipeline.liquidity_vacuum_agent import LiquidityVacuumAgent  # noqa: E402
from antigravity.quant_pipeline.market_shock_sentinel import MarketShockSentinel  # noqa: E402
from antigravity.quant_pipeline.parquet_logger import ParquetBatchLogger  # noqa: E402
from antigravity.strategies.tf2bp_strategy import TF2BPStrategy  # noqa: E402

JST = timezone(timedelta(hours=9))
OUT_DIR = AG / "data" / "mm_research" / "tf2b_wobi2_dryrun"
OUT_DIR.mkdir(parents=True, exist_ok=True)
STATE_PATH = AG / "data" / "dryrun_tf2b_wobi2_state.json"
PID_PATH = AG / "data" / "dryrun_tf2b_wobi2.pid"
LOG_PATH = AG / "logs" / "dryrun_tf2b_wobi2.log"
FEEDER_LATEST = AG / "data" / "market_feeder" / "latest.json"
LEDGER_PATH = OUT_DIR / "paired_ledger.jsonl"
AUDIT_PATH = OUT_DIR / "audit_events.jsonl"

from antigravity.quant_pipeline.tf2b_discord import TF2B_DISCORD_WEBHOOK_URL as DISCORD_WEBHOOK_URL  # noqa: E402


def _now() -> float:
    return time.time()


def _iso() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _log(msg: str) -> None:
    print(f"[{_iso()}] {msg}", flush=True)


def _append(p: Path, obj: Dict[str, Any]) -> None:
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(obj, ensure_ascii=False) + "\n")
    except Exception as exc:
        _log(f"append failed {p.name}: {exc}")


def _load_tf2bp_cfg() -> Dict[str, Any]:
    candidates = [
        AG / "configs" / "approved_arena_config.json",
        AG / "configs" / "umm_tf2bp_config.json",
    ]
    for c in candidates:
        if c.exists():
            try:
                data = json.loads(c.read_text(encoding="utf-8"))
                for s in data.get("strategies", []):
                    if s.get("name") in ("TF2BP_v1", "TF2BP"):
                        return s.get("params", {})
            except Exception:
                pass
    return {
        "order_size_btc": 0.001,
        "spread_threshold_bp": 1.2,
        "raw_score_threshold": 0.55,
        "p2_threshold": 0.50,
        "sl5_bp": 2.0,
        "cost_bp": 0.0,
    }


def _sharpe_dd(hist: List[Dict[str, Any]]) -> Dict[str, float]:
    if not hist:
        return {"sharpe": 0.0, "max_dd_bp": 0.0}
    returns = [float(r.get("pnl_bp") or 0.0) for r in hist]
    n = len(returns)
    if n < 2:
        return {"sharpe": 0.0, "max_dd_bp": min(0.0, returns[0]) if n else 0.0}
    m = sum(returns) / n
    var = sum((x - m) ** 2 for x in returns) / (n - 1)
    std = math.sqrt(var) if var > 1e-12 else 0.0
    sharpe = (m / std) if std > 1e-9 else 0.0
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in returns:
        cum += r
        if cum > peak:
            peak = cum
        dd = cum - peak
        if dd < max_dd:
            max_dd = dd
    return {"sharpe": round(sharpe, 4), "max_dd_bp": round(max_dd, 2)}


def _window_stats(hist: List[Dict[str, Any]], hours: float) -> Dict[str, Any]:
    cutoff = time.time() - hours * 3600.0
    sub = [r for r in hist if float(r.get("ts") or 0) >= cutoff]
    n = len(sub)
    if not n:
        return {
            "window_hours": hours,
            "total_trades": 0,
            "win_trades": 0,
            "loss_trades": 0,
            "win_rate_pct": 0.0,
            "pnl_jpy": 0.0,
            "pnl_bp": 0.0,
            "ev_bp": 0.0,
            "sharpe": 0.0,
            "max_dd_bp": 0.0,
        }
    wins = sum(1 for r in sub if bool(r.get("is_win")))
    losses = n - wins
    pnl_jpy = round(sum(float(r.get("pnl_jpy") or 0.0) for r in sub), 1)
    pnl_bp = round(sum(float(r.get("pnl_bp") or 0.0) for r in sub), 2)
    ev = round(pnl_bp / n, 4)
    sd = _sharpe_dd(sub)
    return {
        "window_hours": hours,
        "total_trades": n,
        "win_trades": wins,
        "loss_trades": losses,
        "win_rate_pct": round(wins / n * 100.0, 1),
        "pnl_jpy": pnl_jpy,
        "pnl_bp": pnl_bp,
        "ev_bp": ev,
        "sharpe": sd["sharpe"],
        "max_dd_bp": sd["max_dd_bp"],
    }


class WOBIDirectionalEngine2:
    """WOBI2 数理エンジン — 多段階深度、動的板変化速度（OFI）、キュー消費速度、先行予測Zスコア"""

    def __init__(
        self,
        depth_k: int = 5,
        lambda_decay: float = 0.5,
        alpha: float = 1.0,
        beta: float = 0.5,
        gamma: float = 0.3,
        window_size: int = 100,
    ) -> None:
        self.depth_k = depth_k
        self.lambda_decay = lambda_decay
        self.alpha = alpha
        self.beta = beta
        self.gamma = gamma
        self.window_size = window_size

        self.score_history: List[float] = [0.0] * window_size
        self.hist_index: int = 0
        self.hist_count: int = 0
        self.rolling_sum: float = 0.0
        self.rolling_sum_sq: float = 0.0

        self.prev_bids: Dict[float, float] = {}
        self.prev_asks: Dict[float, float] = {}

        # 速度追跡バッファ (3秒ローリング)
        self.wobi_history: Deque[Tuple[float, float]] = collections.deque(maxlen=30)
        self.mdev_history: Deque[Tuple[float, float]] = collections.deque(maxlen=30)
        self.prev_ask_wall_vol: float = 0.0
        self.prev_ask_wall_ts: float = 0.0

    def calculate_wobi(self, bids: List[Dict[str, float]], asks: List[Dict[str, float]]) -> float:
        if not bids or not asks:
            return 0.0
        w_bid_sum = 0.0
        k_b = min(self.depth_k, len(bids))
        for i in range(k_b):
            w = math.exp(-self.lambda_decay * i)
            w_bid_sum += w * float(bids[i].get("size", 0.0))

        w_ask_sum = 0.0
        k_a = min(self.depth_k, len(asks))
        for i in range(k_a):
            w = math.exp(-self.lambda_decay * i)
            w_ask_sum += w * float(asks[i].get("size", 0.0))

        total = w_bid_sum + w_ask_sum
        if total <= 1e-12:
            return 0.0
        return (w_bid_sum - w_ask_sum) / total

    def calculate_micro_dislocation(
        self,
        bids: List[Dict[str, float]],
        asks: List[Dict[str, float]],
        best_bid: float,
        best_ask: float,
    ) -> float:
        if best_bid <= 0 or best_ask <= 0 or best_ask <= best_bid:
            return 0.0

        spread = best_ask - best_bid
        mid = (best_bid + best_ask) / 2.0

        w_bid_vol = 0.0
        k_b = min(self.depth_k, len(bids))
        for i in range(k_b):
            w = math.exp(-self.lambda_decay * i)
            w_bid_vol += w * float(bids[i].get("size", 0.0))

        w_ask_vol = 0.0
        k_a = min(self.depth_k, len(asks))
        for i in range(k_a):
            w = math.exp(-self.lambda_decay * i)
            w_ask_vol += w * float(asks[i].get("size", 0.0))

        v_total = w_bid_vol + w_ask_vol
        if v_total <= 1e-12:
            return 0.0

        micro_price = best_bid + spread * (w_bid_vol / v_total)
        return (micro_price - mid) / spread  # [-0.5, +0.5]

    def calculate_cancel_pressure(
        self,
        levels: List[Dict[str, float]],
        prev_map: Dict[float, float],
    ) -> Tuple[float, Dict[float, float]]:
        curr_map = {float(lv["price"]): float(lv["size"]) for lv in levels[: self.depth_k]}
        if not prev_map:
            return 0.0, curr_map

        prev_tot = sum(prev_map.values())
        if prev_tot <= 1e-12:
            return 0.0, curr_map

        cancel_drop = 0.0
        for p, prev_v in prev_map.items():
            curr_v = curr_map.get(p, 0.0)
            if curr_v < prev_v:
                cancel_drop += prev_v - curr_v

        return cancel_drop / prev_tot, curr_map

    def calculate_queue_depletion(
        self, asks: List[Dict[str, float]], now: float
    ) -> Tuple[float, float]:
        """売り壁の削られ速度（Queue Depletion Velocity）を算出"""
        if not asks:
            return 0.0, 0.0
        # 上位3段の総量
        top_ask_vol = sum(float(a.get("size", 0.0)) for a in asks[:3])
        dt = now - self.prev_ask_wall_ts
        depletion_rate = 0.0
        if dt > 0.5 and self.prev_ask_wall_vol > 0.01:
            # 1秒あたりの減少率
            depletion_rate = max(0.0, (self.prev_ask_wall_vol - top_ask_vol) / self.prev_ask_wall_vol / dt)

        self.prev_ask_wall_vol = top_ask_vol
        self.prev_ask_wall_ts = now
        return round(top_ask_vol, 3), round(depletion_rate, 3)

    def update_and_evaluate(
        self,
        bids: List[Dict[str, float]],
        asks: List[Dict[str, float]],
        best_bid: float,
        best_ask: float,
        now: float,
        fallback_imbalance: float = 0.0,
    ) -> Dict[str, Any]:
        """Returns comprehensive WOBI2 directional & velocity metrics"""
        if bids and asks:
            wobi = self.calculate_wobi(bids, asks)
            norm_disloc = self.calculate_micro_dislocation(bids, asks, best_bid, best_ask)
            cp_bid, self.prev_bids = self.calculate_cancel_pressure(bids, self.prev_bids)
            cp_ask, self.prev_asks = self.calculate_cancel_pressure(asks, self.prev_asks)
        else:
            wobi = fallback_imbalance
            norm_disloc = 0.0
            cp_bid, cp_ask = 0.0, 0.0

        raw_score = (self.alpha * wobi) + (self.beta * norm_disloc) + (self.gamma * (cp_ask - cp_bid))

        # O(1) rolling statistics
        old_val = self.score_history[self.hist_index]
        self.score_history[self.hist_index] = raw_score
        self.hist_index = (self.hist_index + 1) % self.window_size

        if self.hist_count < self.window_size:
            self.hist_count += 1
            self.rolling_sum += raw_score
            self.rolling_sum_sq += raw_score * raw_score
        else:
            self.rolling_sum += raw_score - old_val
            self.rolling_sum_sq += (raw_score * raw_score) - (old_val * old_val)

        n = float(self.hist_count)
        mean = self.rolling_sum / n
        var = (self.rolling_sum_sq / n) - (mean * mean)

        z_score = 0.0
        if var > 1e-9:
            z_score = (raw_score - mean) / math.sqrt(var)

        # 速度算出 (d_wobi/dt, d_mdev/dt)
        self.wobi_history.append((now, wobi))
        self.mdev_history.append((now, norm_disloc))

        d_wobi_dt = 0.0
        d_mdev_dt = 0.0
        # 2〜3秒前のレコードと比較
        if len(self.wobi_history) >= 2:
            t_old, w_old = self.wobi_history[0]
            dt = now - t_old
            if dt >= 1.0:
                d_wobi_dt = (wobi - w_old) / dt

        if len(self.mdev_history) >= 2:
            t_old, m_old = self.mdev_history[0]
            dt = now - t_old
            if dt >= 1.0:
                d_mdev_dt = (norm_disloc - m_old) / dt

        ask_wall_vol, ask_depletion_vel = self.calculate_queue_depletion(asks, now)

        return {
            "wobi": round(wobi, 4),
            "norm_disloc": round(norm_disloc, 4),
            "raw_directional_score": round(raw_score, 4),
            "z_score": round(z_score, 3),
            "d_wobi_dt": round(d_wobi_dt, 3),
            "d_mdev_dt": round(d_mdev_dt, 3),
            "ask_wall_vol": ask_wall_vol,
            "ask_depletion_vel": ask_depletion_vel,
            "cancel_bid": round(cp_bid, 3),
            "cancel_ask": round(cp_ask, 3),
        }


def calculate_optimal_order_price(
    bids: List[Dict[str, float]],
    asks: List[Dict[str, float]],
    side: str,
    scan_depth: int = 5,
    min_wall_vol: float = 0.05,
    tick_size: float = 1.0,
    fallback_price: float = 0.0,
) -> Tuple[float, str]:
    """板の深層構造（大口壁と真空地帯）から最適な発注価格を決定する (Wall Anchoring)"""
    if side == "buy":
        if not bids:
            return fallback_price, "NO_BIDS"
        scan = bids[:scan_depth]
        max_idx = 0
        max_vol = 0.0
        for i, lvl in enumerate(scan):
            v = float(lvl.get("size", 0.0) or lvl.get("volume", 0.0))
            if v > max_vol:
                max_vol = v
                max_idx = i
        top_vol = float(scan[0].get("size", 0.0) or scan[0].get("volume", 0.0))
        wall_price = float(scan[max_idx]["price"])
        if max_idx > 0 and top_vol < min_wall_vol:
            opt_price = wall_price + tick_size
            return opt_price, f"WALL_ANCHOR_L{max_idx}_AVOID_VACUUM(wall={max_vol:.3f}btc, top={top_vol:.3f}btc)"
        return float(scan[0]["price"]), f"TOP_OF_BOOK(top={top_vol:.3f}btc)"
    elif side == "sell":
        if not asks:
            return fallback_price, "NO_ASKS"
        scan = asks[:scan_depth]
        max_idx = 0
        max_vol = 0.0
        for i, lvl in enumerate(scan):
            v = float(lvl.get("size", 0.0) or lvl.get("volume", 0.0))
            if v > max_vol:
                max_vol = v
                max_idx = i
        top_vol = float(scan[0].get("size", 0.0) or scan[0].get("volume", 0.0))
        wall_price = float(scan[max_idx]["price"])
        if max_idx > 0 and top_vol < min_wall_vol:
            opt_price = wall_price - tick_size
            return opt_price, f"WALL_ANCHOR_L{max_idx}_AVOID_VACUUM(wall={max_vol:.3f}btc, top={top_vol:.3f}btc)"
        return float(scan[0]["price"]), f"TOP_OF_BOOK(top={top_vol:.3f}btc)"
    return fallback_price, "UNKNOWN_SIDE"


class TF2BWobi2DryRun:
    """TF2B_WOBI2 Dry-Run Runner (3-Way Comparison Tournament: WOBI2 vs WOBI_v1 vs CTRL)"""

    def __init__(
        self,
        symbol: str = "FX_BTC_JPY",
        interval_sec: float = 1.0,
        report_interval_sec: float = 3600.0,
        market_source: Optional[str] = None,
    ) -> None:
        self.symbol = symbol
        self.interval_sec = interval_sec
        self.report_interval_sec = report_interval_sec
        self.market_source = resolve_market_source(market_source)
        self.running = True
        self.t0 = time.time()
        self.last_report = time.time()
        self.last_state_save = 0.0

        cfg = _load_tf2bp_cfg()
        self.ctrl = TF2BPStrategy(cfg)
        self.wobi1 = TF2BPStrategy(cfg)
        self.wobi2 = TF2BPStrategy(cfg)

        self.adverse_engine = AdverseScoreEngine()
        self.vacuum_agent = LiquidityVacuumAgent()
        self.market_shock = MarketShockSentinel()

        # Engines
        self.engine2 = WOBIDirectionalEngine2(depth_k=5, lambda_decay=0.5, alpha=1.0, beta=0.5, gamma=0.3)

        self.bus = EventBus()
        self.logger = ParquetBatchLogger(flush_interval_sec=60.0, batch_size=200)
        self.ingestion = MarketDataIngestion(self.bus, self.logger, product_code=symbol)
        if self.market_source == SOURCE_SHARED:
            self.feed: Any = FeederBoardSource(self.ingestion)
        else:
            self.feed = LiveBoardFeed(self.ingestion, product_code=symbol)

        self.hist_ctrl: List[Dict[str, Any]] = []
        self.hist_wobi1: List[Dict[str, Any]] = []
        self.hist_wobi2: List[Dict[str, Any]] = []

        # WOBI2 Cluster & Cooldown Management
        self.wobi2_rejection_cooldown_until: float = 0.0
        self.wobi2_last_signal_ts: float = 0.0
        self.wobi2_peak_bp: float = 0.0
        self.wobi1_peak_bp: float = 0.0

        self.stats = {
            "signals_ctrl": 0,
            "signals_wobi1": 0,
            "signals_wobi2": 0,
            # Cluster metrics for WOBI2
            "clusters_wobi2": 0,
            "clusters_allowed_wobi2": 0,
            "clusters_rejected_wobi2": 0,
            "cooldown_suppressed_wobi2": 0,
            # Raw allows / rejects
            "wobi1_allowed": 0,
            "wobi1_rejected": 0,
            "wobi2_allowed": 0,
            "wobi2_rejected": 0,
            "wobi2_autonomous_entries": 0,
            # Exits
            "wobi2_fast_harvests": 0,
            "wobi2_adverse_cuts": 0,
            "wobi2_normal_exits": 0,
            "wobi1_profit_harvests": 0,
            "wobi1_early_exits": 0,
            "wobi1_normal_exits": 0,
        }
        self._last_wobi2_verdict: Optional[Dict[str, Any]] = None
        self._restore_ledger()

    def stop(self, *_a) -> None:
        self.running = False

    def _restore_ledger(self) -> None:
        cutoff = time.time() - 72 * 3600.0
        candidate_paths = [
            LEDGER_PATH,
            AG / "data" / "mm_research" / "tf2b_wobi_dryrun" / "paired_ledger.jsonl",
        ]
        seen_keys = set()
        for p in candidate_paths:
            if not p.exists():
                continue
            try:
                lines = p.read_text(encoding="utf-8").splitlines()
            except Exception:
                continue
            for line in lines:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = float(row.get("ts") or 0)
                if ts < cutoff:
                    continue
                lane = str(row.get("lane") or "")
                pnl_bp = float(row.get("pnl_bp") or 0.0)
                pnl_jpy = float(row.get("pnl_jpy") or 0.0)
                is_win = bool(row.get("is_win") or pnl_bp > 0)
                dedup_key = (round(ts, 1), lane, pnl_bp)
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)

                if lane == "TF2B_WOBI2":
                    self.hist_wobi2.append(row)
                    self.wobi2.total_trades += 1
                    if is_win:
                        self.wobi2.win_trades += 1
                    self.wobi2.total_pnl += pnl_jpy
                    self.wobi2.total_pnl_bp += pnl_bp
                    self.wobi2.trades_history.append(row)
                elif lane in ("TF2B_WOBI_v1", "TF2B_WOBI"):
                    row_v1 = dict(row)
                    row_v1["lane"] = "TF2B_WOBI_v1"
                    self.hist_wobi1.append(row_v1)
                    self.wobi1.total_trades += 1
                    if is_win:
                        self.wobi1.win_trades += 1
                    self.wobi1.total_pnl += pnl_jpy
                    self.wobi1.total_pnl_bp += pnl_bp
                    self.wobi1.trades_history.append(row_v1)
                elif lane == "TF2BP_CTRL":
                    self.hist_ctrl.append(row)
                    self.ctrl.total_trades += 1
                    if is_win:
                        self.ctrl.win_trades += 1
                    self.ctrl.total_pnl += pnl_jpy
                    self.ctrl.total_pnl_bp += pnl_bp
                    self.ctrl.trades_history.append(row)

    def _read_latest_depth(self) -> Tuple[List[Dict[str, float]], List[Dict[str, float]]]:
        if not FEEDER_LATEST.exists():
            return [], []
        try:
            raw = json.loads(FEEDER_LATEST.read_text(encoding="utf-8"))
            bids = raw.get("bids", [])[:10]
            asks = raw.get("asks", [])[:10]
            return bids, asks
        except Exception:
            return [], []

    def _extract_metrics(self, snap: Any, now: float) -> Dict[str, Any]:
        best_bid = float(getattr(snap, "best_bid", 0.0) or 0.0)
        best_ask = float(getattr(snap, "best_ask", 0.0) or 0.0)
        mid = float(getattr(snap, "mid_price", 0.0) or ((best_bid + best_ask) / 2.0 if best_bid > 0 else 1.0))
        spread_bp = ((best_ask - best_bid) / best_bid * 1e4) if best_bid > 0 else 2.0
        imbalance = float(getattr(snap, "imbalance", 0.0) or 0.0)
        micro_dev = float(getattr(snap, "micro_dev", 0.0) or 0.0)
        micro_dev_bp = (micro_dev / mid * 1e4) if mid > 0 else 0.0
        cancel_rate = float(getattr(snap, "cancel_rate", 0.0) or 0.0)
        latency = float(getattr(snap, "latency_ms", 15.0) or 15.0)

        depth_bids, depth_asks = self._read_latest_depth()
        wobi2_m = self.engine2.update_and_evaluate(
            depth_bids, depth_asks, best_bid, best_ask, now=now, fallback_imbalance=imbalance
        )

        vac = self.vacuum_agent.on_tick(snap, now=now)
        vac_score = float(vac.get("vacuum_score", 0.0) or 0.0)
        is_vac = bool(vac.get("is_vacuum", False))
        vac_side = str(vac.get("vacuum_side", "none"))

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
        adv_score = float(adv_dict.get("adverse_score", 30.0) or 30.0)

        res = {
            "spread_bp": round(spread_bp, 2),
            "imbalance": round(imbalance, 4),
            "micro_dev_bp": round(micro_dev_bp, 4),
            "vacuum_score": round(vac_score, 4),
            "is_vacuum": is_vac,
            "vacuum_side": vac_side,
            "adverse_score": round(adv_score, 2),
            "mid_price": mid,
            "best_bid": best_bid,
            "best_ask": best_ask,
        }
        res.update(wobi2_m)
        return res

    # --- WOBI v1 Entry Condition (For exact legacy lane) ---
    def _eval_wobi1_entry(self, side: str, m: Dict[str, Any]) -> Tuple[bool, str]:
        reasons = []
        if m["spread_bp"] > 2.8:
            reasons.append(f"SPREAD_TOO_WIDE ({m['spread_bp']:.1f}bp > 2.8bp)")
        if side == "buy":
            if m["wobi"] < -0.15:
                reasons.append(f"WOBI_ASK_HEAVY ({m['wobi']:+.2f} < -0.15)")
            if m["z_score"] < -0.50:
                reasons.append(f"DIRECTIONAL_Z_BEARISH ({m['z_score']:+.2f} < -0.50)")
            if m["micro_dev_bp"] < -0.30:
                reasons.append(f"MICRO_DEV_REVERSE ({m['micro_dev_bp']:+.2f}bp < -0.30bp)")
        if reasons:
            return False, "; ".join(reasons)
        return True, f"WOBI_FAVORABLE (wobi={m['wobi']:+.2f} z={m['z_score']:+.2f})"

    # --- WOBI2 Predictive Entry Condition ---
    def _eval_wobi2_entry(self, side: str, m: Dict[str, Any], is_preemptive: bool = False) -> Tuple[bool, str]:
        reasons = []
        if m["spread_bp"] > 2.8:
            return False, f"SPREAD_TOO_WIDE ({m['spread_bp']:.1f}bp > 2.8bp)"

        # 先読み自律エントリー判定
        if is_preemptive:
            if side == "buy":
                if m["wobi"] >= 0.30 and m["z_score"] >= 1.0 and m["d_wobi_dt"] > 0.05 and m["micro_dev_bp"] > 0.20:
                    return True, f"PREEMPTIVE_BUY_FLOW (wobi={m['wobi']:+.2f} z={m['z_score']:+.2f} dw/dt={m['d_wobi_dt']:+.2f})"
            return False, "NO_PREEMPTIVE_FLOW"

        # 通常TF2BPシグナルの先読み精査判定
        if side == "buy":
            # 売り壁の消費（Queue Depletion）が進んでいてWOBIが上向きなら即通過（ブレイク先読み）
            if m["ask_depletion_vel"] >= 0.25 and m["d_wobi_dt"] >= 0.0:
                return True, f"QUEUE_DEPLETION_BREAKOUT (depletion={m['ask_depletion_vel']:.2f}/s dw/dt={m['d_wobi_dt']:+.2f})"

            # 1. 売り板が重すぎる (WOBI2閾値: -0.22に微調整し過剰拒否を緩和)
            if m["wobi"] < -0.22:
                reasons.append(f"WOBI_ASK_HEAVY ({m['wobi']:+.2f} < -0.22)")
            # 2. 複合フローZスコアが弱気 (Z < -0.70)
            if m["z_score"] < -0.70:
                reasons.append(f"DIRECTIONAL_Z_BEARISH ({m['z_score']:+.2f} < -0.70)")
            # 3. マイクロプライスが大幅逆行
            if m["micro_dev_bp"] < -0.30:
                reasons.append(f"MICRO_DEV_REVERSE ({m['micro_dev_bp']:+.2f}bp < -0.30bp)")
            # 4. WOBI速度が急落中 (板が崩壊中)
            if m["d_wobi_dt"] < -0.15:
                reasons.append(f"WOBI_DOWNDRAFT (dw/dt={m['d_wobi_dt']:+.2f} < -0.15)")

        if reasons:
            return False, "; ".join(reasons)
        return True, f"WOBI2_FAVORABLE (wobi={m['wobi']:+.2f} z={m['z_score']:+.2f} dw={m['d_wobi_dt']:+.2f})"

    # --- WOBI2 High-Frequency Dynamic Exit ---
    def _eval_wobi2_position_exit(
        self, side: str, entry_price: float, current_mid: float, holding_sec: float, m: Dict[str, Any]
    ) -> Tuple[bool, str, bool]:
        """WOBI2 高速プロフィット・ハーベスター & タイト早期損切り (should_exit, reason, is_harvest)"""
        if entry_price <= 0 or current_mid <= 0:
            return False, "", False

        unrealized_bp = (current_mid / entry_price - 1.0) * 1e4 if side == "buy" else (1.0 - current_mid / entry_price) * 1e4
        self.wobi2_peak_bp = max(self.wobi2_peak_bp, unrealized_bp)
        peak_bp = self.wobi2_peak_bp

        # Tier 1: 致命的板開き
        if m["spread_bp"] >= 3.5:
            return True, f"SPREAD_BLOWOUT ({m['spread_bp']:.1f}bp >= 3.5bp)", (unrealized_bp > 0)

        # Tier 2: 1〜3秒 ピーク刈り取り（Fast Profit Harvesting）
        if side == "buy":
            # 2a. +1.2bp以上で勢いが失速したら直ちに利確（データで判明した1〜3秒ピークの回収）
            if unrealized_bp >= 1.2:
                if m["wobi"] <= 0.0 or m["micro_dev_bp"] <= 0.0 or m["d_wobi_dt"] < -0.10:
                    return True, f"FAST_HARVEST_MOM_STALL (pnl={unrealized_bp:+.1f}bp dw={m['d_wobi_dt']:+.2f})", True

            # 2b. +2.5bp到達時のタイトトレール (ピークから0.5bp押しで利確)
            if unrealized_bp >= 2.5:
                if peak_bp - unrealized_bp >= 0.5:
                    return True, f"PEAK_LOCK_TRAIL (peak={peak_bp:+.1f}bp curr={unrealized_bp:+.1f}bp)", True

            # 2c. +4.0bp以上の大型ターゲット到達
            if unrealized_bp >= 4.0:
                return True, f"PROFIT_TARGET_EXPANSION (pnl={unrealized_bp:+.1f}bp)", True

        # Tier 3: タイト早期損切り (Adverse Cut)
        if side == "buy":
            # 3a. 限界値到達 (-1.8bpで損切り、-5bp超のドローダウンを完全遮断)
            if unrealized_bp <= -1.8:
                return True, f"FRONTIER_LIMIT_BREACH (unrealized={unrealized_bp:+.1f}bp <= -1.8bp)", False

            # 3b. 含み損-0.8bp かつ 強烈な逆方向フロー検知
            if unrealized_bp <= -0.8:
                if m["wobi"] <= -0.25 and m["z_score"] <= -1.0:
                    return True, f"OPPOSING_FLOW_CUT (unrealized={unrealized_bp:+.1f}bp wobi={m['wobi']:+.2f})", False

        return False, "HOLD_FAVORABLE", False

    def _execute_entry(
        self, lane: str, strat: TF2BPStrategy, side: str, snap: Any, now: float, reason_desc: str, m: Dict[str, Any]
    ) -> None:
        bids_depth, asks_depth = self._read_latest_depth()
        opt_price, quote_desc = calculate_optimal_order_price(
            bids=bids_depth,
            asks=asks_depth,
            side=side,
            scan_depth=5,
            min_wall_vol=0.05,
            tick_size=1.0,
            fallback_price=float(snap.mid_price),
        )
        fill = opt_price
        strat.record_trade(side, fill, 0.0, mid_price=float(snap.mid_price or fill))
        if lane == "TF2B_WOBI2":
            self.wobi2_peak_bp = 0.0
            self.stats["wobi2_allowed"] += 1
        elif lane == "TF2B_WOBI_v1":
            self.wobi1_peak_bp = 0.0
            self.stats["wobi1_allowed"] += 1

        full_reason = f"{reason_desc} [{quote_desc}]"
        _append(
            AUDIT_PATH,
            {
                "event": "ENTRY",
                "ts": _iso(),
                "data": {
                    "lane": lane,
                    "side": side,
                    "price": fill,
                    "reason": full_reason,
                    "metrics": {k: v for k, v in m.items() if not isinstance(v, list)},
                },
            },
        )
        _log(f"[{lane}] ENTRY {side.upper()} @ {fill:,.0f} ({full_reason})")

    def _execute_exit(
        self,
        lane: str,
        strat: TF2BPStrategy,
        fill_price: float,
        pnl_bp: float,
        pnl_jpy: float,
        reason: str,
        exit_side: str,
        now: float,
    ) -> None:
        strat.record_trade("exit", fill_price, pnl_jpy, mid_price=fill_price)
        if lane == "TF2B_WOBI2":
            self.wobi2_peak_bp = 0.0
            hist = self.hist_wobi2
            if exit_side == "fast_harvest":
                self.stats["wobi2_fast_harvests"] += 1
            elif exit_side == "adverse_cut":
                self.stats["wobi2_adverse_cuts"] += 1
            else:
                self.stats["wobi2_normal_exits"] += 1
        elif lane == "TF2B_WOBI_v1":
            self.wobi1_peak_bp = 0.0
            hist = self.hist_wobi1
            if exit_side == "profit_harvest":
                self.stats["wobi1_profit_harvests"] += 1
            elif exit_side == "early_cut":
                self.stats["wobi1_early_exits"] += 1
            else:
                self.stats["wobi1_normal_exits"] += 1
        else:
            hist = self.hist_ctrl

        row = {
            "ts": now,
            "lane": lane,
            "side": "buy",
            "exit_side": exit_side,
            "fill_price": fill_price,
            "pnl_bp": round(pnl_bp, 2),
            "pnl_jpy": round(pnl_jpy, 1),
            "is_win": (pnl_bp > 0),
            "exit_reason": reason,
        }
        _append(LEDGER_PATH, row)
        hist.append(row)
        _append(AUDIT_PATH, {"event": "EXIT", "ts": _iso(), "data": row})
        icon = "💰" if pnl_bp > 0 else "⚡"
        _log(f"[{lane}] {icon} EXIT {reason} pnl={pnl_bp:+.2f}bp ({pnl_jpy:+.1f}円)")

    def _tick_pair(self, snap: Any, now: float) -> None:
        m = self._extract_metrics(snap, now)
        mid = float(snap.mid_price or m["mid_price"])

        common = dict(
            mid_price=mid,
            best_bid=float(snap.best_bid or 0.0),
            best_ask=float(snap.best_ask or 0.0),
            taker_vol_bid=float(snap.taker_volume_bid or 0.0),
            taker_vol_ask=float(snap.taker_volume_ask or 0.0),
            bid_depth_1=float(snap.bid_depth_1 or 0.0),
            ask_depth_1=float(snap.ask_depth_1 or 0.0),
            now=now,
        )

        # -------------------------------------------------------------
        # 1. LANE 3: TF2B_WOBI2 (Next-Gen Predictive Model)
        # -------------------------------------------------------------
        # 1a. Exit Evaluation if in position
        if self.wobi2.position_side:
            side = self.wobi2.position_side
            entry = self.wobi2.entry_price
            last_entry_ts = float(self.wobi2.trades_history[-1].get("ts") or now) if self.wobi2.trades_history else now
            hold_sec = now - last_entry_ts
            should_exit, reason, is_harvest = self._eval_wobi2_position_exit(side, entry, mid, hold_sec, m)
            if should_exit:
                gross_bp = (mid / entry - 1.0) * 1e4 if side == "buy" else (1.0 - mid / entry) * 1e4
                pnl_jpy = self.wobi2._yen(gross_bp)
                exit_type = "fast_harvest" if is_harvest else "adverse_cut"
                self._execute_exit("TF2B_WOBI2", self.wobi2, mid, gross_bp, pnl_jpy, reason, exit_type, now)
        else:
            # 1b. Check Autonomous Preemptive Entry (WOBI2独自先読み)
            preempt_ok, preempt_reason = self._eval_wobi2_entry("buy", m, is_preemptive=True)
            if preempt_ok and now >= self.wobi2_rejection_cooldown_until:
                self.stats["signals_wobi2"] += 1
                self.stats["wobi2_autonomous_entries"] += 1
                self._execute_entry("TF2B_WOBI2", self.wobi2, "buy", snap, now, f"AUTONOMOUS_PREEMPTIVE ({preempt_reason})", m)
                self.wobi2_last_signal_ts = now

        # -------------------------------------------------------------
        # 2. RUN NORMAL TF2BP ENGINE TICKS
        # -------------------------------------------------------------
        res_ctrl = self.ctrl.on_tick(**common)
        res_wobi1 = self.wobi1.on_tick(**common)
        res_wobi2 = self.wobi2.on_tick(**common)

        # -------------------------------------------------------------
        # 3. CTRL EXECUTION (Unfiltered baseline)
        # -------------------------------------------------------------
        act_c = res_ctrl.get("action", "hold")
        if act_c in ("buy", "sell") and not self.ctrl.position_side:
            self.stats["signals_ctrl"] += 1
            fill = float(res_ctrl.get("entry_price") or mid)
            self.ctrl.record_trade(act_c, fill, 0.0, mid_price=mid)
            _log(f"[TF2BP_CTRL] ENTRY {act_c.upper()} @ {fill:,.0f} ({res_ctrl.get('reason')})")
        elif act_c in ("exit", "cancel") and self.ctrl.position_side:
            pnl = float(res_ctrl.get("pnl") or 0.0)
            reason = str(res_ctrl.get("reason") or act_c)
            last = self.ctrl.trades_history[-1] if self.ctrl.trades_history else {}
            pnl_bp = float(last.get("pnl_bp") or 0.0)
            self._execute_exit("TF2BP_CTRL", self.ctrl, mid, pnl_bp, pnl, reason, "normal_exit", now)

        # -------------------------------------------------------------
        # 4. TF2B_WOBI_v1 EXECUTION (Legacy WOBI Lane)
        # -------------------------------------------------------------
        if self.wobi1.position_side:
            # Check v1 early exit
            side = self.wobi1.position_side
            entry = self.wobi1.entry_price
            ubp = (mid / entry - 1.0) * 1e4 if side == "buy" else (1.0 - mid / entry) * 1e4
            self.wobi1_peak_bp = max(self.wobi1_peak_bp, ubp)
            # v1 exit rules
            should_v1_exit = False
            v1_exit_reason = ""
            v1_is_harvest = False
            if ubp >= 1.5 and (m["wobi"] < -0.15 or m["z_score"] < -1.0 or m["micro_dev_bp"] < 0.0):
                should_v1_exit = True
                v1_exit_reason = f"WOBI1_PROFIT_HARVEST (pnl={ubp:+.1f}bp)"
                v1_is_harvest = True
            elif ubp <= -2.0 or (ubp <= -1.0 and m["wobi"] < -0.15):
                should_v1_exit = True
                v1_exit_reason = f"WOBI1_ADVERSE_CUT (pnl={ubp:+.1f}bp)"
                v1_is_harvest = False

            if should_v1_exit:
                pnl_j = self.wobi1._yen(ubp)
                ex_type = "profit_harvest" if v1_is_harvest else "early_cut"
                self._execute_exit("TF2B_WOBI_v1", self.wobi1, mid, ubp, pnl_j, v1_exit_reason, ex_type, now)
            elif res_wobi1.get("action") in ("exit", "cancel"):
                pnl = float(res_wobi1.get("pnl") or 0.0)
                reason = str(res_wobi1.get("reason") or "exit")
                last = self.wobi1.trades_history[-1] if self.wobi1.trades_history else {}
                self._execute_exit("TF2B_WOBI_v1", self.wobi1, mid, float(last.get("pnl_bp") or 0.0), pnl, reason, "normal_exit", now)
        else:
            act_w1 = res_wobi1.get("action", "hold")
            if act_w1 in ("buy", "sell"):
                self.stats["signals_wobi1"] += 1
                w1_ok, w1_reason = self._eval_wobi1_entry(act_w1, m)
                if w1_ok:
                    self._execute_entry("TF2B_WOBI_v1", self.wobi1, act_w1, snap, now, f"TF2BP [WOBI1: {w1_reason}]", m)
                else:
                    self.stats["wobi1_rejected"] += 1

        # -------------------------------------------------------------
        # 5. TF2B_WOBI2 (TF2BP Signal Evaluation with Cluster Cooldown)
        # -------------------------------------------------------------
        if not self.wobi2.position_side:
            act_w2 = res_wobi2.get("action", "hold")
            if act_w2 in ("buy", "sell"):
                # Cluster tracking: if 30s since last wave, it is a new distinct cluster
                is_new_cluster = (now - self.wobi2_last_signal_ts >= 30.0)
                self.wobi2_last_signal_ts = now

                # If in cooldown from recent rejection of the same wave
                if now < self.wobi2_rejection_cooldown_until:
                    self.stats["cooldown_suppressed_wobi2"] += 1
                else:
                    self.stats["signals_wobi2"] += 1
                    if is_new_cluster:
                        self.stats["clusters_wobi2"] += 1

                    w2_ok, w2_reason = self._eval_wobi2_entry(act_w2, m, is_preemptive=False)
                    self._last_wobi2_verdict = {
                        "allowed": w2_ok,
                        "reason": w2_reason,
                        "metrics": {k: v for k, v in m.items() if not isinstance(v, list)},
                        "side": act_w2,
                        "ts": _iso(),
                    }

                    if w2_ok:
                        if is_new_cluster:
                            self.stats["clusters_allowed_wobi2"] += 1
                        self._execute_entry("TF2B_WOBI2", self.wobi2, act_w2, snap, now, f"TF2BP [WOBI2: {w2_reason}]", m)
                    else:
                        self.stats["wobi2_rejected"] += 1
                        if is_new_cluster:
                            self.stats["clusters_rejected_wobi2"] += 1
                        # Trigger 8秒間の連打抑制クールダウン
                        self.wobi2_rejection_cooldown_until = now + 8.0
                        _append(
                            AUDIT_PATH,
                            {
                                "event": "WOBI2_REJECT",
                                "ts": _iso(),
                                "data": {
                                    "side": act_w2,
                                    "reason": w2_reason,
                                    "metrics": {k: v for k, v in m.items() if not isinstance(v, list)},
                                },
                            },
                        )

    def _lane_block(self, name: str, strat: TF2BPStrategy, hist: List[Dict[str, Any]]) -> Dict[str, Any]:
        n = int(strat.total_trades)
        wr = (strat.win_trades / n) if n else 0.0
        ev = (strat.total_pnl_bp / n) if n else 0.0
        sd = _sharpe_dd(hist)
        s1 = _window_stats(hist, 1.0)
        s24 = _window_stats(hist, 24.0)
        return {
            "trades": n,
            "wins": int(strat.win_trades),
            "win_rate": round(wr, 4),
            "pnl_bp": round(float(strat.total_pnl_bp), 4),
            "pnl_jpy": round(float(strat.total_pnl), 2),
            "ev_bp": round(ev, 4),
            "sharpe": sd["sharpe"],
            "max_dd_bp": sd["max_dd_bp"],
            "position": strat.position_side or "FLAT",
            "stats_1h": s1,
            "stats_24h": s24,
        }

    def metrics(self) -> Dict[str, Any]:
        c = self._lane_block("TF2BP_CTRL", self.ctrl, self.hist_ctrl)
        w1 = self._lane_block("TF2B_WOBI_v1", self.wobi1, self.hist_wobi1)
        w2 = self._lane_block("TF2B_WOBI2", self.wobi2, self.hist_wobi2)

        # Comparisons
        delta_pnl_w2_vs_c = round(w2["pnl_bp"] - c["pnl_bp"], 3)
        delta_pnl_w2_vs_w1 = round(w2["pnl_bp"] - w1["pnl_bp"], 3)

        clusters_tot = self.stats["clusters_wobi2"]
        cluster_pass_rate = round(self.stats["clusters_allowed_wobi2"] / clusters_tot, 4) if clusters_tot > 0 else 0.0

        return {
            "ts_jst": _iso(),
            "model": "TF2B_WOBI2",
            "elapsed_hours": round((time.time() - self.t0) / 3600.0, 3),
            "market_source": self.market_source,
            "wire": "NO",
            "stack": "TF2BP × WOBI2 Predictive Microstructure (OFI Velocity + Preemptive Alpha + Wall Anchoring + Cluster Cooldown)",
            "TF2B_WOBI2": w2,
            "TF2B_WOBI_v1": w1,
            "TF2BP_CTRL": c,
            "compare": {
                "delta_pnl_w2_vs_ctrl_bp": delta_pnl_w2_vs_c,
                "delta_pnl_w2_vs_w1_bp": delta_pnl_w2_vs_w1,
                "delta_1h_w2_vs_ctrl_bp": round(w2["stats_1h"]["pnl_bp"] - c["stats_1h"]["pnl_bp"], 2),
                "delta_1h_w2_vs_w1_bp": round(w2["stats_1h"]["pnl_bp"] - w1["stats_1h"]["pnl_bp"], 2),
            },
            "gate_and_clusters": {
                "clusters_total": clusters_tot,
                "clusters_allowed": self.stats["clusters_allowed_wobi2"],
                "clusters_rejected": self.stats["clusters_rejected_wobi2"],
                "cluster_pass_rate": cluster_pass_rate,
                "cooldown_suppressed_spams": self.stats["cooldown_suppressed_wobi2"],
                "signals_wobi2": self.stats["signals_wobi2"],
                "wobi2_allowed": self.stats["wobi2_allowed"],
                "wobi2_rejected": self.stats["wobi2_rejected"],
                "autonomous_preemptive_entries": self.stats["wobi2_autonomous_entries"],
                "fast_harvests": self.stats["wobi2_fast_harvests"],
                "adverse_cuts": self.stats["wobi2_adverse_cuts"],
                "normal_exits": self.stats["wobi2_normal_exits"],
            },
            "latest_verdict": self._last_wobi2_verdict,
        }

    def save_state(self) -> None:
        m = self.metrics()
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(m, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(STATE_PATH)
        self.last_state_save = time.time()

    def send_discord_report(self, kind: str = "hourly") -> None:
        m = self.metrics()
        w2 = m["TF2B_WOBI2"]
        w1 = m["TF2B_WOBI_v1"]
        c = m["TF2BP_CTRL"]
        cmp = m["compare"]
        gc = m["gate_and_clusters"]

        title_map = {
            "start": "🚀 [START] TF2B_WOBI2 (次世代先読みマイクロストラクチャー) DryRun 開始",
            "hourly": f"⏱️ [HOURLY #{int(m['elapsed_hours'])}] TF2B_WOBI2 3レーン対比定期進捗レポート",
            "final": "🏁 [FINAL] TF2B_WOBI2 DryRun 停止レポート",
        }
        title = title_map.get(kind, f"📊 [REPORT] TF2B_WOBI2 {kind}")
        color = 0x2ECC71 if cmp["delta_pnl_w2_vs_ctrl_bp"] >= 0 else 0xE67E22

        fields = [
            {
                "name": "⏱️ 直近 1時間 成績 (1h Stats - 3レーン対比)",
                "value": (
                    f"• **WOBI2 (新先読み)**: **`{w2['stats_1h']['pnl_bp']:+.2f} bp`** ({w2['stats_1h']['pnl_jpy']:+.1f}円) | "
                    f"勝率: `{w2['stats_1h']['win_rate_pct']:.1f}%` ({w2['stats_1h']['win_trades']}/{w2['stats_1h']['total_trades']})\n"
                    f"• **WOBI1 (旧門番)**: `{w1['stats_1h']['pnl_bp']:+.2f} bp` ({w1['stats_1h']['pnl_jpy']:+.1f}円) | "
                    f"勝率: `{w1['stats_1h']['win_rate_pct']:.1f}%` ({w1['stats_1h']['win_trades']}/{w1['stats_1h']['total_trades']})\n"
                    f"• **CTRL (無選別)**: `{c['stats_1h']['pnl_bp']:+.2f} bp` ({c['stats_1h']['pnl_jpy']:+.1f}円) | "
                    f"勝率: `{c['stats_1h']['win_rate_pct']:.1f}%` ({c['stats_1h']['win_trades']}/{c['stats_1h']['total_trades']})\n"
                    f"• **1h 改善幅**: vs CTRL: **`{cmp['delta_1h_w2_vs_ctrl_bp']:+.2f} bp`** | vs WOBI1: **`{cmp['delta_1h_w2_vs_w1_bp']:+.2f} bp`**"
                ),
                "inline": False,
            },
            {
                "name": "📊 24時間 累積 成績 (24h Stats)",
                "value": (
                    f"• **WOBI2 (新先読み)**: **`{w2['stats_24h']['pnl_bp']:+.2f} bp`** ({w2['stats_24h']['pnl_jpy']:+.1f}円) | "
                    f"勝率: `{w2['stats_24h']['win_rate_pct']:.1f}%` ({w2['stats_24h']['win_trades']}/{w2['stats_24h']['total_trades']}) | MaxDD: `{w2['stats_24h']['max_dd_bp']:.1f}bp`\n"
                    f"• **WOBI1 (旧門番)**: `{w1['stats_24h']['pnl_bp']:+.2f} bp` ({w1['stats_24h']['pnl_jpy']:+.1f}円) | "
                    f"勝率: `{w1['stats_24h']['win_rate_pct']:.1f}%` ({w1['stats_24h']['win_trades']}/{w1['stats_24h']['total_trades']}) | MaxDD: `{w1['stats_24h']['max_dd_bp']:.1f}bp`\n"
                    f"• **CTRL (無選別)**: `{c['stats_24h']['pnl_bp']:+.2f} bp` ({c['stats_24h']['pnl_jpy']:+.1f}円) | "
                    f"勝率: `{c['stats_24h']['win_rate_pct']:.1f}%` ({c['stats_24h']['win_trades']}/{c['stats_24h']['total_trades']}) | MaxDD: `{c['stats_24h']['max_dd_bp']:.1f}bp`\n"
                    f"• **24h 改善幅**: vs CTRL: **`{cmp['delta_pnl_w2_vs_ctrl_bp']:+.2f} bp`** | vs WOBI1: **`{cmp['delta_pnl_w2_vs_w1_bp']:+.2f} bp`**"
                ),
                "inline": False,
            },
            {
                "name": "🎯 WOBI2 局面通過率＆シグナル品質 (連打抑制済)",
                "value": (
                    f"• **独立局面数**: `{gc['clusters_total']}` 局面 (波)\n"
                    f"• **通過局面数**: `{gc['clusters_allowed']}` 局面 (**通過率 `{gc['cluster_pass_rate']*100:.1f}%`**)\n"
                    f"• **ブロック局面**: `{gc['clusters_rejected']}` 局面 (毒性回避)\n"
                    f"• **連打抑制カット**: `{gc['cooldown_suppressed_spams']}` 回 (同一悪局面の無駄連打を排除)\n"
                    f"• **先読み自律参入**: `{gc['autonomous_preemptive_entries']}` 件 (10s足確定前エントリー)"
                ),
                "inline": True,
            },
            {
                "name": "⚡ エグジット実行内訳",
                "value": (
                    f"• **高速利確 (Fast Harvest)**: `{gc['fast_harvests']}` 件 (1〜3sピーク回収)\n"
                    f"• **タイト損切り (Adverse Cut)**: `{gc['adverse_cuts']}` 件 (-1.8bpリミット)\n"
                    f"• **通常決済 (Normal Exit)**: `{gc['normal_exits']}` 件\n"
                    f"• WOBI2 ポジション: `{w2['position']}`\n"
                    f"• CTRL ポジション: `{c['position']}`"
                ),
                "inline": True,
            },
        ]

        payload = {
            "username": "TF2B_WOBI2 Reporter",
            "embeds": [
                {
                    "title": title,
                    "description": (
                        "**TF2B_WOBI2: 次世代先読みマイクロストラクチャーモデル**\n"
                        "「OFI板変化速度」＋「壁崩壊先読み」＋「シグナル連打抑制クールダウン」＋「1〜3秒高速利確」を実測中。"
                    ),
                    "color": color,
                    "fields": fields,
                    "footer": {
                        "text": f"Antigravity Quants · TF2B_WOBI2 · {m['ts_jst']}",
                    },
                }
            ],
        }

        try:
            req = urllib.request.Request(
                DISCORD_WEBHOOK_URL,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                _log(f"[DISCORD] {kind} report sent (HTTP {resp.status})")
        except Exception as exc:
            _log(f"[DISCORD] Warning: Failed to send report: {exc}")

    def run(self) -> int:
        _log("=== TF2B_WOBI2 DryRun START (WIRE=NO) ===")
        _log(f"Market source: {self.market_source} | Report interval: {self.report_interval_sec:.0f}s")
        PID_PATH.write_text(f"{os.getpid()}\n", encoding="utf-8")

        self.feed.start()
        self.save_state()
        self.send_discord_report("start")

        last_snap = None
        try:
            while self.running:
                now = time.time()
                try:
                    snap = self.feed.get(timeout=self.interval_sec)
                except Exception:
                    time.sleep(self.interval_sec)
                    continue

                if snap is not None:
                    last_snap = snap
                if last_snap is None:
                    time.sleep(0.2)
                    continue

                best_b = getattr(last_snap, "best_bid", None)
                best_a = getattr(last_snap, "best_ask", None)
                if not best_b or not best_a:
                    time.sleep(0.1)
                    continue

                self._tick_pair(last_snap, now)

                # Periodic state save (every 10s)
                if now - self.last_state_save >= 10.0:
                    self.save_state()

                # Hourly report
                if now - self.last_report >= self.report_interval_sec:
                    self.send_discord_report("hourly")
                    self.last_report = now

                time.sleep(self.interval_sec)
        except KeyboardInterrupt:
            _log("Stopped by operator (SIGINT)")
        except Exception as exc:
            _log(f"Fatal loop exception: {exc}")
            import traceback

            traceback.print_exc()
            return 1
        finally:
            self.send_discord_report("final")
            self.save_state()
            try:
                self.feed.stop()
            except Exception:
                pass
            if PID_PATH.exists():
                PID_PATH.unlink(missing_ok=True)
            _log("=== TF2B_WOBI2 DryRun STOPPED ===")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="TF2B_WOBI2 DryRun (WIRE=NO)")
    parser.add_argument("--interval", type=float, default=1.0, help="Tick interval in seconds")
    parser.add_argument("--report-interval", type=float, default=3600.0, help="Discord report interval in seconds")
    parser.add_argument("--source", type=str, default="shared_feeder", help="Market source (shared_feeder/live)")
    args = parser.parse_args()

    runner = TF2BWobi2DryRun(
        interval_sec=args.interval,
        report_interval_sec=args.report_interval,
        market_source=args.source,
    )

    def _sig_handler(signum, _frame):
        _log(f"Received signal {signum}, exiting gracefully...")
        runner.stop()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    return runner.run()


if __name__ == "__main__":
    sys.exit(main())
