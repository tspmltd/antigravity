#!/usr/bin/env python3
"""TF2B_RVL Dry-Run — Risk Vacuum Layer vs Baseline 4-Lane ANOVA (WIRE=NO).

Model name: **TF2B_RVL** (Risk Vacuum / Validation Layer)
Stack:
  1. Signal: TF2BP Micro Trend State A (High Imb + Low Ask + High Bid)
  2. Defense Layer (Entry Veto 3-Layer):
     - Adverse Agent Veto (AE + Toxic + Latency + Capture + Inventory)
     - Liquidity Vacuum Veto (cancel_spike & taker_silent & refill_weak)
     - News Shock Sentinel Veto (Macro / CPI / FOMC / Market Shock Halt)
  3. Defense Layer (Enhanced Sentinel Dynamic Exit):
     - Liquidity Absorption Sentinel (Fast Shock / Slow Bleed / Pullback Shield)
     - Adverse Score Spike Exit
     - Reverse Liquidity Vacuum Exit
     - Orderbook Rapid Deterioration Exit

4-Lane ANOVA Observation:
  L0 TF2B_RVL_CTRL — State A raw · Baseline Exit · Sentinel Shadow Observe (Baseline Benchmark)
  L1 TF2B_RVL_L1   — State A + Entry Veto 3-Layer · Baseline Exit (Entry Veto Only)
  L2 TF2B_RVL_L2   — State A raw · Enhanced Sentinel Exit (Sentinel Early Exit Only)
  L3 TF2B_RVL      — State A + Entry Veto 3-Layer · Enhanced Sentinel Exit (Full RVL Stack)

ANOVA Factor Attribution:
  veto_bp        = L1 − L0  (入らない効果)
  sentinel_bp    = L2 − L0  (早く逃げる効果)
  interaction_bp = L3 − L1 − L2 + L0  (相乗効果)
  total_bp       = L3 − L0  (総合防衛効果)

Primary KPIs:
  1. ΔMaxDrawdown (MDD)
  2. ΔSaved (Sentinel早期脱出による防衛額)
  3. NeverGreen Rate (即死トレード撲滅率)
  4. AE 1s / AE 3s (約定後逆行抑制)
  5. Net PnL (bp)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import signal
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.event_bus import EventBus  # noqa: E402
from antigravity.quant_pipeline.feeder_board_source import (  # noqa: E402
    FeederBoardSource,
    resolve_market_source,
    SOURCE_SHARED,
)
from antigravity.quant_pipeline.ingestion import LiveBoardFeed, MarketDataIngestion  # noqa: E402
from antigravity.quant_pipeline.parquet_logger import ParquetBatchLogger  # noqa: E402
from antigravity.quant_pipeline.quant_discord_notifier import QuantDiscordNotifier  # noqa: E402

# Defense Layer Components
from antigravity.quant_pipeline.adverse_score_engine import AdverseScoreEngine  # noqa: E402
from antigravity.quant_pipeline.liquidity_vacuum_agent import LiquidityVacuumAgent  # noqa: E402
from antigravity.quant_pipeline.market_shock_sentinel import MarketShockSentinel  # noqa: E402
from antigravity.quant_pipeline.liquidity_absorption_sentinel import (  # noqa: E402
    LiquidityAbsorptionSentinel,
)

JST = timezone(timedelta(hours=9))
OUT = AG / "data" / "mm_research" / "tf2b_rvl_dryrun"
STATE_PATH = AG / "data" / "dryrun_tf2b_rvl_state.json"
PID_PATH = AG / "data" / "dryrun_tf2b_rvl.pid"
LOG_PATH = AG / "logs" / "dryrun_tf2b_rvl.log"
AUDIT_PATH = OUT / "audit.jsonl"
COMPARE_PATH = OUT / "sentinel_compare.jsonl"
LEDGER_PATH = OUT / "trades_ledger.jsonl"
CTRL_SHADOW_PATH = OUT / "ctrl_shadow_sentinel_exit.jsonl"
COMPONENT_PATH = OUT / "component_pnl.jsonl"
VETO_PATH = OUT / "veto_ledger.jsonl"
STOP_FLAG = AG / "data" / "TF2B_RVL_DRYRUN_STOP.flag"
LOT_BTC = 0.001

LANE_L0 = "TF2B_RVL_CTRL"
LANE_L1 = "TF2B_RVL_L1"
LANE_L2 = "TF2B_RVL_L2"
LANE_L3 = "TF2B_RVL"

CALIB_WINDOW = 300
CALIB_MIN = 30
STATE_A_COOLDOWN_SEC = 30.0
TP_BP = 15.0
TRAIL_STOP_BP = 4.0
TRAIL_ARM_MFE_BP = 4.0
MIN_HOLD_BEFORE_TRAIL_SEC = 8.0
MAX_HOLD_SEC = 1200.0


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


def _append(path: Path, row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _pct(xs: List[float], q: float) -> float:
    if not xs:
        return float("nan")
    ys = sorted(xs)
    if len(ys) == 1:
        return ys[0]
    pos = max(0.0, min(1.0, q)) * (len(ys) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ys[lo]
    w = pos - lo
    return ys[lo] * (1.0 - w) + ys[hi] * w


def _tercile(v: float, lo: float, hi: float) -> str:
    if not math.isfinite(v) or not math.isfinite(lo) or not math.isfinite(hi):
        return "unk"
    if v <= lo:
        return "low"
    if v >= hi:
        return "high"
    return "mid"


def _anova(l0: float, l1: float, l2: float, l3: float) -> Dict[str, float]:
    veto = l1 - l0
    sent = l2 - l0
    inter = l3 - l1 - l2 + l0
    total = l3 - l0
    return {
        "l0_bp": round(l0, 4),
        "l1_bp": round(l1, 4),
        "l2_bp": round(l2, 4),
        "l3_bp": round(l3, 4),
        "veto_bp": round(veto, 4),
        "sentinel_bp": round(sent, 4),
        "interaction_bp": round(inter, 4),
        "total_bp": round(total, 4),
    }


@dataclass
class VirtualPos:
    lane: str
    trade_id: int
    entry_ts: float
    entry_price: float
    side: str = "buy"
    mfe_bp: float = 0.0
    mae_bp: float = 0.0
    peak_mfe: float = 0.0
    trail_armed: bool = False
    ae_1s: Optional[float] = None
    ae_3s: Optional[float] = None
    ae_10s: Optional[float] = None
    flags: Dict[str, Any] = field(default_factory=dict)
    shadow_sentinel_exit: Optional[Dict[str, Any]] = None


class EnhancedRiskSentinel:
    """
    Enhanced Sentinel with Multi-Factor Dynamic Exit
    Combines:
      - LiquidityAbsorptionSentinel (Fast Shock / Slow Bleed / Rebound Shield)
      - Adverse Score Spike Detection (adverse_score >= 75.0)
      - Liquidity Vacuum Detection (Orderbook Evaporation)
      - Orderbook Rapid Deterioration (cushion drop & negative micro_dev)
    """

    def __init__(self, enable_observe: bool = True, wire_orders: bool = False):
        self.base_sentinel = LiquidityAbsorptionSentinel(
            enable_observe=enable_observe, wire_orders=wire_orders
        )
        self.enable_observe = enable_observe

    def on_position_entry(
        self, trade_id: int, entry_price: float, entry_time: float, side: str = "BUY"
    ):
        self.base_sentinel.on_position_entry(trade_id, entry_price, entry_time, side)

    def on_position_exit(self, trade_record: Dict[str, Any]):
        self.base_sentinel.on_position_exit(trade_record)

    @property
    def shadow_triggered(self) -> bool:
        return self.base_sentinel.shadow_triggered

    @property
    def shadow_exit_info(self) -> Optional[Dict[str, Any]]:
        return self.base_sentinel.shadow_exit_info

    def observe_tick(
        self,
        *,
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
        adverse_score: float = 0.0,
        is_vacuum: bool = False,
        vacuum_score: float = 0.0,
        micro_dev: float = 0.0,
        micro_accel: float = 0.0,
    ) -> Optional[Dict[str, Any]]:
        if not self.enable_observe or entry_price <= 0:
            return None

        # 1. Base Sentinel Check (Fast Shock / Slow Bleed / Pullback Shield)
        base_trig = self.base_sentinel.observe_tick(
            current_time=current_time,
            mid_price=mid_price,
            best_bid=best_bid,
            best_ask=best_ask,
            bid_depth_1=bid_depth_1,
            ask_depth_1=ask_depth_1,
            total_bid_depth=total_bid_depth,
            total_ask_depth=total_ask_depth,
            taker_volume_bid=taker_volume_bid,
            taker_volume_ask=taker_volume_ask,
            refill_rate=refill_rate,
            cancel_rate=cancel_rate,
            entry_price=entry_price,
            entry_time=entry_time,
            side=side,
        )
        if base_trig is not None:
            base_trig["enhanced_factor"] = "BASE_ABSORPTION"
            base_trig["adverse_score"] = adverse_score
            return base_trig

        # 2. Enhanced Trigger A: Adverse Score Spike Exit
        # 突発的なToxic Flowや逆選択急変
        r_bp = (
            (mid_price - entry_price) / entry_price * 10000.0
            if side == "BUY"
            else (entry_price - mid_price) / entry_price * 10000.0
        )
        sec = current_time - entry_time
        cushion = total_bid_depth if side == "BUY" else total_ask_depth

        if adverse_score >= 75.0 and r_bp < 0.0 and cushion < 25.0:
            trig = {
                "trigger_type": "ADVERSE_SPIKE",
                "trigger_reason": f"Adverse score spiked to {adverse_score:.1f} with loss={r_bp:.1f}bp",
                "enhanced_factor": "ADVERSE_SPIKE",
                "adverse_score": adverse_score,
                "shadow_exit_time": current_time,
                "shadow_hold_sec": round(sec, 2),
                "shadow_pnl_bp": round(r_bp, 4),
                "r_bp": round(r_bp, 4),
                "mid_price": mid_price,
                "total_bid_depth": total_bid_depth,
            }
            self.base_sentinel.shadow_triggered = True
            self.base_sentinel.shadow_exit_info = trig
            return trig

        # 3. Enhanced Trigger B: Reverse Liquidity Vacuum Exit
        # 保有中に自分の足場（買いならBid板）が蒸発
        if is_vacuum and r_bp < 0.0 and cushion < 15.0:
            trig = {
                "trigger_type": "VACUUM_EVAPORATION",
                "trigger_reason": f"Orderbook evaporated during position hold (vac_score={vacuum_score:.2f})",
                "enhanced_factor": "VACUUM_EVAPORATION",
                "vacuum_score": vacuum_score,
                "shadow_exit_time": current_time,
                "shadow_hold_sec": round(sec, 2),
                "shadow_pnl_bp": round(r_bp, 4),
                "r_bp": round(r_bp, 4),
                "mid_price": mid_price,
                "total_bid_depth": total_bid_depth,
            }
            self.base_sentinel.shadow_triggered = True
            self.base_sentinel.shadow_exit_info = trig
            return trig

        # 4. Enhanced Trigger C: Orderbook Collapse Exit
        # クッション消失 かつ MicroDev がポジション逆行へ急加速
        if side == "BUY" and cushion < 10.0 and micro_dev < -20.0 and micro_accel < -25.0:
            trig = {
                "trigger_type": "ORDERBOOK_COLLAPSE",
                "trigger_reason": f"Bid cushion collapsed ({cushion:.1f}BTC) & micro_dev={micro_dev:.1f}",
                "enhanced_factor": "ORDERBOOK_COLLAPSE",
                "micro_dev": micro_dev,
                "shadow_exit_time": current_time,
                "shadow_hold_sec": round(sec, 2),
                "shadow_pnl_bp": round(r_bp, 4),
                "r_bp": round(r_bp, 4),
                "mid_price": mid_price,
                "total_bid_depth": total_bid_depth,
            }
            self.base_sentinel.shadow_triggered = True
            self.base_sentinel.shadow_exit_info = trig
            return trig

        return None


class Tf2bRvlDryRun:
    """TF2B_RVL = StateA × Entry Veto 3-Layer × Enhanced Sentinel 4-Lane ANOVA Dry-Run."""

    def __init__(
        self,
        *,
        symbol: str = "FX_BTC_JPY",
        interval_sec: float = 1.0,
        report_interval_sec: float = 3600.0,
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
        self.trade_seq = 0
        self.last_state_a = 0.0

        # Defense Layer Components
        self.adverse_engine = AdverseScoreEngine(save_dir=str(AG / "data"))
        self.vacuum_agent = LiquidityVacuumAgent(history_len=60)
        self.market_shock = MarketShockSentinel()

        # Enhanced Sentinels per lane
        self.sentinel_l0 = EnhancedRiskSentinel(enable_observe=True, wire_orders=False)
        self.sentinel_l2 = EnhancedRiskSentinel(enable_observe=True, wire_orders=False)
        self.sentinel_l3 = EnhancedRiskSentinel(enable_observe=True, wire_orders=False)

        self.notifier = QuantDiscordNotifier()
        self.bus = EventBus()
        self.logger = ParquetBatchLogger(flush_interval_sec=60.0, batch_size=200)
        self.ingestion = MarketDataIngestion(self.bus, self.logger, product_code=symbol)
        if self.market_source == SOURCE_SHARED:
            self.feed: Any = FeederBoardSource(self.ingestion)
        else:
            self.feed = LiveBoardFeed(self.ingestion, product_code=symbol)

        self._drift: Deque[Tuple[float, float]] = deque(maxlen=4000)
        self.imb_hist: Deque[float] = deque(maxlen=CALIB_WINDOW)
        self.ask_hist: Deque[float] = deque(maxlen=CALIB_WINDOW)
        self.bid_hist: Deque[float] = deque(maxlen=CALIB_WINDOW)
        self.cuts: Dict[str, Any] = {"imb": None, "ask": None, "bid": None}

        # Rolling AE tracking
        self.recent_ae_1s: Deque[float] = deque(maxlen=50)
        self.recent_ae_3s: Deque[float] = deque(maxlen=50)

        self.pos: Dict[str, Optional[VirtualPos]] = {
            LANE_L0: None,
            LANE_L1: None,
            LANE_L2: None,
            LANE_L3: None,
        }
        self.hist: Dict[str, List[Dict[str, Any]]] = {
            LANE_L0: [],
            LANE_L1: [],
            LANE_L2: [],
            LANE_L3: [],
        }

        # Statistics & Gate Counters
        self.stats: Dict[str, Any] = {
            "state_a_signals": 0,
            "entries_ctrl": 0,
            "entries_l1": 0,
            "entries_l2": 0,
            "entries_rvl": 0,
            "exits_ctrl": 0,
            "exits_l1": 0,
            "exits_l2": 0,
            "exits_rvl": 0,
            "sentinel_triggers_ctrl": 0,
            "sentinel_triggers_l2": 0,
            "sentinel_triggers_rvl": 0,
            "sentinel_exits_l2": 0,
            "sentinel_exits_rvl": 0,
            "ctrl_shadow_fires": 0,
            "ctrl_exits_with_shadow": 0,
            "sentinel_alone_bp": 0.0,
            "total_saved_bp": 0.0,
        }

        # Veto Attribution Tracking
        self.veto_stats: Dict[str, Any] = {
            "adverse_vetos": 0,
            "vacuum_vetos": 0,
            "news_vetos": 0,
            "adverse_saved_bp": 0.0,
            "vacuum_saved_bp": 0.0,
            "news_saved_bp": 0.0,
            "opportunity_loss_bp": 0.0,
        }

    def _sma30(self, now: float) -> float:
        cutoff = now - 30.0
        pts = [v for ts, v in self._drift if ts >= cutoff]
        return sum(pts) / len(pts) if pts else 0.0

    def _update_calibration(self, imb: float, ask: float, bid: float) -> None:
        if math.isfinite(imb):
            self.imb_hist.append(imb)
        if math.isfinite(ask) and ask > 0:
            self.ask_hist.append(ask)
        if math.isfinite(bid) and bid > 0:
            self.bid_hist.append(bid)
        if len(self.imb_hist) >= CALIB_MIN:
            xs = list(self.imb_hist)
            self.cuts["imb"] = (_pct(xs, 1 / 3), _pct(xs, 2 / 3))
        if len(self.ask_hist) >= CALIB_MIN:
            xs = list(self.ask_hist)
            self.cuts["ask"] = (_pct(xs, 1 / 3), _pct(xs, 2 / 3))
        if len(self.bid_hist) >= CALIB_MIN:
            xs = list(self.bid_hist)
            self.cuts["bid"] = (_pct(xs, 1 / 3), _pct(xs, 2 / 3))

    def _state_a(self, imb: float, ask: float, bid: float) -> bool:
        if any(self.cuts[k] is None for k in ("imb", "ask", "bid")):
            return False
        ilo, ihi = self.cuts["imb"]
        alo, ahi = self.cuts["ask"]
        blo, bhi = self.cuts["bid"]
        return (
            _tercile(imb, ilo, ihi) == "high"
            and _tercile(ask, alo, ahi) == "low"
            and _tercile(bid, blo, bhi) == "high"
        )

    @staticmethod
    def _bp(side: str, entry: float, mid: float) -> float:
        raw = (mid - entry) / entry * 1e4 if entry > 0 else 0.0
        return raw if side == "buy" else -raw

    def _baseline_exit_reason(
        self, pos: VirtualPos, now: float, mid: float, bp: float
    ) -> Optional[str]:
        age = now - pos.entry_ts
        if bp >= TP_BP:
            return "TAKE_PROFIT_15BP"
        if pos.peak_mfe >= TRAIL_ARM_MFE_BP and age >= MIN_HOLD_BEFORE_TRAIL_SEC:
            pos.trail_armed = True
        if pos.trail_armed and (pos.peak_mfe - bp) >= TRAIL_STOP_BP:
            return "TRAIL_STOP"
        if age >= MAX_HOLD_SEC:
            return "MAX_HOLD"
        return None

    def _evaluate_adverse_score(self, snap, now: float) -> Dict[str, Any]:
        """Compute integrated Adverse Score (0〜100)."""
        ae_1s_avg = (
            sum(self.recent_ae_1s) / len(self.recent_ae_1s) if self.recent_ae_1s else None
        )
        ae_3s_avg = (
            sum(self.recent_ae_3s) / len(self.recent_ae_3s) if self.recent_ae_3s else None
        )
        latency = float(getattr(snap, "latency_ms", 15.0) or 15.0)
        micro_dev = float(getattr(snap, "micro_dev", 0.0) or 0.0)

        # Toxic score estimation from taker imbalance
        tb = float(getattr(snap, "taker_volume_bid", 0.0) or 0.0)
        ta = float(getattr(snap, "taker_volume_ask", 0.0) or 0.0)
        tot_t = tb + ta
        toxic_score = (ta / (tot_t + 1e-5)) * 100.0 if tot_t > 0.05 else 20.0

        score_dict = self.adverse_engine.calculate_adverse_score(
            ae_1s=ae_1s_avg,
            ae_3s=ae_3s_avg,
            mae_bp=None,
            toxic_score=toxic_score,
            capture_rate_pct=60.0,
            latency_ms=latency,
            inventory_btc=0.0,
            holding_time_sec=0.0,
            micro_dev=micro_dev,
        )
        adv_score = score_dict.get("adverse_score", 30.0)

        # Veto criteria: score >= 70 or (ae_1s <= -1.5 and latency > 50)
        is_veto = (adv_score >= 70.0) or (
            ae_1s_avg is not None and ae_1s_avg <= -1.5 and latency > 50.0
        )
        return {
            "veto": is_veto,
            "adverse_score": adv_score,
            "level": score_dict.get("level", "SAFE"),
            "latency_ms": latency,
            "ae_1s_avg": ae_1s_avg,
        }

    def _rvl_entry_gate(self, snap, now: float) -> Tuple[bool, Dict[str, Any]]:
        """
        Unified Defense Entry Gate:
        1. News Shock Veto
        2. Liquidity Vacuum Veto
        3. Adverse Score Veto
        """
        # 1. News Shock Veto
        shock = self.market_shock.get_current_shock()
        if shock.shock_active and shock.shock_level in ("warning", "critical"):
            self.veto_stats["news_vetos"] += 1
            info = {
                "veto_agent": "news",
                "reason": shock.event_name,
                "level": shock.shock_level,
                "action": shock.recommended_action,
            }
            _append(VETO_PATH, {"event": "VETO_NEWS", "ts": _iso(), "data": info})
            _log(f"[RVL GATE] 🚨 VETO NEWS: {shock.event_name} ({shock.shock_level})")
            return False, info

        # 2. Liquidity Vacuum Veto
        vac = self.vacuum_agent.on_tick(snap, now=now)
        if vac.get("is_vacuum") and vac.get("risk_level") in (
            "CRITICAL_EVAPORATION",
            "VACUUM_WARNING",
        ):
            self.veto_stats["vacuum_vetos"] += 1
            info = {
                "veto_agent": "vacuum",
                "reason": vac.get("risk_level"),
                "vacuum_score": vac.get("vacuum_score"),
                "micro_accel": vac.get("micro_accel", 0.0),
            }
            _append(VETO_PATH, {"event": "VETO_VACUUM", "ts": _iso(), "data": info})
            _log(
                f"[RVL GATE] 🌪 VETO VACUUM: {vac.get('risk_level')} score={vac.get('vacuum_score')}"
            )
            return False, info

        # 3. Adverse Score Veto
        adv = self._evaluate_adverse_score(snap, now)
        if adv.get("veto"):
            self.veto_stats["adverse_vetos"] += 1
            info = {
                "veto_agent": "adverse",
                "reason": f"Adverse score {adv.get('adverse_score'):.1f} ({adv.get('level')})",
                "adverse_score": adv.get("adverse_score"),
                "latency_ms": adv.get("latency_ms"),
            }
            _append(VETO_PATH, {"event": "VETO_ADVERSE", "ts": _iso(), "data": info})
            _log(
                f"[RVL GATE] 🛡 VETO ADVERSE: score={adv.get('adverse_score'):.1f} latency={adv.get('latency_ms'):.1f}ms"
            )
            return False, info

        # All Gates Passed
        return True, {
            "veto_agent": None,
            "adverse_score": adv.get("adverse_score"),
            "vacuum_score": vac.get("vacuum_score"),
            "vacuum_risk": vac.get("risk_level"),
        }

    def _open_lane(
        self,
        lane: str,
        mid: float,
        now: float,
        flags: Dict[str, Any],
        sentinel: Optional[EnhancedRiskSentinel],
        entry_stat: str,
        tag: str,
    ) -> None:
        if self.pos[lane] is not None:
            return
        self.trade_seq += 1
        tid = self.trade_seq
        self.pos[lane] = VirtualPos(
            lane=lane,
            trade_id=tid,
            entry_ts=now,
            entry_price=mid,
            flags=dict(flags),
        )
        if sentinel is not None:
            sentinel.on_position_entry(tid, mid, now, side="BUY")
        self.stats[entry_stat] += 1
        _append(
            AUDIT_PATH,
            {
                "event": "ENTRY",
                "ts": _iso(),
                "data": {"lane": lane, "price": mid, "trade_id": tid, "flags": flags},
            },
        )
        _log(f"[{lane}] ENTRY BUY @ {mid:,.0f} {tag}")

    def _close(
        self,
        lane: str,
        pos: VirtualPos,
        now: float,
        fill: float,
        reason: str,
        sentinel: Optional[EnhancedRiskSentinel],
        *,
        sentinel_info: Optional[Dict[str, Any]] = None,
    ) -> None:
        bp = self._bp(pos.side, pos.entry_price, fill)
        hold = now - pos.entry_ts
        shadow = pos.shadow_sentinel_exit
        if shadow is None and sentinel is not None:
            shadow = sentinel.shadow_exit_info
        if shadow is None:
            shadow = sentinel_info
        shadow_triggered = bool(shadow) or bool(sentinel and sentinel.shadow_triggered)

        # NeverGreen check: trade never reached +0.1bp and ended in loss
        is_never_green = (pos.peak_mfe <= 0.1) and (bp < 0.0)

        pnl_jpy = round(bp / 1e4 * pos.entry_price * LOT_BTC, 1)
        row = {
            "ts": now,
            "lane": lane,
            "trade_id": pos.trade_id,
            "side": pos.side,
            "entry_price": pos.entry_price,
            "exit_price": fill,
            "pnl_bp": round(bp, 4),
            "pnl_jpy": pnl_jpy,
            "mfe_bp": round(pos.mfe_bp, 4),
            "mae_bp": round(pos.mae_bp, 4),
            "ae_1s": round(pos.ae_1s, 4) if pos.ae_1s is not None else None,
            "ae_3s": round(pos.ae_3s, 4) if pos.ae_3s is not None else None,
            "is_never_green": is_never_green,
            "hold_sec": round(hold, 2),
            "exit_reason": reason,
            "flags": pos.flags,
            "is_win": bp > 0,
        }

        # Track AE for rolling stats
        if pos.ae_1s is not None:
            self.recent_ae_1s.append(pos.ae_1s)
        if pos.ae_3s is not None:
            self.recent_ae_3s.append(pos.ae_3s)

        sentinel_alone_bp: Optional[float] = None
        if lane == LANE_L0 and shadow:
            sh_pnl = float(shadow.get("shadow_pnl_bp") or 0.0)
            sh_hold = float(shadow.get("shadow_hold_sec") or 0.0)
            sentinel_alone_bp = round(sh_pnl - bp, 4)
            row["ctrl_shadow_pnl_bp"] = sh_pnl
            row["ctrl_shadow_hold_sec"] = sh_hold
            row["ctrl_shadow_trigger"] = shadow.get("trigger_type")
            row["sentinel_alone_bp"] = sentinel_alone_bp
            self.stats["ctrl_exits_with_shadow"] += 1
            self.stats["sentinel_alone_bp"] = round(
                float(self.stats["sentinel_alone_bp"]) + sentinel_alone_bp, 4
            )
            _append(
                CTRL_SHADOW_PATH,
                {
                    "event": "ctrl_shadow_resolved",
                    "ts": _iso(),
                    "ts_unix": now,
                    "lane": LANE_L0,
                    "trade_id": pos.trade_id,
                    "entry_price": pos.entry_price,
                    "actual_pnl_bp": row["pnl_bp"],
                    "actual_hold_sec": row["hold_sec"],
                    "actual_exit_reason": reason,
                    "shadow_pnl_bp": sh_pnl,
                    "shadow_hold_sec": sh_hold,
                    "trigger_type": shadow.get("trigger_type"),
                    "sentinel_alone_bp": sentinel_alone_bp,
                    "lead_time_sec": round(hold - sh_hold, 2),
                    "resolved": True,
                },
            )

        _append(LEDGER_PATH, row)
        rec = {
            "trade_id": pos.trade_id,
            "pnl_bp": row["pnl_bp"],
            "hold_sec": row["hold_sec"],
            "exit_reason": reason,
        }
        if sentinel is not None:
            sentinel.on_position_exit(rec)

        cmp = {
            "ts": _iso(),
            "lane": lane,
            "trade_id": pos.trade_id,
            "actual_pnl_bp": row["pnl_bp"],
            "actual_hold_sec": row["hold_sec"],
            "actual_exit_reason": reason,
            "sentinel_triggered": shadow_triggered,
            "sentinel_info": shadow,
        }
        if shadow:
            sh_pnl = float(shadow.get("shadow_pnl_bp") or 0.0)
            sh_hold = float(shadow.get("shadow_hold_sec") or 0.0)
            saved = round(sh_pnl - bp, 4)
            cmp["shadow_pnl_bp"] = sh_pnl
            cmp["delta_saved_bp"] = saved
            cmp["lead_time_sec"] = round(hold - sh_hold, 2)
            if sentinel_alone_bp is not None:
                cmp["sentinel_alone_bp"] = sentinel_alone_bp
            if lane in (LANE_L2, LANE_L3):
                self.stats["total_saved_bp"] = round(
                    float(self.stats["total_saved_bp"]) + max(0.0, saved), 4
                )

        _append(COMPARE_PATH, cmp)
        _append(AUDIT_PATH, {"event": "EXIT", "ts": _iso(), "data": row})
        extra = ""
        if sentinel_alone_bp is not None:
            extra = f" sentinel_alone={sentinel_alone_bp:+.2f}bp"
        _log(f"[{lane}] EXIT {reason} pnl={bp:+.2f}bp hold={hold:.0f}s{extra}")

        self.hist[lane].append(row)
        self.pos[lane] = None
        exit_key = {
            LANE_L0: "exits_ctrl",
            LANE_L1: "exits_l1",
            LANE_L2: "exits_l2",
            LANE_L3: "exits_rvl",
        }[lane]
        self.stats[exit_key] += 1

    def _record_ctrl_shadow(self, pos: VirtualPos, trig: Dict[str, Any], now: float) -> None:
        if pos.shadow_sentinel_exit is not None:
            return
        shadow = dict(trig)
        shadow.setdefault("trade_id", pos.trade_id)
        shadow.setdefault("entry_price", pos.entry_price)
        shadow.setdefault("entry_ts", pos.entry_ts)
        pos.shadow_sentinel_exit = shadow
        self.stats["ctrl_shadow_fires"] += 1
        row = {
            "event": "ctrl_shadow_sentinel_exit",
            "ts": _iso(),
            "ts_unix": now,
            "lane": LANE_L0,
            "trade_id": pos.trade_id,
            "entry_price": pos.entry_price,
            "entry_ts": pos.entry_ts,
            "shadow_exit_time": shadow.get("shadow_exit_time", now),
            "shadow_hold_sec": shadow.get("shadow_hold_sec"),
            "shadow_pnl_bp": shadow.get("shadow_pnl_bp"),
            "trigger_type": shadow.get("trigger_type"),
            "trigger_reason": shadow.get("trigger_reason"),
            "r_bp": shadow.get("r_bp"),
            "mid_price": shadow.get("mid_price"),
            "total_bid_depth": shadow.get("total_bid_depth"),
        }
        _append(CTRL_SHADOW_PATH, row)
        _log(
            f"[L0 CTRL] SHADOW Sentinel fire: {shadow.get('trigger_type')} "
            f"r_bp={shadow.get('r_bp')} hold={shadow.get('shadow_hold_sec')}s"
        )

    def _try_enter(self, snap, now: float, state_a: bool) -> None:
        if not state_a:
            return
        if now - self.last_state_a < STATE_A_COOLDOWN_SEC:
            return
        mid = float(snap.mid_price or 0.0)
        if mid <= 0:
            return
        self.last_state_a = now
        self.stats["state_a_signals"] += 1

        # L0: Pure Control Baseline (Raw State A - Unfiltered)
        self._open_lane(
            LANE_L0,
            mid,
            now,
            {"entry": "STATE_A_RAW"},
            self.sentinel_l0,
            "entries_ctrl",
            "STATE_A_RAW",
        )

        # L2: Sentinel-Only Lane (Raw State A Entry · Sentinel Exit)
        self._open_lane(
            LANE_L2,
            mid,
            now,
            {"entry": "STATE_A_RAW"},
            self.sentinel_l2,
            "entries_l2",
            "STATE_A_RAW",
        )

        # Check Defense Entry Gate for L1 and L3
        gate_ok, gate_info = self._rvl_entry_gate(snap, now)
        if not gate_ok:
            _log(f"[RVL VETO] Blocked State A for L1/L3: {gate_info.get('reason')}")
            return

        # Passed Defense Gate:
        # L1: Veto Only (Defense Filtered Entry · Baseline Exit)
        self._open_lane(
            LANE_L1,
            mid,
            now,
            {"entry": "STATE_A+VETO", "gate": gate_info},
            None,
            "entries_l1",
            "STATE_A+VETO",
        )

        # L3: Full RVL (Defense Filtered Entry · Enhanced Sentinel Exit)
        self._open_lane(
            LANE_L3,
            mid,
            now,
            {"entry": "STATE_A+VETO", "gate": gate_info},
            self.sentinel_l3,
            "entries_rvl",
            "STATE_A+RVL_STACK",
        )

    def _sentinel_kwargs(self, snap, now: float, pos: VirtualPos) -> Dict[str, Any]:
        adv = self._evaluate_adverse_score(snap, now)
        vac = self.vacuum_agent.on_tick(snap, now=now)
        return dict(
            current_time=now,
            mid_price=float(snap.mid_price or 0.0),
            best_bid=float(snap.best_bid or 0.0),
            best_ask=float(snap.best_ask or 0.0),
            bid_depth_1=float(snap.bid_depth_1 or 0.0),
            ask_depth_1=float(snap.ask_depth_1 or 0.0),
            total_bid_depth=float(
                getattr(snap, "total_bid_depth", 0.0) or snap.bid_depth_1 or 0.0
            ),
            total_ask_depth=float(
                getattr(snap, "total_ask_depth", 0.0) or snap.ask_depth_1 or 0.0
            ),
            taker_volume_bid=float(snap.taker_volume_bid or 0.0),
            taker_volume_ask=float(snap.taker_volume_ask or 0.0),
            refill_rate=float(getattr(snap, "refill_rate", 0.0) or 0.0),
            cancel_rate=float(getattr(snap, "cancel_rate", 0.0) or 0.0),
            entry_price=pos.entry_price,
            entry_time=pos.entry_ts,
            side="BUY" if pos.side == "buy" else "SELL",
            adverse_score=adv.get("adverse_score", 0.0),
            is_vacuum=bool(vac.get("is_vacuum", False)),
            vacuum_score=float(vac.get("vacuum_score", 0.0)),
            micro_dev=float(getattr(snap, "micro_dev", 0.0) or 0.0),
            micro_accel=float(vac.get("micro_accel", 0.0)),
        )

    def _manage(self, snap, now: float) -> None:
        mid = float(snap.mid_price or 0.0)
        bid = float(snap.best_bid or mid)
        ask = float(snap.best_ask or mid)

        specs = [
            # lane, sentinel, exit_stat, observe_only_shadow
            (LANE_L0, self.sentinel_l0, None, True),
            (LANE_L1, None, None, False),
            (LANE_L2, self.sentinel_l2, "sentinel_exits_l2", False),
            (LANE_L3, self.sentinel_l3, "sentinel_exits_rvl", False),
        ]
        for lane, sent, exit_stat, observe_only in specs:
            pos = self.pos[lane]
            if pos is None:
                continue
            bp = self._bp(pos.side, pos.entry_price, mid)
            pos.mfe_bp = max(pos.mfe_bp, bp)
            pos.mae_bp = min(pos.mae_bp, bp)
            pos.peak_mfe = max(pos.peak_mfe, bp)

            # Record AE at 1s, 3s, 10s
            age = now - pos.entry_ts
            if pos.ae_1s is None and age >= 1.0:
                pos.ae_1s = bp
            if pos.ae_3s is None and age >= 3.0:
                pos.ae_3s = bp
            if pos.ae_10s is None and age >= 10.0:
                pos.ae_10s = bp

            # Sentinel Check
            if sent is not None:
                trig = sent.observe_tick(**self._sentinel_kwargs(snap, now, pos))
                if trig:
                    if observe_only:
                        self.stats["sentinel_triggers_ctrl"] += 1
                        self._record_ctrl_shadow(pos, trig, now)
                    else:
                        if lane == LANE_L2:
                            self.stats["sentinel_triggers_l2"] += 1
                        else:
                            self.stats["sentinel_triggers_rvl"] += 1
                        if exit_stat:
                            self.stats[exit_stat] += 1
                        fill = bid if pos.side == "buy" else ask
                        self._close(
                            lane,
                            pos,
                            now,
                            fill,
                            f"SENTINEL_{trig.get('trigger_type')}",
                            sent,
                            sentinel_info=trig,
                        )
                        continue

            # Baseline Exit Check
            reason = self._baseline_exit_reason(pos, now, mid, bp)
            if reason:
                fill = bid if pos.side == "buy" else ask
                self._close(lane, pos, now, fill, reason, sent)

    def _tick(self, snap, now: float) -> None:
        mid = float(snap.mid_price or 0.0)
        bid = float(snap.best_bid or 0.0)
        ask = float(snap.best_ask or 0.0)
        if mid <= 0 or bid <= 0 or ask <= 0:
            return

        imb = float(getattr(snap, "order_flow_imbalance", 0.0) or 0.0)
        b_d1 = float(snap.bid_depth_1 or 0.0)
        a_d1 = float(snap.ask_depth_1 or 0.0)
        self._update_calibration(imb, a_d1, b_d1)

        refill = float(getattr(snap, "refill_rate", 0.0) or 0.0)
        cancel = float(getattr(snap, "cancel_rate", 0.0) or 0.0)
        self._drift.append((now, refill - cancel))

        state_a = self._state_a(imb, a_d1, b_d1)
        self._manage(snap, now)
        self._try_enter(snap, now, state_a)

    def _calc_mdd(self, hist: List[Dict[str, Any]]) -> float:
        """Calculate Maximum Drawdown in bp."""
        if not hist:
            return 0.0
        peak = 0.0
        cum = 0.0
        mdd = 0.0
        for r in hist:
            cum += float(r.get("pnl_bp", 0.0))
            if cum > peak:
                peak = cum
            dd = peak - cum
            if dd > mdd:
                mdd = dd
        return round(-mdd, 2)

    def _calc_never_green_rate(self, hist: List[Dict[str, Any]]) -> float:
        if not hist:
            return 0.0
        ng = sum(1 for r in hist if r.get("is_never_green", False))
        return round(ng / len(hist), 4)

    def _calc_ae_avg(
        self, hist: List[Dict[str, Any]], field_name: str
    ) -> Tuple[float, float]:
        vals = [
            float(r[field_name])
            for r in hist
            if r.get(field_name) is not None and math.isfinite(r[field_name])
        ]
        return round(sum(vals) / len(vals), 2) if vals else 0.0, len(vals)

    @staticmethod
    def _window_stats(rows: List[Dict[str, Any]], hours: float) -> Dict[str, Any]:
        """直近 hours 時間のウィンドウ集計."""
        now = time.time()
        cutoff = now - hours * 3600.0
        recent = [t for t in rows if float(t.get("ts") or 0) >= cutoff]
        n = len(recent)
        wins = sum(1 for t in recent if t.get("is_win"))
        pnl_bp = sum(float(t.get("pnl_bp") or 0) for t in recent)
        pnl_jpy = sum(float(t.get("pnl_jpy") or 0) for t in recent)
        wr = (wins / n * 100.0) if n else 0.0
        return {
            "window_hours": hours,
            "trades": n,
            "wins": wins,
            "losses": n - wins,
            "win_rate": round(wr / 100.0, 4),
            "pnl_jpy": round(pnl_jpy, 1),
            "pnl_bp": round(pnl_bp, 2),
        }

    @staticmethod
    def _next_hourly_timestamp(ts: float) -> float:
        """次の毎時00分ジャストのUNIXタイムスタンプを算出."""
        dt = datetime.fromtimestamp(ts, JST)
        next_dt = (dt + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
        return next_dt.timestamp()

    def _lane_stats(self, lane: str) -> Dict[str, Any]:
        xs = self.hist[lane]
        n = len(xs)
        st_1h = self._window_stats(xs, 1.0)
        st_24h = self._window_stats(xs, 24.0)

        if n == 0:
            return {
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "win_rate": 0.0,
                "pnl_bp": 0.0,
                "pnl_jpy": 0.0,
                "ev_bp": 0.0,
                "profit_factor": 0.0,
                "mdd_bp": 0.0,
                "never_green_rate": 0.0,
                "ae_1s_avg": 0.0,
                "ae_3s_avg": 0.0,
                "stats_1h": st_1h,
                "stats_24h": st_24h,
                "position": "FLAT" if self.pos[lane] is None else "LONG",
            }
        wins = [r for r in xs if r["pnl_bp"] > 0]
        losses = [r for r in xs if r["pnl_bp"] < 0]
        pnl = sum(r["pnl_bp"] for r in xs)
        pnl_jpy = sum(r.get("pnl_jpy", 0.0) for r in xs)
        gross_win = sum(r["pnl_bp"] for r in wins)
        gross_loss = abs(sum(r["pnl_bp"] for r in losses))
        pf = round(gross_win / gross_loss, 2) if gross_loss > 1e-6 else 99.99
        mdd = self._calc_mdd(xs)
        ng_rate = self._calc_never_green_rate(xs)
        ae1, _ = self._calc_ae_avg(xs, "ae_1s")
        ae3, _ = self._calc_ae_avg(xs, "ae_3s")

        return {
            "trades": n,
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(len(wins) / n, 4),
            "pnl_bp": round(pnl, 2),
            "pnl_jpy": round(pnl_jpy, 1),
            "ev_bp": round(pnl / n, 2),
            "profit_factor": pf,
            "mdd_bp": mdd,
            "never_green_rate": ng_rate,
            "ae_1s_avg": ae1,
            "ae_3s_avg": ae3,
            "stats_1h": st_1h,
            "stats_24h": st_24h,
            "position": "FLAT" if self.pos[lane] is None else "LONG",
        }

    def metrics(self) -> Dict[str, Any]:
        l0 = self._lane_stats(LANE_L0)
        l1 = self._lane_stats(LANE_L1)
        l2 = self._lane_stats(LANE_L2)
        l3 = self._lane_stats(LANE_L3)

        l0_1h = l0["stats_1h"]
        l0_24h = l0["stats_24h"]
        l1_24h = l1["stats_24h"]
        l2_24h = l2["stats_24h"]
        l3_1h = l3["stats_1h"]
        l3_24h = l3["stats_24h"]

        anova = _anova(l0["pnl_bp"], l1["pnl_bp"], l2["pnl_bp"], l3["pnl_bp"])
        d_mdd = round(l3["mdd_bp"] - l0["mdd_bp"], 2)
        d_pnl = round(l3["pnl_bp"] - l0["pnl_bp"], 2)
        d_1h_bp = round(l3_1h["pnl_bp"] - l0_1h["pnl_bp"], 2)
        d_24h_bp = round(l3_24h["pnl_bp"] - l0_24h["pnl_bp"], 2)
        d_ng = round(l3["never_green_rate"] - l0["never_green_rate"], 4)
        saved_bp = float(self.stats.get("total_saved_bp", 0.0))

        return {
            "ts_jst": _jst(),
            "model": "TF2B_RVL",
            "elapsed_hours": round((time.time() - self.t0) / 3600.0, 3),
            "market_source": self.market_source,
            "wire": "NO",
            "stack": "StateA × Entry Veto 3-Layer × Enhanced Sentinel",
            "lanes": "L0_CTRL · L1_VETO · L2_SENT · L3_RVL",
            "TF2B_RVL_CTRL": l0,
            "TF2B_RVL_L1": l1,
            "TF2B_RVL_L2": l2,
            "TF2B_RVL": l3,
            "delta_pnl_bp": d_pnl,
            "delta_1h_bp": d_1h_bp,
            "delta_24h_bp": d_24h_bp,
            "kpi_comparison": {
                "delta_mdd_bp": d_mdd,
                "delta_pnl_bp": d_pnl,
                "delta_1h_bp": d_1h_bp,
                "delta_24h_bp": d_24h_bp,
                "delta_saved_bp": saved_bp,
                "delta_never_green_rate": d_ng,
                "ae_1s_diff": round(l3["ae_1s_avg"] - l0["ae_1s_avg"], 2),
                "ae_3s_diff": round(l3["ae_3s_avg"] - l0["ae_3s_avg"], 2),
            },
            "gate": dict(self.stats),
            "veto_stats": dict(self.veto_stats),
            "attribution_phase2": {
                "method": "four_lane_anova",
                **anova,
                "note": "veto=L1-L0 · sentinel=L2-L0 · interaction=L3-L1-L2+L0 · total=L3-L0",
            },
            "attribution_phase1": {
                "method": "ctrl_shadow_sentinel_exit",
                "ctrl_shadow_fires": int(self.stats["ctrl_shadow_fires"]),
                "ctrl_exits_with_shadow": int(self.stats["ctrl_exits_with_shadow"]),
                "sentinel_alone_bp": round(float(self.stats["sentinel_alone_bp"]), 4),
            },
            "calib_ready": all(self.cuts[k] is not None for k in ("imb", "ask", "bid")),
        }

    def _write_component_snapshot(self, m: Dict[str, Any]) -> None:
        a2 = m.get("attribution_phase2") or {}
        row = {
            "ts": _iso(),
            "date": datetime.now(JST).strftime("%Y-%m-%d"),
            "source": "live_snapshot",
            "veto_bp": a2.get("veto_bp"),
            "sentinel_bp": a2.get("sentinel_bp"),
            "interaction_bp": a2.get("interaction_bp"),
            "total_bp": a2.get("total_bp"),
            "l0_bp": a2.get("l0_bp"),
            "l1_bp": a2.get("l1_bp"),
            "l2_bp": a2.get("l2_bp"),
            "l3_bp": a2.get("l3_bp"),
            "n_l0": (m.get("TF2B_RVL_CTRL") or {}).get("trades"),
            "n_l1": (m.get("TF2B_RVL_L1") or {}).get("trades"),
            "n_l2": (m.get("TF2B_RVL_L2") or {}).get("trades"),
            "n_l3": (m.get("TF2B_RVL") or {}).get("trades"),
        }
        _append(COMPONENT_PATH, row)

    def save_state(self) -> None:
        m = self.metrics()
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(m, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(tmp, STATE_PATH)
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "LANE_LOCK.json").write_text(
            json.dumps(
                {
                    "lane": "TF2B_RVL",
                    "model": "TF2B_RVL",
                    "status": "RUNNING" if self.running else "STOPPED",
                    "wire": "NO",
                    "lanes": "L0_CTRL · L1_VETO · L2_SENT · L3_RVL",
                    "started_jst": datetime.fromtimestamp(self.t0, JST).strftime(
                        "%Y-%m-%d %H:%M:%S JST"
                    ),
                    "pid": os.getpid(),
                    "metrics": m,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def report(self, *, kind: str = "periodic") -> None:
        m = self.metrics()
        try:
            self.notifier.post_tf2b_rvl_dryrun(m, kind=kind)
        except Exception as exc:
            _log(f"discord warn: {exc}")
        _append(AUDIT_PATH, {"event": "REPORT", "ts": _iso(), "data": m})
        try:
            self._write_component_snapshot(m)
        except Exception as exc:
            _log(f"snapshot warn: {exc}")

    def stop(self, *args, **kwargs) -> None:
        _log("Stop signal received, shutting down gracefully...")
        self.running = False

    def run(self) -> None:
        PID_PATH.parent.mkdir(parents=True, exist_ok=True)
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        signal.signal(signal.SIGINT, self.stop)
        signal.signal(signal.SIGTERM, self.stop)

        _log(
            f"=== TF2B_RVL Dry-Run STARTED pid={os.getpid()} source={self.market_source} WIRE=NO ==="
        )
        self.feed.start()
        self.report(kind="start")
        next_hourly = self._next_hourly_timestamp(self.t0)

        last_snap = None
        try:
            while self.running:
                if STOP_FLAG.exists():
                    _log(f"Stop flag detected at {STOP_FLAG}, stopping...")
                    break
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

                if not (
                    last_snap.best_bid
                    and last_snap.best_ask
                    and last_snap.best_bid < last_snap.best_ask
                ):
                    time.sleep(0.2)
                    continue

                self._tick(last_snap, now)

                # Periodic State Save (every 10s)
                if now - self.last_state_save >= 10.0:
                    self.save_state()
                    self.last_state_save = now

                # Hourly Synchronized & Periodic Discord Report (毎時00分ジャスト または report_interval_sec 経過)
                if now >= next_hourly or (now - self.last_report >= self.report_interval_sec):
                    self.report(kind="periodic")
                    self.last_report = now
                    next_hourly = self._next_hourly_timestamp(now)

                time.sleep(0.05)

                time.sleep(0.05)
        finally:
            _log("Shutting down TF2B_RVL Dry-Run...")
            try:
                self.feed.stop()
            except Exception:
                pass
            self.running = False
            self.save_state()
            self.report(kind="final")
            if PID_PATH.exists():
                try:
                    PID_PATH.unlink()
                except Exception:
                    pass
            _log("TF2B_RVL Dry-Run STOPPED cleanly.")


def main():
    parser = argparse.ArgumentParser(description="TF2B_RVL Dry-Run 4-Lane ANOVA Runner")
    parser.add_argument("--symbol", default="FX_BTC_JPY", help="Symbol to observe")
    parser.add_argument("--interval", type=float, default=1.0, help="Tick loop interval sec")
    parser.add_argument(
        "--report-interval", type=float, default=3600.0, help="Report interval sec"
    )
    parser.add_argument(
        "--market-source", default="shared_feeder", help="Market data source"
    )
    args = parser.parse_args()

    runner = Tf2bRvlDryRun(
        symbol=args.symbol,
        interval_sec=args.interval,
        report_interval_sec=args.report_interval,
        market_source=args.market_source,
    )
    runner.run()


if __name__ == "__main__":
    main()
