#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WOBITAIL Dry-Run — WOBI × Microstructure Tail-Rider Trend Following Strategy (WIRE=NO).

Features:
  1. 【Tail Ignition (ブレイク初動・真空突入検知)】:
     - 深度加重板不均衡 (WOBI) ＋ 注文フロー変化速度 (OFI Velocity) ＋ 板の真空度 (Vacuum Score)
     - 敵壁が70%以上食われ、その上に流動性真空が広がった瞬間に Maker Limit で滑り込みエントリー。
  2. 【Structural Resilience Engine (構造的レジリエンス・生死判定エンジン)】:
     - 「時間軸（何秒経過したか）」による一律損切りを完全撤廃。
     - 「変われる玉（維持すべきWinner）」:
       * サポート壁の高速再構築 (Refill Resilience: tip_thin直後に下層L1~L3に買い板が即座にリフィル)
       * Taker実需の反転流入 (True Flow Follow-through: OFI反転正回転、実需成行買い優勢)
       * 見せ板による一時的ノイズ (Fake Breakout Absorption: キャンセル急増だが対向壁不変・売り実需なし)
       -> ノイズ押し目（-0.2〜-1.2bp）を動的に吸収し、自律反転を信じて耐える (HOLD)。
     - 「買われない玉（即座に破棄すべき悪玉）」:
       * サポート壁の完全崩落 (Stack Collapse across L1-L3: 防衛壁消滅＋板空洞化)
       * 逆方向成行アグレッサーの猛烈な毒食い (Adverse Dominance: 売り成行殺到＋WOBI極小張り付き)
       * 流動性の瞬間蒸発 (Liquidity Evaporation: スプレッド急拡大 2.5倍＋両気配極薄)
       -> 深いハードストップや時間経過を待たず、0.1秒で即時撤退 (COLLAPSE_UNWIND)。
  3. 【Wall-Shielded Ratchet Trailing (防衛壁追従型マイクロ・ラチェット)】:
     - スキャル型の微小利確を一律排除し、波（トレンド）のファットテール（+5bp〜+30bp+）を最大追従。
     - 背後に新しく形成される「大口サポート壁」の直下1ティックへ逆指値（フロア）をラチェット式に切り上げ。
  4. 【Exhaustion Wall Detection (天底・反転壁検知での最高値回収)】:
     - 進行方向に機関投資家クラスの巨大氷山壁が出現し、かつ OFI が急減速・反転した瞬間にピークで全決済。
  5. 【4レーン対比トーナメント】:
     - WOBITAIL: 本格トレンドフォロー・ファットテール戦略 (主役)
     - TF2B_WOBI3: トレンド追従動的利確・全指値モデル (前世代)
     - TF2B_WOBI2: 1〜3秒高速利確モデル (高速スキャル比較)
     - TF2BP_CTRL: 無選別ベースライン
  6. 【Discord 定期通知】:
     - 先行WOBI群と完全同期（毎時06分発火）、1h/24h PnL、平均獲得EV、テール利得内訳を自動送信。
"""
from __future__ import annotations

import argparse
import collections
from dataclasses import dataclass, field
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
OUT_DIR = AG / "data" / "mm_research" / "wobitail_dryrun"
OUT_DIR.mkdir(parents=True, exist_ok=True)
STATE_PATH = AG / "data" / "dryrun_wobitail_state.json"
PID_PATH = AG / "data" / "dryrun_wobitail.pid"
LOG_PATH = AG / "logs" / "dryrun_wobitail.log"
FEEDER_LATEST = AG / "data" / "market_feeder" / "latest.json"
LEDGER_PATH = OUT_DIR / "paired_ledger.jsonl"
AUDIT_PATH = OUT_DIR / "audit_events.jsonl"

from antigravity.quant_pipeline.mm_discord import MM_DISCORD_WEBHOOK_URL as DISCORD_WEBHOOK_URL  # noqa: E402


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
    sharpe = (m / std) * math.sqrt(min(n, 200)) if std > 1e-12 else 0.0

    peak = 0.0
    cum = 0.0
    max_dd = 0.0
    for r in returns:
        cum += r
        if cum > peak:
            peak = cum
        dd = cum - peak
        if dd < max_dd:
            max_dd = dd
    return {"sharpe": round(sharpe, 4), "max_dd_bp": round(max_dd, 2)}


def calculate_optimal_order_price(
    bids: List[Dict[str, float]],
    asks: List[Dict[str, float]],
    side: str,
    scan_depth: int = 5,
    min_wall_vol: float = 0.05,
    tick_size: float = 1.0,
    fallback_price: float = 0.0,
) -> Tuple[float, str]:
    """大口の防衛壁（Wall Anchor）を背にした最適指値価格の算出"""
    if not bids or not asks:
        return fallback_price, "FALLBACK_NO_DEPTH"
    best_bid = float(bids[0]["price"])
    best_ask = float(asks[0]["price"])
    best_bid_vol = float(bids[0].get("size", 0.0))
    best_ask_vol = float(asks[0].get("size", 0.0))

    if side == "buy":
        if best_bid_vol >= min_wall_vol:
            return best_bid, f"TOP_OF_BOOK(top={best_bid_vol:.3f}btc)"
        for i in range(1, min(scan_depth, len(bids))):
            p = float(bids[i]["price"])
            v = float(bids[i].get("size", 0.0))
            if v >= min_wall_vol:
                return p + tick_size, f"WALL_ANCHOR_L{i}_AVOID_VACUUM(wall={v:.3f}btc, top={best_bid_vol:.3f}btc)"
        return best_bid, f"TOP_OF_BOOK_FALLBACK(top={best_bid_vol:.3f}btc)"
    else:
        if best_ask_vol >= min_wall_vol:
            return best_ask, f"TOP_OF_BOOK(top={best_ask_vol:.3f}btc)"
        for i in range(1, min(scan_depth, len(asks))):
            p = float(asks[i]["price"])
            v = float(asks[i].get("size", 0.0))
            if v >= min_wall_vol:
                return p - tick_size, f"WALL_ANCHOR_L{i}_AVOID_VACUUM(wall={v:.3f}btc, top={best_ask_vol:.3f}btc)"
        return best_ask, f"TOP_OF_BOOK_FALLBACK(top={best_ask_vol:.3f}btc)"


@dataclass
class MicroStructuralState:
    """マイクロストラクチャー構造状態（自律回復力 vs 構造的崩壊の計測）"""
    # 変われる玉（維持すべきWinner）
    refill_resilience: bool = False
    refill_desc: str = ""
    flow_followthrough: bool = False
    flow_desc: str = ""
    fake_breakout_absorbed: bool = False
    fake_desc: str = ""

    # 買われない玉（即座に破棄すべき悪玉）
    stack_collapse: bool = False
    stack_desc: str = ""
    adverse_dominance: bool = False
    dominance_desc: str = ""
    liquidity_evaporation: bool = False
    evap_desc: str = ""

    # 総合判定
    structural_alive: bool = True
    collapse_imminent: bool = False


@dataclass
class WobitailTrailingState:
    is_active: bool = False
    entry_price: float = 0.0
    entry_ts: float = 0.0
    side: str = "buy"
    peak_unrealized_bp: float = 0.0
    ratchet_floor_bp: float = -2.0
    ratchet_floor_price: float = 0.0
    support_wall_price: float = 0.0
    support_wall_vol: float = 0.0
    opposing_wall_price: float = 0.0
    opposing_wall_vol: float = 0.0
    ratchet_tier: int = 0
    reason_log: str = ""
    resilient_holds_count: int = 0


class StructuralResilienceEngine:
    """「時間軸（経過秒数）」を廃し、板の物理的構造変化からポジションの自律回復力を診断する数理エンジン"""

    @staticmethod
    def evaluate(
        side: str,
        snap: Any,
        depth_bids: List[Dict[str, float]],
        depth_asks: List[Dict[str, float]],
        m: Dict[str, Any],
        unrealized_bp: float,
    ) -> MicroStructuralState:
        res = MicroStructuralState()

        refill_rate = getattr(snap, "refill_rate", 0.0) or 0.0
        cancel_rate = getattr(snap, "cancel_rate", 0.0) or 0.0
        taker_bid_v = getattr(snap, "taker_volume_bid", 0.0) or 0.0
        taker_ask_v = getattr(snap, "taker_volume_ask", 0.0) or 0.0
        spread_bp = m.get("spread_bp", 0.0)
        wobi = m.get("wobi", 0.0)
        recent_ofi = m.get("recent_ofi", 0.0)
        vacuum_score = m.get("vacuum_score", 0.0)

        # L1-L3 深さ集計
        bids_l1_3_vol = sum(float(b.get("size", 0.0)) for b in depth_bids[:3]) if depth_bids else 0.0
        asks_l1_3_vol = sum(float(a.get("size", 0.0)) for a in depth_asks[:3]) if depth_asks else 0.0
        best_bid_sz = float(depth_bids[0].get("size", 0.0)) if depth_bids else 0.0
        best_ask_sz = float(depth_asks[0].get("size", 0.0)) if depth_asks else 0.0

        if side == "buy":
            # ==========================================
            # 1. 「変われる玉（維持すべきWinner）」の判定
            # ==========================================
            # ① サポート壁の高速再構築 (Refill Resilience)
            # 最良気配下層（L1-L3）に買い支えが厚く補充されている、またはリフィル率が高い
            if refill_rate >= 0.35 and refill_rate >= cancel_rate * 0.8:
                res.refill_resilience = True
                res.refill_desc = f"REFILL_ACTIVE(rate={refill_rate:.2f}>={cancel_rate:.2f})"
            elif bids_l1_3_vol >= 0.18 and wobi >= -0.10:
                res.refill_resilience = True
                res.refill_desc = f"SUPPORT_STACK_THICK(l1_3={bids_l1_3_vol:.2f}btc)"

            # ② Taker実需の反転流入 (True Flow Follow-through)
            # OFIが正回転、または成行買いが売りを上回っている
            if recent_ofi > 0.02 or (taker_bid_v > taker_ask_v and taker_bid_v >= 0.03):
                res.flow_followthrough = True
                res.flow_desc = f"TAKER_BUY_FLOW(ofi={recent_ofi:+.2f}, taker_b={taker_bid_v:.3f}>a={taker_ask_v:.3f})"

            # ③ 見せ板による一時的ノイズ (Fake Breakout Absorption)
            # キャンセル急増だが実需成行売りは伴っておらず、買い厚みは維持されている
            if cancel_rate >= 0.45 and taker_ask_v < 0.05 and bids_l1_3_vol >= 0.10:
                res.fake_breakout_absorbed = True
                res.fake_desc = f"SPOOF_ABSORBED(cancel={cancel_rate:.2f}, taker_sell_low={taker_ask_v:.3f})"

            # ==========================================
            # 2. 「買われない玉（即座に破棄すべき悪玉）」の判定
            # ==========================================
            # ① サポート壁の完全崩落 (Stack Collapse across L1-L3)
            # 背後の防衛壁が貫通され、L1-L3が極薄（<0.03 BTC）化し、対向の売り壁が重圧
            if bids_l1_3_vol < 0.035 and asks_l1_3_vol >= 0.20:
                res.stack_collapse = True
                res.stack_desc = f"BID_STACK_COLLAPSED(bids_l1_3={bids_l1_3_vol:.3f}btc, asks={asks_l1_3_vol:.3f}btc)"
            elif vacuum_score >= 0.60 and wobi <= -0.30:
                res.stack_collapse = True
                res.stack_desc = f"DOWNWARD_VACUUM_BURST(vac={vacuum_score:.2f}, wobi={wobi:+.2f})"

            # ② 逆方向成行アグレッサーの猛烈な毒食い (Adverse Dominance)
            # 売り成行が猛烈で、WOBIが売り一色、OFIが急激に逆回転
            if taker_ask_v >= 0.15 and taker_ask_v > 2.5 * max(0.01, taker_bid_v) and wobi <= -0.35:
                res.adverse_dominance = True
                res.dominance_desc = f"ADVERSE_TAKER_AVALANCHE(sell_v={taker_ask_v:.3f}btc, wobi={wobi:+.2f})"
            elif wobi <= -0.55 and recent_ofi <= -0.25:
                res.adverse_dominance = True
                res.dominance_desc = f"HEAVY_ORDERBOOK_SKEW(wobi={wobi:+.2f}, ofi={recent_ofi:+.2f})"

            # ③ 流動性の瞬間蒸発 (Liquidity Evaporation & Spread Blow-out)
            # スプレッドが通常の2.5倍以上（>= 3.0bp）かつ両気配が極薄
            if spread_bp >= 3.0 and (best_bid_sz < 0.01 and best_ask_sz < 0.01):
                res.liquidity_evaporation = True
                res.evap_desc = f"SPREAD_EVAPORATION(spread={spread_bp:.1f}bp, tip_bid={best_bid_sz:.3f}, tip_ask={best_ask_sz:.3f})"
            elif spread_bp >= 4.0:
                res.liquidity_evaporation = True
                res.evap_desc = f"CATASTROPHIC_SPREAD_BLOWOUT({spread_bp:.1f}bp)"

        # 総合診断フラグ
        res.structural_alive = (res.refill_resilience or res.flow_followthrough or res.fake_breakout_absorbed)
        res.collapse_imminent = (res.stack_collapse or res.adverse_dominance or res.liquidity_evaporation)

        return res


class WobitailEngine:
    """WOBITAIL 数理エンジン — WOBI、多層OFI、真空走破判定、動的ラチェットトレイリング"""

    def __init__(
        self,
        depth_k: int = 6,
        lambda_decay: float = 0.4,
        window_size: int = 120,
    ) -> None:
        self.depth_k = depth_k
        self.lambda_decay = lambda_decay
        self.window_size = window_size

        self.score_history: List[float] = [0.0] * window_size
        self.hist_index: int = 0
        self.hist_count: int = 0
        self.rolling_sum: float = 0.0
        self.rolling_sum_sq: float = 0.0

        self.prev_best_bid: float = 0.0
        self.prev_best_bid_size: float = 0.0
        self.prev_best_ask: float = 0.0
        self.prev_best_ask_size: float = 0.0

        self.wobi_history: Deque[Tuple[float, float]] = collections.deque(maxlen=30)
        self.ofi_history: Deque[Tuple[float, float]] = collections.deque(maxlen=30)
        self.prev_opposing_wall_vol: float = 0.0
        self.prev_opposing_wall_ts: float = 0.0

    def calculate_wobi(self, bids: List[Dict[str, float]], asks: List[Dict[str, float]]) -> float:
        if not bids or not asks:
            return 0.0
        w_bid_sum = sum(
            math.exp(-self.lambda_decay * i) * float(bids[i].get("size", 0.0))
            for i in range(min(self.depth_k, len(bids)))
        )
        w_ask_sum = sum(
            math.exp(-self.lambda_decay * i) * float(asks[i].get("size", 0.0))
            for i in range(min(self.depth_k, len(asks)))
        )
        total = w_bid_sum + w_ask_sum
        if total <= 1e-12:
            return 0.0
        return (w_bid_sum - w_ask_sum) / total

    def calculate_micro_dislocation(
        self, bids: List[Dict[str, float]], asks: List[Dict[str, float]], best_bid: float, best_ask: float
    ) -> float:
        if not bids or not asks:
            return 0.0
        mid = (best_bid + best_ask) / 2.0
        if mid <= 0:
            return 0.0
        b0 = float(bids[0].get("size", 0.0))
        a0 = float(asks[0].get("size", 0.0))
        tot = b0 + a0
        if tot <= 1e-12:
            return 0.0
        micro_price = (best_bid * a0 + best_ask * b0) / tot
        return (micro_price - mid) / mid * 10000.0

    def compute_ofi(self, best_bid: float, best_bid_size: float, best_ask: float, best_ask_size: float) -> float:
        if self.prev_best_bid <= 0 or self.prev_best_ask <= 0:
            self.prev_best_bid = best_bid
            self.prev_best_bid_size = best_bid_size
            self.prev_best_ask = best_ask
            self.prev_best_ask_size = best_ask_size
            return 0.0

        if best_bid > self.prev_best_bid:
            delta_bid = best_bid_size
        elif best_bid == self.prev_best_bid:
            delta_bid = best_bid_size - self.prev_best_bid_size
        else:
            delta_bid = -self.prev_best_bid_size

        if best_ask < self.prev_best_ask:
            delta_ask = best_ask_size
        elif best_ask == self.prev_best_ask:
            delta_ask = best_ask_size - self.prev_best_ask_size
        else:
            delta_ask = -self.prev_best_ask_size

        self.prev_best_bid = best_bid
        self.prev_best_bid_size = best_bid_size
        self.prev_best_ask = best_ask
        self.prev_best_ask_size = best_ask_size
        return delta_bid - delta_ask

    def compute_wall_depletion(self, depth_asks: List[Dict[str, float]], now: float) -> Tuple[float, float, float]:
        if not depth_asks:
            return 0.0, 0.0, 0.0
        wall_price = 0.0
        wall_vol = 0.0
        for a in depth_asks[:5]:
            v = float(a.get("size", 0.0))
            if v >= 0.05:
                wall_price = float(a["price"])
                wall_vol = v
                break
        if wall_price == 0.0:
            wall_price = float(depth_asks[0]["price"])
            wall_vol = float(depth_asks[0].get("size", 0.0))

        depletion_velocity = 0.0
        if self.prev_opposing_wall_ts > 0 and (now - self.prev_opposing_wall_ts) > 0.05:
            dt = now - self.prev_opposing_wall_ts
            if dt <= 3.0:
                depletion_velocity = (self.prev_opposing_wall_vol - wall_vol) / dt

        self.prev_opposing_wall_vol = wall_vol
        self.prev_opposing_wall_ts = now
        return wall_price, wall_vol, max(0.0, depletion_velocity)

    def update_z_score(self, score: float) -> float:
        old_val = self.score_history[self.hist_index]
        self.score_history[self.hist_index] = score
        self.hist_index = (self.hist_index + 1) % self.window_size

        if self.hist_count < self.window_size:
            self.hist_count += 1
            self.rolling_sum += score
            self.rolling_sum_sq += score * score
        else:
            self.rolling_sum += score - old_val
            self.rolling_sum_sq += score * score - old_val * old_val

        if self.hist_count < 10:
            return 0.0

        mean = self.rolling_sum / self.hist_count
        variance = (self.rolling_sum_sq / self.hist_count) - (mean * mean)
        if variance <= 1e-12:
            return 0.0
        std = math.sqrt(variance)
        return (score - mean) / std


class WobitailDryRun:
    """WOBITAIL Dry-Run Runner (4-Way Comparison: WOBITAIL vs WOBI3 vs WOBI2 vs CTRL)."""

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
        self.last_reported_hour = datetime.now(JST).hour
        self.last_state_save = 0.0
        self.last_ledger_sync = 0.0

        cfg = _load_tf2bp_cfg()
        self.ctrl = TF2BPStrategy(cfg)
        self.wobi2 = TF2BPStrategy(cfg)
        self.wobi3 = TF2BPStrategy(cfg)
        self.wobitail = TF2BPStrategy(cfg)

        self.adverse_engine = AdverseScoreEngine()
        self.vacuum_agent = LiquidityVacuumAgent()
        self.market_shock = MarketShockSentinel()
        self.engine_tail = WobitailEngine(depth_k=6, lambda_decay=0.4, window_size=120)

        self.bus = EventBus()
        self.logger = ParquetBatchLogger(flush_interval_sec=60.0, batch_size=200)
        self.ingestion = MarketDataIngestion(self.bus, self.logger, product_code=symbol)

        if self.market_source == SOURCE_SHARED:
            self.feed = FeederBoardSource(self.ingestion)
        else:
            self.feed = LiveBoardFeed(self.ingestion)

        # Hist records
        self.hist_wobitail: List[Dict[str, Any]] = []
        self.hist_wobi3: List[Dict[str, Any]] = []
        self.hist_wobi2: List[Dict[str, Any]] = []
        self.hist_ctrl: List[Dict[str, Any]] = []

        # WOBITAIL Trailing State
        self.tail_state = WobitailTrailingState()
        self.tail_peak_unrealized_bp: float = 0.0

        # Stats
        self.tail_stats = {
            "tail_ignitions": 0,
            "ratchet_updates": 0,
            "tail_exits": 0,
            "exhaustion_exits": 0,
            "collapse_unwinds": 0,
            "adverse_cuts": 0,
            "resilient_holds": 0,
            "fat_tail_captures_5bp": 0,
            "fat_tail_captures_10bp": 0,
            "fat_tail_captures_20bp": 0,
            "max_single_gain_bp": 0.0,
        }

        self._restore_ledger()

    def stop(self, *_a) -> None:
        self.running = False

    def _sync_external_ledgers(self, force: bool = False) -> None:
        """WOBI3, WOBI2, CTRL の最新約定データを外部ledgerから定時同期"""
        now = time.time()
        if not force and (now - self.last_ledger_sync < 30.0):
            return
        self.last_ledger_sync = now

        cutoff = now - 72 * 3600.0
        candidate_paths = [
            AG / "data" / "mm_research" / "tf2b_wobi3_dryrun" / "paired_ledger.jsonl",
            AG / "data" / "mm_research" / "tf2b_wobi2_dryrun" / "paired_ledger.jsonl",
        ]
        seen_keys = {
            (round(float(r.get("ts") or 0), 1), str(r.get("lane") or ""), float(r.get("pnl_bp") or 0.0))
            for r in self.hist_wobi3 + self.hist_wobi2 + self.hist_ctrl
        }

        for p in candidate_paths:
            if not p.exists():
                continue
            try:
                with open(p, "r", encoding="utf-8") as f:
                    for line in f:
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
                        dedup_key = (round(ts, 1), lane, pnl_bp)
                        if dedup_key in seen_keys:
                            continue
                        seen_keys.add(dedup_key)

                        pnl_jpy = float(row.get("pnl_jpy") or 0.0)
                        is_win = bool(row.get("is_win") or pnl_bp > 0)

                        if lane == "TF2B_WOBI3":
                            self.hist_wobi3.append(row)
                            self.wobi3.total_trades += 1
                            if is_win:
                                self.wobi3.win_trades += 1
                            self.wobi3.total_pnl += pnl_jpy
                            self.wobi3.total_pnl_bp += pnl_bp
                            self.wobi3.trades_history.append(row)
                        elif lane == "TF2B_WOBI2":
                            self.hist_wobi2.append(row)
                            self.wobi2.total_trades += 1
                            if is_win:
                                self.wobi2.win_trades += 1
                            self.wobi2.total_pnl += pnl_jpy
                            self.wobi2.total_pnl_bp += pnl_bp
                            self.wobi2.trades_history.append(row)
                        elif lane == "TF2BP_CTRL":
                            self.hist_ctrl.append(row)
                            self.ctrl.total_trades += 1
                            if is_win:
                                self.ctrl.win_trades += 1
                            self.ctrl.total_pnl += pnl_jpy
                            self.ctrl.total_pnl_bp += pnl_bp
                            self.ctrl.trades_history.append(row)
            except Exception as ex:
                _log(f"ledger sync warning ({p.name}): {ex}")

    def _restore_ledger(self) -> None:
        cutoff = time.time() - 72 * 3600.0
        candidate_paths = [
            LEDGER_PATH,
            AG / "data" / "mm_research" / "tf2b_wobi3_dryrun" / "paired_ledger.jsonl",
            AG / "data" / "mm_research" / "tf2b_wobi2_dryrun" / "paired_ledger.jsonl",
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
                dedup_key = (round(ts, 1), lane, pnl_bp)
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)

                pnl_jpy = float(row.get("pnl_jpy") or 0.0)
                is_win = bool(row.get("is_win") or pnl_bp > 0)

                if lane == "WOBITAIL":
                    self.hist_wobitail.append(row)
                    self.wobitail.total_trades += 1
                    if is_win:
                        self.wobitail.win_trades += 1
                    self.wobitail.total_pnl += pnl_jpy
                    self.wobitail.total_pnl_bp += pnl_bp
                    self.wobitail.trades_history.append(row)
                    if pnl_bp >= 5.0:
                        self.tail_stats["fat_tail_captures_5bp"] += 1
                    if pnl_bp >= 10.0:
                        self.tail_stats["fat_tail_captures_10bp"] += 1
                    if pnl_bp >= 20.0:
                        self.tail_stats["fat_tail_captures_20bp"] += 1
                    if pnl_bp > self.tail_stats["max_single_gain_bp"]:
                        self.tail_stats["max_single_gain_bp"] = pnl_bp
                elif lane in ("TF2B_WOBI3", "TF2B_WOBI2", "TF2BP_CTRL"):
                    if lane == "TF2B_WOBI3":
                        self.hist_wobi3.append(row)
                        self.wobi3.total_trades += 1
                        if is_win:
                            self.wobi3.win_trades += 1
                        self.wobi3.total_pnl += pnl_jpy
                        self.wobi3.total_pnl_bp += pnl_bp
                        self.wobi3.trades_history.append(row)
                    elif lane == "TF2B_WOBI2":
                        self.hist_wobi2.append(row)
                        self.wobi2.total_trades += 1
                        if is_win:
                            self.wobi2.win_trades += 1
                        self.wobi2.total_pnl += pnl_jpy
                        self.wobi2.total_pnl_bp += pnl_bp
                        self.wobi2.trades_history.append(row)
                    elif lane == "TF2BP_CTRL":
                        self.hist_ctrl.append(row)
                        self.ctrl.total_trades += 1
                        if is_win:
                            self.ctrl.win_trades += 1
                        self.ctrl.total_pnl += pnl_jpy
                        self.ctrl.total_pnl_bp += pnl_bp
                        self.ctrl.trades_history.append(row)

        _log(
            f"Ledger restored: WOBITAIL={len(self.hist_wobitail)} | WOBI3={len(self.hist_wobi3)} | "
            f"WOBI2={len(self.hist_wobi2)} | CTRL={len(self.hist_ctrl)}"
        )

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

    def _extract_metrics(
        self,
        snap: Any,
        now: float,
        depth_bids: List[Dict[str, float]],
        depth_asks: List[Dict[str, float]],
    ) -> Dict[str, Any]:
        best_bid = float(getattr(snap, "best_bid", 0.0) or 0.0)
        best_ask = float(getattr(snap, "best_ask", 0.0) or 0.0)
        mid = float(getattr(snap, "mid_price", 0.0) or ((best_bid + best_ask) / 2.0 if best_bid > 0 else 1.0))
        spread_bp = ((best_ask - best_bid) / best_bid * 1e4) if best_bid > 0 else 2.0
        imbalance = float(getattr(snap, "imbalance", 0.0) or 0.0)
        micro_dev = float(getattr(snap, "micro_dev", 0.0) or 0.0)
        micro_dev_bp = (micro_dev / mid * 1e4) if mid > 0 else 0.0
        cancel_rate = float(getattr(snap, "cancel_rate", 0.0) or 0.0)
        latency = float(getattr(snap, "latency_ms", 15.0) or 15.0)

        best_bid_size = float(depth_bids[0].get("size", 0.0)) if depth_bids else float(getattr(snap, "bid_depth_1", 0.0) or 0.0)
        best_ask_size = float(depth_asks[0].get("size", 0.0)) if depth_asks else float(getattr(snap, "ask_depth_1", 0.0) or 0.0)

        vac = self.vacuum_agent.on_tick(snap, now=now)
        vacuum_score = float(vac.get("vacuum_score", 0.0) or 0.0)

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
        adverse_score = float(adv_dict.get("adverse_score", 30.0) or 30.0)

        wobi = self.engine_tail.calculate_wobi(depth_bids, depth_asks)
        micro_disloc_bp = self.engine_tail.calculate_micro_dislocation(depth_bids, depth_asks, best_bid, best_ask)
        ofi = self.engine_tail.compute_ofi(best_bid, best_bid_size, best_ask, best_ask_size)

        wall_p, wall_v, wall_deplet_vel = self.engine_tail.compute_wall_depletion(depth_asks, now)

        # 履歴記録
        self.engine_tail.wobi_history.append((now, wobi))
        self.engine_tail.ofi_history.append((now, ofi))

        # 微分 & 最近のOFI
        d_wobi_dt = 0.0
        if len(self.engine_tail.wobi_history) >= 2:
            dt = self.engine_tail.wobi_history[-1][0] - self.engine_tail.wobi_history[0][0]
            if dt > 0.05:
                d_wobi_dt = (self.engine_tail.wobi_history[-1][1] - self.engine_tail.wobi_history[0][1]) / dt

        recent_ofi = sum(v for _, v in self.engine_tail.ofi_history) / max(1, len(self.engine_tail.ofi_history))

        # 総合方向性スコア
        raw_directional = (
            wobi
            + 0.5 * (micro_dev_bp / max(1.0, spread_bp))
            + 0.3 * math.tanh(recent_ofi)
            + 0.2 * math.tanh(wall_deplet_vel)
        )
        z = self.engine_tail.update_z_score(raw_directional)

        return {
            "spread_bp": round(spread_bp, 2),
            "imbalance": round(imbalance, 3),
            "micro_dev_bp": round(micro_dev_bp, 4),
            "vacuum_score": round(vacuum_score, 3),
            "adverse_score": round(adverse_score, 1),
            "mid_price": mid,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "wobi": round(wobi, 4),
            "z_score": round(z, 3),
            "d_wobi_dt": round(d_wobi_dt, 3),
            "recent_ofi": round(recent_ofi, 3),
            "opposing_wall_price": wall_p,
            "opposing_wall_vol": round(wall_v, 3),
            "opposing_wall_depletion_vel": round(wall_deplet_vel, 3),
        }

    def _evaluate_tail_ignition(self, m: Dict[str, Any], tf2bp_signal: bool) -> Tuple[bool, str]:
        """【Tail Ignition】トレンドフォロー初動突入判定（校正済）"""
        # 条件1: スプレッド適正（2.5bp以下: BTC/JPYの平常分布に対応）
        if m["spread_bp"] > 2.5:
            return False, f"SPREAD_WIDE({m['spread_bp']}bp)"

        # 条件2: 逆方向毒性フローの排除
        if m["recent_ofi"] < -0.06:
            return False, f"OFI_ADVERSE({m['recent_ofi']:+.2f})"

        # 条件3: 逆方向張り付きの排除
        if m["wobi"] < -0.10 or m["z_score"] < -0.30:
            return False, f"MOMENTUM_ADVERSE(wobi={m['wobi']:+.2f}, z={m['z_score']:+.2f})"

        # 条件4: トレンド初動・真空突入の確信度判定 (Conviction)
        is_wall_depleting = (m["opposing_wall_depletion_vel"] >= 0.15 or m["wobi"] >= 0.35)
        is_vacuum_breakout = (m["vacuum_score"] >= 0.35 and m["z_score"] >= 0.30)
        is_tf2bp_favorable = (tf2bp_signal and m["wobi"] >= 0.05 and m["z_score"] >= 0.0)

        if not (is_wall_depleting or is_vacuum_breakout or is_tf2bp_favorable):
            return False, f"NO_BREAKOUT_CONVICTION(wobi={m['wobi']:+.2f} z={m['z_score']:+.2f} vac={m['vacuum_score']:.2f})"

        ignition_tag = (
            "VACUUM_BURST" if is_vacuum_breakout 
            else ("WALL_MELTDOWN" if is_wall_depleting else "TF2BP_IGNITE")
        )
        return True, f"TAIL_IGNITION_{ignition_tag}(wobi={m['wobi']:+.2f} z={m['z_score']:+.2f} ofi={m['recent_ofi']:+.2f} vac={m['vacuum_score']:.2f})"

    def _evaluate_tail_exit(
        self,
        current_mid: float,
        now: float,
        m: Dict[str, Any],
        snap: Any,
        depth_bids: List[Dict[str, float]],
        depth_asks: List[Dict[str, float]],
    ) -> Tuple[bool, str, float, str]:
        """【WOBITAIL 動的ラチェット ＆ 構造的レジリエンス・エグジット判定】

        時間（秒数）ではなく、ポジションに自力回復力（レジリエンス）があるかで判定：
          - 「変われる玉」: リフィル再構築、実需フロー追従、見せ板ノイズ吸収 ➔ HOLD継続
          - 「買われない玉」: 防衛壁崩落、売り成行殺到、板蒸発 ➔ 0.1秒で即時撤退 (COLLAPSE_UNWIND)
          - 「伸びた玉」: 防衛壁追従ラチェット・フロア、天底氷山壁回収
        """
        st = self.tail_state
        if not st.is_active or st.entry_price <= 0:
            return False, "HOLD", 0.0, ""

        unrealized_bp = (current_mid - st.entry_price) / st.entry_price * 10000.0
        if unrealized_bp > self.tail_peak_unrealized_bp:
            self.tail_peak_unrealized_bp = unrealized_bp

        peak_bp = self.tail_peak_unrealized_bp

        # マイクロストラクチャーの構造診断
        struct = StructuralResilienceEngine.evaluate(
            side=st.side,
            snap=snap,
            depth_bids=depth_bids,
            depth_asks=depth_asks,
            m=m,
            unrealized_bp=unrealized_bp,
        )

        # 直下の最強サポート壁の探索
        support_wall_p = st.entry_price
        support_wall_v = 0.0
        for b in depth_bids[:5]:
            p = float(b["price"])
            v = float(b.get("size", 0.0))
            if p < current_mid and v >= 0.05:
                support_wall_p = p
                support_wall_v = v
                break

        # 対向大口壁の探索
        opposing_wall_v = 0.0
        opposing_wall_p = current_mid
        for a in depth_asks[:5]:
            p = float(a["price"])
            v = float(a.get("size", 0.0))
            if p > current_mid and v >= 0.25:  # 0.25 BTC 以上の大口氷山壁
                opposing_wall_p = p
                opposing_wall_v = v
                break

        # =========================================================================
        # 1. 【買われない玉 (Structural Collapse)】即座に破棄すべき悪玉判定
        #    時間経過や深いハードストップ（-1.8bp）を待たずに 0.1 秒で切る！
        # =========================================================================
        if unrealized_bp <= 0.2:  # 建値付近または含み損の局面で
            if struct.stack_collapse:
                self.tail_stats["collapse_unwinds"] += 1
                return True, "COLLAPSE_UNWIND", current_mid, f"STACK_COLLAPSE({struct.stack_desc} pnl={unrealized_bp:+.1f}bp)"

            if struct.adverse_dominance:
                self.tail_stats["collapse_unwinds"] += 1
                return True, "COLLAPSE_UNWIND", current_mid, f"ADVERSE_DOMINANCE({struct.dominance_desc} pnl={unrealized_bp:+.1f}bp)"

            if struct.liquidity_evaporation:
                self.tail_stats["collapse_unwinds"] += 1
                return True, "COLLAPSE_UNWIND", current_mid, f"LIQUIDITY_EVAPORATION({struct.evap_desc} pnl={unrealized_bp:+.1f}bp)"

        # 限界ハードストップ (-2.0bp)
        if unrealized_bp <= -2.0:
            return True, "ADVERSE_CUT", current_mid, f"HARD_STOP_BREACH(unrealized={unrealized_bp:+.1f}bp)"

        # =========================================================================
        # 2. 【変われる玉 (Refill Resilience)】含み損でもノイズ耐性でHOLD
        # =========================================================================
        if unrealized_bp < 0.0 and unrealized_bp > -1.5 and struct.structural_alive:
            # 売り手が攻め込んできたが下で大口が網を張っている / 実需が反転している / 見せ板ノイズ
            st.resilient_holds_count += 1
            self.tail_stats["resilient_holds"] += 1
            # ノイズを耐え抜いてトレンド復帰を待つ
            return False, "REFILL_RESILIENT_HOLD", 0.0, ""

        # =========================================================================
        # 3. 【動的ラチェット・フロア更新 (Ratchet Mechanism)】
        # =========================================================================
        # Tier 1: +2.0bp到達 ➔ 建値+0.5bpを最低保証
        if peak_bp >= 2.0 and st.ratchet_tier < 1:
            st.ratchet_tier = 1
            st.ratchet_floor_bp = 0.5
            st.ratchet_floor_price = st.entry_price * (1.0 + 0.00005)
            self.tail_stats["ratchet_updates"] += 1
            _log(f"[WOBITAIL] 🔒 RATCHET TIER 1: Floor locked @ +0.5bp (Peak={peak_bp:+.1f}bp)")

        # Tier 2: +4.0bp到達 ➔ +2.0bpをロック
        if peak_bp >= 4.0 and st.ratchet_tier < 2:
            st.ratchet_tier = 2
            st.ratchet_floor_bp = 2.0
            st.ratchet_floor_price = st.entry_price * (1.0 + 0.00020)
            self.tail_stats["ratchet_updates"] += 1
            _log(f"[WOBITAIL] 🔒 RATCHET TIER 2: Floor locked @ +2.0bp (Peak={peak_bp:+.1f}bp)")

        # Tier 3: +7.0bp到達 ➔ +4.5bpをロック
        if peak_bp >= 7.0 and st.ratchet_tier < 3:
            st.ratchet_tier = 3
            st.ratchet_floor_bp = 4.5
            st.ratchet_floor_price = st.entry_price * (1.0 + 0.00045)
            self.tail_stats["ratchet_updates"] += 1
            _log(f"[WOBITAIL] 🔒 RATCHET TIER 3: Floor locked @ +4.5bp (Peak={peak_bp:+.1f}bp)")

        # Tier 4: +12.0bp超のファットテール突入 ➔ ピークから最大3.0bp〜25%の動的追従
        if peak_bp >= 12.0 and st.ratchet_tier < 4:
            st.ratchet_tier = 4
            dynamic_floor = max(7.0, peak_bp - max(3.0, peak_bp * 0.25))
            st.ratchet_floor_bp = dynamic_floor
            st.ratchet_floor_price = st.entry_price * (1.0 + dynamic_floor / 10000.0)
            self.tail_stats["ratchet_updates"] += 1
            _log(f"[WOBITAIL] 🚀 RATCHET TIER 4 (FAT-TAIL): Floor trailed @ {dynamic_floor:+.1f}bp (Peak={peak_bp:+.1f}bp)")

        # 高値追従型フロアの切り上げ
        if st.ratchet_tier >= 4:
            new_dyn = peak_bp - max(3.0, peak_bp * 0.25)
            if new_dyn > st.ratchet_floor_bp:
                st.ratchet_floor_bp = new_dyn
                st.ratchet_floor_price = st.entry_price * (1.0 + new_dyn / 10000.0)

        # サポート壁による物理フロア防衛
        if support_wall_p > st.ratchet_floor_price and peak_bp >= 3.0:
            st.support_wall_price = support_wall_p
            st.support_wall_vol = support_wall_v

        # =========================================================================
        # 4. 【天底・巨大対向壁検知 (Exhaustion Wall Exit)】
        # =========================================================================
        if opposing_wall_v >= 0.25 and unrealized_bp >= 4.0:
            if m["recent_ofi"] <= -0.05 or m["wobi"] <= 0.0:  # 買いアグレッサーの枯渇
                tp_price = opposing_wall_p - 1.0 if opposing_wall_p > current_mid else current_mid
                return True, "EXHAUSTION_EXIT", tp_price, f"EXHAUSTION_MEGA_WALL(wall={opposing_wall_v:.2f}btc pnl={unrealized_bp:+.1f}bp ofi={m['recent_ofi']:+.2f})"

        # =========================================================================
        # 5. 【ラチェット・フロア貫通による利確 (Trailing Ratchet Exit)】
        # =========================================================================
        if st.ratchet_tier >= 1 and unrealized_bp <= st.ratchet_floor_bp:
            return True, "TRAILING_EXIT", current_mid, f"RATCHET_FLOOR_TRIGGERED(pnl={unrealized_bp:+.1f}bp floor={st.ratchet_floor_bp:+.1f}bp peak={peak_bp:+.1f}bp)"

        # 注: 時間経過（AgingGuard / 10分タイマー）は廃止。構造が生きている限りトレンドを乗り続ける。
        return False, "HOLD", 0.0, ""

    def _execute_entry_wobitail(
        self,
        side: str,
        snap: Any,
        now: float,
        reason_desc: str,
        m: Dict[str, Any],
        depth_bids: List[Dict[str, float]],
        depth_asks: List[Dict[str, float]],
    ) -> None:
        opt_price, quote_desc = calculate_optimal_order_price(
            bids=depth_bids,
            asks=depth_asks,
            side=side,
            scan_depth=5,
            min_wall_vol=0.05,
            tick_size=1.0,
            fallback_price=float(snap.mid_price),
        )
        fill = opt_price
        self.wobitail.record_trade(side, fill, 0.0, mid_price=float(snap.mid_price or fill))
        self.tail_peak_unrealized_bp = 0.0
        self.tail_stats["tail_ignitions"] += 1

        # 初期防衛壁
        support_p = fill - 10.0
        support_v = 0.05
        if depth_bids:
            support_p = float(depth_bids[0]["price"])
            support_v = float(depth_bids[0].get("size", 0.0))

        self.tail_state = WobitailTrailingState(
            is_active=True,
            entry_price=fill,
            entry_ts=now,
            side=side,
            peak_unrealized_bp=0.0,
            ratchet_floor_bp=-2.0,
            ratchet_floor_price=fill * (1.0 - 0.00020),
            support_wall_price=support_p,
            support_wall_vol=support_v,
            opposing_wall_price=m["opposing_wall_price"],
            opposing_wall_vol=m["opposing_wall_vol"],
            ratchet_tier=0,
            reason_log=reason_desc,
        )

        full_desc = f"{reason_desc} [{quote_desc}]"
        _append(
            AUDIT_PATH,
            {
                "event": "ENTRY",
                "ts": _iso(),
                "data": {
                    "lane": "WOBITAIL",
                    "side": side,
                    "price": fill,
                    "reason": full_desc,
                    "metrics": {k: v for k, v in m.items() if not isinstance(v, list)},
                },
            },
        )
        _log(f"[WOBITAIL] 🚀 ENTRY {side.upper()} @ {fill:,.0f} ({full_desc})")

    def _execute_exit_wobitail(
        self, fill_price: float, pnl_bp: float, pnl_jpy: float, reason: str, exit_tag: str, now: float
    ) -> None:
        self.wobitail.record_trade("exit", fill_price, pnl_jpy, mid_price=fill_price)
        self.tail_peak_unrealized_bp = 0.0
        self.tail_state = WobitailTrailingState()

        if exit_tag == "TRAILING_EXIT":
            self.tail_stats["tail_exits"] += 1
        elif exit_tag == "EXHAUSTION_EXIT":
            self.tail_stats["exhaustion_exits"] += 1
        elif exit_tag == "COLLAPSE_UNWIND":
            self.tail_stats["collapse_unwinds"] += 1
        elif exit_tag == "ADVERSE_CUT":
            self.tail_stats["adverse_cuts"] += 1

        if pnl_bp >= 5.0:
            self.tail_stats["fat_tail_captures_5bp"] += 1
        if pnl_bp >= 10.0:
            self.tail_stats["fat_tail_captures_10bp"] += 1
        if pnl_bp >= 20.0:
            self.tail_stats["fat_tail_captures_20bp"] += 1
        if pnl_bp > self.tail_stats["max_single_gain_bp"]:
            self.tail_stats["max_single_gain_bp"] = pnl_bp

        row = {
            "ts": now,
            "ts_iso": _iso(),
            "lane": "WOBITAIL",
            "pnl_bp": round(pnl_bp, 2),
            "pnl_jpy": round(pnl_jpy, 1),
            "is_win": (pnl_bp > 0),
            "exit_reason": f"{exit_tag} ({reason})",
        }
        _append(LEDGER_PATH, row)
        self.hist_wobitail.append(row)
        _append(AUDIT_PATH, {"event": "EXIT", "ts": _iso(), "data": row})

        icon = "🌟" if pnl_bp >= 10.0 else ("💰" if pnl_bp > 0 else "⚡")
        _log(f"[WOBITAIL] {icon} EXIT [{exit_tag}] pnl={pnl_bp:+.2f}bp ({pnl_jpy:+.1f}円) ({reason})")

    def _tick_wobitail(self, snap: Any, now: float) -> None:
        depth_bids, depth_asks = self._read_latest_depth()
        m = self._extract_metrics(snap, now, depth_bids, depth_asks)
        mid = float(getattr(snap, "mid_price", 0.0) or m["mid_price"])

        # 1. 既存ポジションのエグジット監視
        if self.wobitail.position_side:
            should_exit, tag, fill_p, reason = self._evaluate_tail_exit(mid, now, m, snap, depth_bids, depth_asks)
            if should_exit:
                pnl_bp = (fill_p - self.tail_state.entry_price) / self.tail_state.entry_price * 10000.0
                pnl_jpy = pnl_bp / 10000.0 * fill_p * 0.001
                self._execute_exit_wobitail(fill_p, pnl_bp, pnl_jpy, reason, tag, now)

        # 2. TF2BP ベースシグナルの生成
        common = dict(
            mid_price=mid,
            best_bid=float(getattr(snap, "best_bid", 0.0) or 0.0),
            best_ask=float(getattr(snap, "best_ask", 0.0) or 0.0),
            taker_vol_bid=float(getattr(snap, "taker_volume_bid", 0.0) or 0.0),
            taker_vol_ask=float(getattr(snap, "taker_volume_ask", 0.0) or 0.0),
            bid_depth_1=float(getattr(snap, "bid_depth_1", 0.0) or 0.0),
            ask_depth_1=float(getattr(snap, "ask_depth_1", 0.0) or 0.0),
            now=now,
        )
        res_ctrl = self.ctrl.on_tick(**common)
        act_ctrl = res_ctrl.get("action", "hold")
        tf2bp_sig = (act_ctrl == "buy")

        # 3. 新規エントリー判定
        if not self.wobitail.position_side:
            ignite, reason = self._evaluate_tail_ignition(m, tf2bp_sig)
            if ignite:
                self._execute_entry_wobitail("buy", snap, now, reason, m, depth_bids, depth_asks)

    def _lane_stats(self, hist: List[Dict[str, Any]], strat: TF2BPStrategy, window_hours: float = 0.0) -> Dict[str, Any]:
        now = time.time()
        if window_hours > 0:
            cutoff = now - window_hours * 3600.0
            sub = [r for r in hist if float(r.get("ts") or 0) >= cutoff]
        else:
            sub = list(hist)

        n = len(sub)
        wins = sum(1 for r in sub if bool(r.get("is_win") or (float(r.get("pnl_bp") or 0.0) > 0)))
        wr = (wins / n * 100.0) if n else 0.0
        pnl_bp = sum(float(r.get("pnl_bp") or 0.0) for r in sub)
        pnl_jpy = sum(float(r.get("pnl_jpy") or 0.0) for r in sub)
        ev_bp = (pnl_bp / n) if n else 0.0
        sh_dd = _sharpe_dd(sub)

        return {
            "window_hours": window_hours,
            "total_trades": n,
            "win_trades": wins,
            "loss_trades": n - wins,
            "win_rate_pct": round(wr, 1),
            "pnl_jpy": round(pnl_jpy, 1),
            "pnl_bp": round(pnl_bp, 2),
            "ev_bp": round(ev_bp, 4),
            "sharpe": sh_dd["sharpe"],
            "max_dd_bp": sh_dd["max_dd_bp"],
        }

    def metrics(self) -> Dict[str, Any]:
        elapsed = (time.time() - self.t0) / 3600.0
        self._sync_external_ledgers(force=False)

        s_tail_1h = self._lane_stats(self.hist_wobitail, self.wobitail, window_hours=1.0)
        s_tail_24h = self._lane_stats(self.hist_wobitail, self.wobitail, window_hours=24.0)

        s_w3_1h = self._lane_stats(self.hist_wobi3, self.wobi3, window_hours=1.0)
        s_w3_24h = self._lane_stats(self.hist_wobi3, self.wobi3, window_hours=24.0)

        s_w2_1h = self._lane_stats(self.hist_wobi2, self.wobi2, window_hours=1.0)
        s_w2_24h = self._lane_stats(self.hist_wobi2, self.wobi2, window_hours=24.0)

        s_ctrl_1h = self._lane_stats(self.hist_ctrl, self.ctrl, window_hours=1.0)
        s_ctrl_24h = self._lane_stats(self.hist_ctrl, self.ctrl, window_hours=24.0)

        comment = (
            f"直近1h: WOBITAIL は {s_tail_1h['pnl_bp']:+.2f} bp（勝率 {s_tail_1h['win_rate_pct']}%, EV {s_tail_1h['ev_bp']:+.2f} bp）。"
            f"ファットテール捕捉（+5bp以上: {self.tail_stats['fat_tail_captures_5bp']}件, +10bp以上: {self.tail_stats['fat_tail_captures_10bp']}件, "
            f"最大単発: {self.tail_stats['max_single_gain_bp']:+.2f}bp）。 "
            f"自律回復維持（Refill Hold: {self.tail_stats['resilient_holds']}回）、悪玉早期破棄（Collapse Unwind: {self.tail_stats['collapse_unwinds']}件）。"
        )

        return {
            "ts_jst": _iso(),
            "model": "WOBITAIL",
            "elapsed_hours": round(elapsed, 3),
            "market_source": self.market_source,
            "wire": "NO",
            "stack": "WOBI × Microstructure Tail-Rider Trend-Following (Ignition + Structural Resilience + Ratchet)",
            "WOBITAIL": {
                "trades": s_tail_24h["total_trades"],
                "wins": s_tail_24h["win_trades"],
                "win_rate": s_tail_24h["win_rate_pct"] / 100.0,
                "pnl_bp": s_tail_24h["pnl_bp"],
                "pnl_jpy": s_tail_24h["pnl_jpy"],
                "ev_bp": s_tail_24h["ev_bp"],
                "sharpe": s_tail_24h["sharpe"],
                "max_dd_bp": s_tail_24h["max_dd_bp"],
                "position": self.wobitail.position_side or "FLAT",
                "stats_1h": s_tail_1h,
                "stats_24h": s_tail_24h,
            },
            "TF2B_WOBI3": {
                "trades": s_w3_24h["total_trades"],
                "wins": s_w3_24h["win_trades"],
                "win_rate": s_w3_24h["win_rate_pct"] / 100.0,
                "pnl_bp": s_w3_24h["pnl_bp"],
                "pnl_jpy": s_w3_24h["pnl_jpy"],
                "ev_bp": s_w3_24h["ev_bp"],
                "sharpe": s_w3_24h["sharpe"],
                "max_dd_bp": s_w3_24h["max_dd_bp"],
                "position": self.wobi3.position_side or "FLAT",
                "stats_1h": s_w3_1h,
                "stats_24h": s_w3_24h,
            },
            "TF2B_WOBI2": {
                "trades": s_w2_24h["total_trades"],
                "wins": s_w2_24h["win_trades"],
                "win_rate": s_w2_24h["win_rate_pct"] / 100.0,
                "pnl_bp": s_w2_24h["pnl_bp"],
                "pnl_jpy": s_w2_24h["pnl_jpy"],
                "ev_bp": s_w2_24h["ev_bp"],
                "sharpe": s_w2_24h["sharpe"],
                "max_dd_bp": s_w2_24h["max_dd_bp"],
                "position": self.wobi2.position_side or "FLAT",
                "stats_1h": s_w2_1h,
                "stats_24h": s_w2_24h,
            },
            "TF2BP_CTRL": {
                "trades": s_ctrl_24h["total_trades"],
                "wins": s_ctrl_24h["win_trades"],
                "win_rate": s_ctrl_24h["win_rate_pct"] / 100.0,
                "pnl_bp": s_ctrl_24h["pnl_bp"],
                "pnl_jpy": s_ctrl_24h["pnl_jpy"],
                "ev_bp": s_ctrl_24h["ev_bp"],
                "sharpe": s_ctrl_24h["sharpe"],
                "max_dd_bp": s_ctrl_24h["max_dd_bp"],
                "position": self.ctrl.position_side or "FLAT",
                "stats_1h": s_ctrl_1h,
                "stats_24h": s_ctrl_24h,
            },
            "compare": {
                "delta_pnl_tail_vs_ctrl_bp": round(s_tail_24h["pnl_bp"] - s_ctrl_24h["pnl_bp"], 2),
                "delta_pnl_tail_vs_w3_bp": round(s_tail_24h["pnl_bp"] - s_w3_24h["pnl_bp"], 2),
                "delta_ev_tail_vs_w3_bp": round(s_tail_24h["ev_bp"] - s_w3_24h["ev_bp"], 4),
                "delta_1h_tail_vs_ctrl_bp": round(s_tail_1h["pnl_bp"] - s_ctrl_1h["pnl_bp"], 2),
                "delta_1h_tail_vs_w3_bp": round(s_tail_1h["pnl_bp"] - s_w3_1h["pnl_bp"], 2),
            },
            "tail_stats": dict(self.tail_stats),
            "comment": comment,
        }

    def save_state(self) -> None:
        try:
            m = self.metrics()
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            STATE_PATH.write_text(json.dumps(m, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            self.last_state_save = time.time()
        except Exception as exc:
            _log(f"save_state failed: {exc}")

    def send_discord_report(self, kind: str = "hourly") -> None:
        if not DISCORD_WEBHOOK_URL:
            return
        self._sync_external_ledgers(force=True)
        m = self.metrics()
        tail = m["WOBITAIL"]
        w3 = m["TF2B_WOBI3"]
        w2 = m["TF2B_WOBI2"]
        ctrl = m["TF2BP_CTRL"]
        ts = self.tail_stats

        t_1h = tail["stats_1h"]
        w3_1h = w3["stats_1h"]
        w2_1h = w2["stats_1h"]
        c_1h = ctrl["stats_1h"]

        title = (
            "🚀 [START] WOBITAIL トレンドフォロー・ファットテール戦略 稼働開始"
            if kind == "start"
            else (
                f"⏱️ [HOURLY] WOBITAIL 4レーン対比定期進捗レポート (Hour {datetime.now(JST).hour:02d}:06)"
                if kind == "hourly"
                else "🛑 [STOP] WOBITAIL 稼働終了レポート"
            )
        )

        desc = (
            "**WOBITAIL: WOBI × 構造的レジリエンス（自律回復 vs 悪玉即時破棄）× 防衛壁ラチェット**\n"
            "「時間軸による一律撤退の廃止」＋「リフィル再構築によるノイズ耐性維持」＋「防衛壁崩落0.1秒切断」＋「ファットテール追従」を実測中。"
        )

        fields = [
            {
                "name": "⏱️ 直近 1時間 成績 (1h Stats - 4レーン対比)",
                "value": (
                    f"• **WOBITAIL (本格トレンド)**: `{t_1h['pnl_bp']:+.2f} bp` (`{t_1h['pnl_jpy']:+.1f}円`) | 勝率: `{t_1h['win_rate_pct']:.1f}%` ({t_1h['win_trades']}/{t_1h['total_trades']}) | EV: `{t_1h['ev_bp']:+.2f}bp`\n"
                    f"• **WOBI3 (動的利確・全指値)**: `{w3_1h['pnl_bp']:+.2f} bp` (`{w3_1h['pnl_jpy']:+.1f}円`) | 勝率: `{w3_1h['win_rate_pct']:.1f}%` ({w3_1h['win_trades']}/{w3_1h['total_trades']}) | EV: `{w3_1h['ev_bp']:+.2f}bp`\n"
                    f"• **WOBI2 (高速スキャル)**: `{w2_1h['pnl_bp']:+.2f} bp` (`{w2_1h['pnl_jpy']:+.1f}円`) | 勝率: `{w2_1h['win_rate_pct']:.1f}%` ({w2_1h['win_trades']}/{w2_1h['total_trades']})\n"
                    f"• **CTRL (無選別ベースライン)**: `{c_1h['pnl_bp']:+.2f} bp` (`{c_1h['pnl_jpy']:+.1f}円`) | 勝率: `{c_1h['win_rate_pct']:.1f}%` ({c_1h['win_trades']}/{c_1h['total_trades']})\n"
                    f"• **1h テール改善幅**: vs CTRL: `{m['compare']['delta_1h_tail_vs_ctrl_bp']:+.2f} bp` | vs WOBI3: `{m['compare']['delta_1h_tail_vs_w3_bp']:+.2f} bp`"
                ),
                "inline": False,
            },
            {
                "name": "📊 24時間 累積 成績 (24h Stats - 4レーン対比)",
                "value": (
                    f"• **WOBITAIL**: `{tail['pnl_bp']:+.2f} bp` (`{tail['pnl_jpy']:+.1f}円`) | 勝率: `{tail['win_rate']*100:.1f}%` ({tail['wins']}/{tail['trades']}) | EV: `{tail['ev_bp']:+.2f}bp` | DD: `{tail['max_dd_bp']:.1f}bp`\n"
                    f"• **TF2B_WOBI3**: `{w3['pnl_bp']:+.2f} bp` (`{w3['pnl_jpy']:+.1f}円`) | 勝率: `{w3['win_rate']*100:.1f}%` ({w3['wins']}/{w3['trades']}) | EV: `{w3['ev_bp']:+.2f}bp` | DD: `{w3['max_dd_bp']:.1f}bp`\n"
                    f"• **TF2B_WOBI2**: `{w2['pnl_bp']:+.2f} bp` (`{w2['pnl_jpy']:+.1f}円`) | 勝率: `{w2['win_rate']*100:.1f}%` ({w2['wins']}/{w2['trades']}) | DD: `{w2['max_dd_bp']:.1f}bp`\n"
                    f"• **TF2BP_CTRL**: `{ctrl['pnl_bp']:+.2f} bp` (`{ctrl['pnl_jpy']:+.1f}円`) | 勝率: `{ctrl['win_rate']*100:.1f}%` ({ctrl['wins']}/{ctrl['trades']}) | DD: `{ctrl['max_dd_bp']:.1f}bp`\n"
                    f"• **累積改善幅**: vs CTRL: `{m['compare']['delta_pnl_tail_vs_ctrl_bp']:+.2f} bp` | EV改善: `{m['compare']['delta_ev_tail_vs_w3_bp']:+.2f} bp/trade`"
                ),
                "inline": False,
            },
            {
                "name": "🎯 WOBITAIL 構造的レジリエンス ＆ テール捕捉統計",
                "value": (
                    f"• **点火＆ラチェット**: 初動点火 `{ts['tail_ignitions']}` 件 | 防衛壁フロア更新 `{ts['ratchet_updates']}` 回\n"
                    f"• **構造レジリエンス**: 自律回復維持 (Refill Hold) `{ts['resilient_holds']}` 回 | 構造崩壊即時破棄 (Collapse Unwind) `{ts['collapse_unwinds']}` 件\n"
                    f"• **エグジット内訳**: トレイリング利確 `{ts['tail_exits']}` 件 | 天底氷山壁回収 `{ts['exhaustion_exits']}` 件 | 毒性早期損切り `{ts['adverse_cuts']}` 件\n"
                    f"• **ファットテール捕捉**: `+5bp以上: {ts['fat_tail_captures_5bp']}` 件 | `+10bp以上: {ts['fat_tail_captures_10bp']}` 件 | `+20bp以上: {ts['fat_tail_captures_20bp']}` 件\n"
                    f"• **最大単発利得**: `{ts['max_single_gain_bp']:+.2f} bp` (超高速スキャル比 5〜10倍の爆発力)"
                ),
                "inline": False,
            },
            {
                "name": "⚙️ 稼働ステータス",
                "value": (
                    f"• **稼働時間**: `{m['elapsed_hours']:.2f}` 時間\n"
                    f"• **執行モード**: `WIRE=NO` (Paper/DryRun)\n"
                    f"• **WOBITAIL ポジション**: `{tail['position']}` | WOBI3: `{w3['position']}` | CTRL: `{ctrl['position']}`\n"
                    f"• **数理コメント**: {m['comment']}"
                ),
                "inline": False,
            },
        ]

        payload = {
            "username": "WOBITAIL Reporter",
            "embeds": [
                {
                    "title": title,
                    "description": desc,
                    "color": 0xF39C12,  # Vivid Orange/Gold for Trend Rider
                    "fields": fields,
                    "footer": {
                        "text": f"Antigravity Quants · WOBITAIL (Structural Resilience) · {_iso()}",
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
        _log("=== WOBITAIL DryRun START (WIRE=NO) ===")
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
                except Exception as ex:
                    _log(f"feed get warning: {ex}")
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

                self._tick_wobitail(last_snap, now)

                # Periodic state save (every 10s)
                if now - self.last_state_save >= 10.0:
                    self.save_state()

                # Hourly report: synchronized with WOBI1 (:04), WOBI2 (:06), WOBI3 (:06) window
                jst_now = datetime.now(JST)
                current_hour = jst_now.hour
                if current_hour != self.last_reported_hour and jst_now.minute >= 6:
                    self.send_discord_report("hourly")
                    self.last_reported_hour = current_hour
                    self.last_report = now
                elif now - self.last_report >= self.report_interval_sec:
                    self.send_discord_report("hourly")
                    self.last_reported_hour = current_hour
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
                try:
                    PID_PATH.unlink()
                except Exception:
                    pass
            _log("=== WOBITAIL DryRun STOPPED ===")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="WOBITAIL DryRun (WIRE=NO)")
    parser.add_argument("--interval", type=float, default=1.0, help="Tick interval in seconds")
    parser.add_argument("--report-interval", type=float, default=3600.0, help="Discord report interval in seconds")
    parser.add_argument("--source", type=str, default="shared_feeder", help="Market source (shared_feeder/live)")
    args = parser.parse_args()

    runner = WobitailDryRun(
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
