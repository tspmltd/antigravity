#!/usr/bin/env python3
"""TF2B_SFV Dry-Run — State A × FBV × Sentinel (WIRE=NO).

Model name: **TF2B_SFV**

Stack (frozen thresholds · no retune):
  1. TF2B_10.15 State A — entry signal (High Imb + Low Ask + High Bid)
  2. FBV — FakeBO veto + LiquidityTruth bypass (entry filter)
  3. Sentinel — LiquidityAbsorptionSentinel as virtual exit

Phase 2 lanes (ANOVA observation · no threshold change):
  L0 TF2B_SFV_CTRL — StateA · baseline exit · Sentinel observe (Phase 1 shadow)
  L1 TF2B_SFV_L1   — StateA + FBV · baseline exit
  L2 TF2B_SFV_L2   — StateA · Sentinel exit (earlier wins vs baseline)
  L3 TF2B_SFV      — StateA + FBV · Sentinel exit (full stack)

  fbv_bp         = L1 − L0
  sentinel_bp    = L2 − L0
  interaction_bp = L3 − L1 − L2 + L0
  total_bp       = L3 − L0

Phase 1: ctrl_shadow_sentinel_exit on L0 first Sentinel fire.
Phase 3: component_pnl daily via aggregate_sfv_component_pnl.

Discord: periodic report · ENABLE_REAL_TRADING=false · no LIVE/PAPER touch.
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
from antigravity.quant_pipeline.liquidity_absorption_sentinel import (  # noqa: E402
    LiquidityAbsorptionSentinel,
)
from antigravity.quant_pipeline.liquidity_truth_layer import LiquidityTruthLayer  # noqa: E402
from antigravity.quant_pipeline.parquet_logger import ParquetBatchLogger  # noqa: E402
from antigravity.quant_pipeline.quant_discord_notifier import QuantDiscordNotifier  # noqa: E402

JST = timezone(timedelta(hours=9))
OUT = AG / "data" / "mm_research" / "tf2b_sfv_dryrun"
STATE_PATH = AG / "data" / "dryrun_tf2b_sfv_state.json"
PID_PATH = AG / "data" / "dryrun_tf2b_sfv.pid"
LOG_PATH = AG / "logs" / "dryrun_tf2b_sfv.log"
AUDIT_PATH = OUT / "audit.jsonl"
COMPARE_PATH = OUT / "sentinel_compare.jsonl"
LEDGER_PATH = OUT / "trades_ledger.jsonl"
CTRL_SHADOW_PATH = OUT / "ctrl_shadow_sentinel_exit.jsonl"
COMPONENT_PATH = OUT / "component_pnl.jsonl"
STOP_FLAG = AG / "data" / "TF2B_SFV_DRYRUN_STOP.flag"
LOT_BTC = 0.001  # virtual lot for yen attribution (DRYRUN)

LANE_L0 = "TF2B_SFV_CTRL"
LANE_L1 = "TF2B_SFV_L1"
LANE_L2 = "TF2B_SFV_L2"
LANE_L3 = "TF2B_SFV"

# Frozen from TF2B_10.15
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
    fbv = l1 - l0
    sent = l2 - l0
    inter = l3 - l1 - l2 + l0
    total = l3 - l0
    return {
        "l0_bp": round(l0, 4),
        "l1_bp": round(l1, 4),
        "l2_bp": round(l2, 4),
        "l3_bp": round(l3, 4),
        "fbv_bp": round(fbv, 4),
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
    flags: Dict[str, Any] = field(default_factory=dict)
    # Phase 1: CTRL first Sentinel fire (observe-only · does not exit CTRL)
    shadow_sentinel_exit: Optional[Dict[str, Any]] = None


class Tf2bSfvDryRun:
    """TF2B_SFV = StateA × FBV × Sentinel · 4-lane ANOVA observation."""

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

        self.truth = LiquidityTruthLayer(
            cushion_core_min=21.0,
            adverse_taker_max=0.20,
            penetration_max=3.0,
            sma30_min=-0.08,
        )
        # Separate sentinel instances per lane that uses Sentinel
        self.sentinel_l0 = LiquidityAbsorptionSentinel(enable_observe=True, wire_orders=False)
        self.sentinel_l2 = LiquidityAbsorptionSentinel(enable_observe=True, wire_orders=False)
        self.sentinel_l3 = LiquidityAbsorptionSentinel(enable_observe=True, wire_orders=False)
        # aliases for Phase-1 naming
        self.sentinel_ctrl = self.sentinel_l0
        self.sentinel_sfv = self.sentinel_l3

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
        # backward-compat aliases
        self.pos_ctrl = None  # type: ignore
        self.pos_sfv = None  # type: ignore
        self.hist_ctrl = self.hist[LANE_L0]
        self.hist_sfv = self.hist[LANE_L3]

        self.stats = {
            "state_a_signals": 0,
            "entries_ctrl": 0,
            "entries_l1": 0,
            "entries_l2": 0,
            "entries_sfv": 0,
            "gate_rejects": 0,
            "gate_spread_rejects": 0,
            "gate_microdev_rejects": 0,
            "gate_cushion_rejects": 0,
            "fakebo_hits": 0,
            "veto_held": 0,
            "fbv_decay_rejects": 0,
            "bypass_allowed": 0,
            "exits_ctrl": 0,
            "exits_l1": 0,
            "exits_l2": 0,
            "exits_sfv": 0,
            "sentinel_triggers_ctrl": 0,
            "sentinel_triggers_l2": 0,
            "sentinel_triggers_sfv": 0,
            "sentinel_exits_l2": 0,
            "sentinel_exits_sfv": 0,
            # Phase 1 attribution (CTRL path · Sentinel counterfactual)
            "ctrl_shadow_fires": 0,
            "ctrl_exits_with_shadow": 0,
            "sentinel_alone_bp": 0.0,
        }
        self._restore_ledger()

    def stop(self, *_a) -> None:
        self.running = False

    def _sync_aliases(self) -> None:
        self.pos_ctrl = self.pos[LANE_L0]
        self.pos_sfv = self.pos[LANE_L3]
        self.hist_ctrl = self.hist[LANE_L0]
        self.hist_sfv = self.hist[LANE_L3]

    def _restore_ledger(self) -> None:
        """Load last 48h exits so 1h/24h windows survive process restart."""
        if not LEDGER_PATH.exists():
            return
        cutoff = time.time() - 48 * 3600.0
        try:
            lines = LEDGER_PATH.read_text(encoding="utf-8").splitlines()
        except Exception:
            return
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            try:
                ts = float(row.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if ts < cutoff:
                continue
            lane = str(row.get("lane") or "")
            if lane in self.hist:
                self.hist[lane].append(row)
        alone = 0.0
        n_shadow = 0
        for row in self.hist[LANE_L0]:
            if row.get("sentinel_alone_bp") is None:
                continue
            try:
                alone += float(row["sentinel_alone_bp"])
                n_shadow += 1
            except (TypeError, ValueError):
                continue
        if n_shadow:
            self.stats["ctrl_exits_with_shadow"] = n_shadow
            self.stats["sentinel_alone_bp"] = round(alone, 4)
        self._sync_aliases()

    @staticmethod
    def _window_stats(rows: List[Dict[str, Any]], hours: float) -> Dict[str, Any]:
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
            "total_trades": n,
            "win_trades": wins,
            "loss_trades": n - wins,
            "win_rate_pct": round(wr, 1),
            "pnl_jpy": round(pnl_jpy, 1),
            "pnl_bp": round(pnl_bp, 2),
        }

    def _sma30(self, now: float) -> float:
        vals = [v for t, v in self._drift if now - t <= 30.0]
        return float(sum(vals) / len(vals)) if vals else 0.0

    def _fake_breakout(self, snap) -> bool:
        cancel = float(getattr(snap, "cancel_rate", 0.0) or 0.0)
        agg = float(getattr(snap, "taker_aggressiveness", 0.0) or 0.0)
        return bool(cancel >= 0.55 and agg < 0.15)

    def _update_cuts(self, imb: float, ask: float, bid: float) -> None:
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

    def _truth_buy(self, snap, now: float):
        cushion = float(getattr(snap, "total_bid_depth", 0.0) or snap.bid_depth_1 or 0.0)
        adverse = float(snap.taker_volume_ask or 0.0)
        d1 = float(snap.bid_depth_1 or 0.0)
        pen = adverse / (d1 + 1e-5)
        return self.truth.evaluate(
            cushion_btc=cushion,
            adverse_taker_btc=adverse,
            penetration=pen,
            sma30=self._sma30(now),
            bid_depth_1=d1,
        )

    @staticmethod
    def _bp(side: str, entry: float, mid: float) -> float:
        raw = (mid - entry) / entry * 1e4 if entry > 0 else 0.0
        return raw if side == "buy" else -raw

    def _baseline_exit_reason(self, pos: VirtualPos, now: float, mid: float, bp: float) -> Optional[str]:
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

    def _sentinel_kwargs(self, snap, now: float, pos: VirtualPos) -> Dict[str, Any]:
        return dict(
            current_time=now,
            mid_price=float(snap.mid_price or 0.0),
            best_bid=float(snap.best_bid or 0.0),
            best_ask=float(snap.best_ask or 0.0),
            bid_depth_1=float(snap.bid_depth_1 or 0.0),
            ask_depth_1=float(snap.ask_depth_1 or 0.0),
            total_bid_depth=float(getattr(snap, "total_bid_depth", 0.0) or snap.bid_depth_1 or 0.0),
            total_ask_depth=float(getattr(snap, "total_ask_depth", 0.0) or snap.ask_depth_1 or 0.0),
            taker_volume_bid=float(snap.taker_volume_bid or 0.0),
            taker_volume_ask=float(snap.taker_volume_ask or 0.0),
            refill_rate=float(getattr(snap, "refill_rate", 0.0) or 0.0),
            cancel_rate=float(getattr(snap, "cancel_rate", 0.0) or 0.0),
            entry_price=pos.entry_price,
            entry_time=pos.entry_ts,
            side="BUY" if pos.side == "buy" else "SELL",
        )

    def _record_ctrl_shadow(self, pos: VirtualPos, trig: Dict[str, Any], now: float) -> None:
        """Phase 1: lock first Sentinel fire on CTRL (observe only · no exit)."""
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
            "sma5": shadow.get("sma5"),
            "sma10": shadow.get("sma10"),
            "sma30": shadow.get("sma30"),
            "resolved": False,
        }
        _append(CTRL_SHADOW_PATH, row)
        _append(AUDIT_PATH, {"event": "CTRL_SHADOW_SENTINEL_EXIT", "ts": _iso(), "data": row})
        _log(
            f"[{LANE_L0}] SHADOW_SENTINEL {shadow.get('trigger_type')} "
            f"shadow_pnl={float(shadow.get('shadow_pnl_bp') or 0):+.2f}bp "
            f"hold={float(shadow.get('shadow_hold_sec') or 0):.0f}s "
            f"(observe only · baseline continues)"
        )

    def _entry_qualification_gate(self, snap, now: float) -> Tuple[bool, Dict[str, Any]]:
        """Layer 1: Entry Qualification Gate (Spread, Micro Dev, Cushion)."""
        mid = float(snap.mid_price or 0.0)
        bid = float(snap.best_bid or 0.0)
        ask = float(snap.best_ask or 0.0)
        if mid <= 0 or bid <= 0 or ask <= 0:
            return False, {"reason": "INVALID_PRICES"}

        spread_bp = (ask - bid) / mid * 10000.0 if mid > 0 else 0.0
        m_dev = float(getattr(snap, "micro_dev", 0.0) or 0.0)
        cush = float(getattr(snap, "total_bid_depth", 0.0) or snap.bid_depth_1 or 0.0)

        # 1. Spread Gate: spread <= 1.30 bp (reject illiquid wide spreads)
        if spread_bp > 1.30:
            self.stats["gate_spread_rejects"] += 1
            self.stats["gate_rejects"] += 1
            return False, {"gate": "SPREAD_WIDE", "spread_bp": round(spread_bp, 2)}

        # 2. Micro Dev Alignment Gate: for BUY, reject if micro price is plunging below mid
        if m_dev < -50.0:
            self.stats["gate_microdev_rejects"] += 1
            self.stats["gate_rejects"] += 1
            return False, {"gate": "MICRO_DEV_SINK", "micro_dev": round(m_dev, 1)}

        # 3. Cushion Gate: minimum bid cushion for safe fills
        if cush < 18.0:
            self.stats["gate_cushion_rejects"] += 1
            self.stats["gate_rejects"] += 1
            return False, {"gate": "THIN_CUSHION", "cushion": round(cush, 1)}

        return True, {
            "gate": "PASSED",
            "spread_bp": round(spread_bp, 2),
            "micro_dev": round(m_dev, 1),
            "cushion": round(cush, 1),
        }

    def _fbv_decision(self, snap, now: float) -> Tuple[bool, Dict[str, Any]]:
        """Layer 2: FBV 2.0 with Dynamic Momentum Decay Filter."""
        flags: Dict[str, Any] = {"entry": "STATE_A"}
        if not self._fake_breakout(snap):
            return True, flags
        self.stats["fakebo_hits"] += 1
        v = self._truth_buy(snap, now)
        if not v.should_bypass_veto:
            self.stats["veto_held"] += 1
            _append(
                AUDIT_PATH,
                {
                    "event": "FAKEBO_VETO_HELD",
                    "ts": _iso(),
                    "data": {"cluster": v.cluster_type, "metrics": v.metrics},
                },
            )
            _log(f"[FBV] SKIP FakeBO veto held cluster={v.cluster_type} (L3)")
            return False, flags

        # FBV 2.0 Momentum Decay Protection (filters out BAD bypass leakage cases)
        m_dev = float(getattr(snap, "micro_dev", 0.0) or 0.0)
        net_drift_30 = self._sma30(now)
        if m_dev < -20.0 or net_drift_30 < -0.04:
            self.stats["veto_held"] += 1
            self.stats["fbv_decay_rejects"] += 1
            _append(
                AUDIT_PATH,
                {
                    "event": "FAKEBO_VETO_HELD_MOMENTUM_DECAY",
                    "ts": _iso(),
                    "data": {
                        "cluster": v.cluster_type,
                        "micro_dev": round(m_dev, 1),
                        "sma30": round(net_drift_30, 4),
                    },
                },
            )
            _log(
                f"[FBV 2.0] SKIP FakeBO bypass rejected due to decay"
                f" micro_dev={m_dev:.1f} sma30={net_drift_30:.3f}"
            )
            return False, flags

        self.stats["bypass_allowed"] += 1
        flags["fbv_bypass"] = v.cluster_type
        flags["truth"] = v.metrics
        flags["micro_dev"] = round(m_dev, 1)
        flags["sma30"] = round(net_drift_30, 4)
        _append(
            AUDIT_PATH,
            {
                "event": "FAKEBO_VETO_BYPASS",
                "ts": _iso(),
                "data": {
                    "cluster": v.cluster_type,
                    "metrics": v.metrics,
                    "micro_dev": round(m_dev, 1),
                    "sma30": round(net_drift_30, 4),
                },
            },
        )
        return True, flags

    def _open_lane(
        self,
        lane: str,
        mid: float,
        now: float,
        flags: Dict[str, Any],
        sentinel: Optional[LiquidityAbsorptionSentinel],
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
        self._sync_aliases()

    def _close(
        self,
        lane: str,
        pos: VirtualPos,
        now: float,
        fill: float,
        reason: str,
        sentinel: Optional[LiquidityAbsorptionSentinel],
        *,
        sentinel_info: Optional[Dict[str, Any]] = None,
    ) -> None:
        bp = self._bp(pos.side, pos.entry_price, fill)
        hold = now - pos.entry_ts
        # Snapshot BEFORE on_position_exit (that call clears sentinel shadow state).
        shadow = pos.shadow_sentinel_exit
        if shadow is None and sentinel is not None:
            shadow = sentinel.shadow_exit_info
        if shadow is None:
            shadow = sentinel_info
        shadow_triggered = bool(shadow) or bool(sentinel and sentinel.shadow_triggered)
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
            "hold_sec": round(hold, 2),
            "exit_reason": reason,
            "flags": pos.flags,
            "is_win": bp > 0,
        }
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
            cmp["shadow_pnl_bp"] = sh_pnl
            cmp["delta_saved_bp"] = round(sh_pnl - bp, 4)
            cmp["lead_time_sec"] = round(hold - sh_hold, 2)
            if sentinel_alone_bp is not None:
                cmp["sentinel_alone_bp"] = sentinel_alone_bp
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
            LANE_L3: "exits_sfv",
        }[lane]
        self.stats[exit_key] += 1
        self._sync_aliases()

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

        # L0: Pure Control Group (StateA raw - baseline benchmark)
        self._open_lane(LANE_L0, mid, now, {"entry": "STATE_A"}, self.sentinel_l0, "entries_ctrl", "STATE_A")

        # Layer 1 Gate Check for filtered experimental lanes (L1, L2, L3)
        gate_ok, gate_info = self._entry_qualification_gate(snap, now)
        if not gate_ok:
            _log(f"[GATE] REJECT State A for L1/L2/L3: {gate_info.get('gate')}")
            _append(AUDIT_PATH, {"event": "ENTRY_GATE_REJECTED", "ts": _iso(), "data": gate_info})
            return

        # L1: State A + Layer 1 Gate (Entry Filter Only)
        self._open_lane(LANE_L1, mid, now, {"entry": "STATE_A+GATE", "gate": gate_info}, None, "entries_l1", "STATE_A+GATE")

        # L2: State A + Layer 1 Gate + Sentinel Exit
        self._open_lane(LANE_L2, mid, now, {"entry": "STATE_A+GATE", "gate": gate_info}, self.sentinel_l2, "entries_l2", "STATE_A+GATE")

        # Layer 2 FBV 2.0 Check for L3 (State A + Layer 1 Gate + FBV 2.0 + Sentinel Exit)
        fbv_ok, fbv_flags = self._fbv_decision(snap, now)
        if fbv_ok:
            l3_flags = dict(fbv_flags)
            l3_flags["gate"] = gate_info
            tag = f"STATE_A+GATE+{fbv_flags.get('fbv_bypass', 'NO_FAKEBO')}"
            self._open_lane(LANE_L3, mid, now, l3_flags, self.sentinel_l3, "entries_sfv", tag)

    def _manage(self, snap, now: float) -> None:
        mid = float(snap.mid_price or 0.0)
        bid = float(snap.best_bid or mid)
        ask = float(snap.best_ask or mid)

        specs = [
            # lane, sentinel, sentinel_exits, observe_only_shadow
            (LANE_L0, self.sentinel_l0, None, True),
            (LANE_L1, None, None, False),
            (LANE_L2, self.sentinel_l2, "sentinel_exits_l2", False),
            (LANE_L3, self.sentinel_l3, "sentinel_exits_sfv", False),
        ]
        for lane, sent, exit_stat, observe_only in specs:
            pos = self.pos[lane]
            if pos is None:
                continue
            bp = self._bp(pos.side, pos.entry_price, mid)
            pos.mfe_bp = max(pos.mfe_bp, bp)
            pos.mae_bp = min(pos.mae_bp, bp)
            pos.peak_mfe = max(pos.peak_mfe, bp)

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
                            self.stats["sentinel_triggers_sfv"] += 1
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

            reason = self._baseline_exit_reason(pos, now, mid, bp)
            if reason:
                fill = bid if pos.side == "buy" else ask
                self._close(lane, pos, now, fill, reason, sent)

    def _tick(self, snap, now: float) -> None:
        cancel = float(getattr(snap, "cancel_rate", 0.0) or 0.0)
        refill = float(getattr(snap, "refill_rate", 0.0) or 0.0)
        self._drift.append((now, refill - cancel))

        imb = float(getattr(snap, "imbalance", 0.0) or 0.0)
        ask_d = float(getattr(snap, "total_ask_depth", 0.0) or snap.ask_depth_1 or 0.0)
        bid_d = float(getattr(snap, "total_bid_depth", 0.0) or snap.bid_depth_1 or 0.0)
        self._update_cuts(imb, ask_d, bid_d)
        state_a = self._state_a(imb, ask_d, bid_d)

        self._manage(snap, now)
        self._try_enter(snap, now, state_a)

    def _lane_metrics(self, rows: List[Dict[str, Any]], pos: Optional[VirtualPos]) -> Dict[str, Any]:
        n = len(rows)
        wins = sum(1 for r in rows if r.get("is_win"))
        pnl = sum(float(r.get("pnl_bp") or 0) for r in rows)
        return {
            "trades": n,
            "wins": wins,
            "win_rate": round(wins / n, 4) if n else 0.0,
            "pnl_bp": round(pnl, 4),
            "ev_bp": round(pnl / n, 4) if n else 0.0,
            "position": (pos.side.upper() if pos else "FLAT"),
            "avg_mfe": round(sum(float(r.get("mfe_bp") or 0) for r in rows) / n, 4) if n else 0.0,
            "avg_mae": round(sum(float(r.get("mae_bp") or 0) for r in rows) / n, 4) if n else 0.0,
        }

    def _reporter_block(self, lane: str) -> Dict[str, Any]:
        m = self._lane_metrics(self.hist[lane], self.pos[lane])
        return {
            "position": m["position"],
            "total_trades": m["trades"],
            "win_trades": m["wins"],
            "total_pnl_bp": m["pnl_bp"],
            "total_pnl": round(sum(float(t.get("pnl_jpy") or 0) for t in self.hist[lane]), 1),
            "stats_1h": self._window_stats(self.hist[lane], 1.0),
            "stats_24h": self._window_stats(self.hist[lane], 24.0),
        }

    def metrics(self) -> Dict[str, Any]:
        self._sync_aliases()
        l0 = self._lane_metrics(self.hist[LANE_L0], self.pos[LANE_L0])
        l1 = self._lane_metrics(self.hist[LANE_L1], self.pos[LANE_L1])
        l2 = self._lane_metrics(self.hist[LANE_L2], self.pos[LANE_L2])
        l3 = self._lane_metrics(self.hist[LANE_L3], self.pos[LANE_L3])
        l0_1h = self._window_stats(self.hist[LANE_L0], 1.0)
        l0_24h = self._window_stats(self.hist[LANE_L0], 24.0)
        l3_1h = self._window_stats(self.hist[LANE_L3], 1.0)
        l3_24h = self._window_stats(self.hist[LANE_L3], 24.0)
        anova = _anova(l0["pnl_bp"], l1["pnl_bp"], l2["pnl_bp"], l3["pnl_bp"])
        return {
            "ts_jst": _jst(),
            "model": "TF2B_SFV",
            "elapsed_hours": round((time.time() - self.t0) / 3600.0, 3),
            "market_source": self.market_source,
            "wire": "NO",
            "stack": "StateA × FBV × Sentinel",
            "lanes": "L0_CTRL · L1_FBV · L2_SENT · L3_SFV",
            "TF2B_SFV_CTRL": {**l0, "stats_1h": l0_1h, "stats_24h": l0_24h},
            "TF2B_SFV_L1": l1,
            "TF2B_SFV_L2": l2,
            "TF2B_SFV": {**l3, "stats_1h": l3_1h, "stats_24h": l3_24h},
            "tf2b_sfv": self._reporter_block(LANE_L3),
            "tf2b_sfv_ctrl": self._reporter_block(LANE_L0),
            "tf2b_sfv_l1": self._reporter_block(LANE_L1),
            "tf2b_sfv_l2": self._reporter_block(LANE_L2),
            "delta_pnl_bp": round(l3["pnl_bp"] - l0["pnl_bp"], 4),
            "delta_ev_bp": round(l3["ev_bp"] - l0["ev_bp"], 4),
            "delta_1h_bp": round(l3_1h["pnl_bp"] - l0_1h["pnl_bp"], 2),
            "delta_24h_bp": round(l3_24h["pnl_bp"] - l0_24h["pnl_bp"], 2),
            "gate": dict(self.stats),
            "attribution_phase1": {
                "method": "ctrl_shadow_sentinel_exit",
                "ctrl_shadow_fires": int(self.stats["ctrl_shadow_fires"]),
                "ctrl_exits_with_shadow": int(self.stats["ctrl_exits_with_shadow"]),
                "sentinel_alone_bp": round(float(self.stats["sentinel_alone_bp"]), 4),
                "note": "Sentinel単独(Phase1) ≈ Σ(shadow_pnl − actual_pnl) on L0 path",
            },
            "attribution_phase2": {
                "method": "four_lane_anova",
                **anova,
                "note": "fbv=L1-L0 · sentinel=L2-L0 · interaction=L3-L1-L2+L0 · total=L3-L0",
            },
            "calib_ready": all(self.cuts[k] is not None for k in ("imb", "ask", "bid")),
            "n_calib": {
                "imb": len(self.imb_hist),
                "ask": len(self.ask_hist),
                "bid": len(self.bid_hist),
            },
        }

    def _write_component_snapshot(self, m: Dict[str, Any]) -> None:
        """Phase 3 lite: append running ANOVA snapshot for DuckDB ingest."""
        a2 = m.get("attribution_phase2") or {}
        row = {
            "ts": _iso(),
            "date": datetime.now(JST).strftime("%Y-%m-%d"),
            "source": "live_snapshot",
            "fbv_bp": a2.get("fbv_bp"),
            "sentinel_bp": a2.get("sentinel_bp"),
            "interaction_bp": a2.get("interaction_bp"),
            "total_bp": a2.get("total_bp"),
            "l0_bp": a2.get("l0_bp"),
            "l1_bp": a2.get("l1_bp"),
            "l2_bp": a2.get("l2_bp"),
            "l3_bp": a2.get("l3_bp"),
            "n_l0": (m.get("TF2B_SFV_CTRL") or {}).get("trades"),
            "n_l1": (m.get("TF2B_SFV_L1") or {}).get("trades"),
            "n_l2": (m.get("TF2B_SFV_L2") or {}).get("trades"),
            "n_l3": (m.get("TF2B_SFV") or {}).get("trades"),
        }
        _append(COMPONENT_PATH, row)

    def save_state(self) -> None:
        m = self.metrics()
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, STATE_PATH)
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "LANE_LOCK.json").write_text(
            json.dumps(
                {
                    "lane": "TF2B_SFV",
                    "model": "TF2B_SFV",
                    "status": "RUNNING" if self.running else "STOPPED",
                    "wire": "NO",
                    "lanes": "L0_CTRL · L1_FBV · L2_SENT · L3_SFV",
                    "started_jst": datetime.fromtimestamp(self.t0, JST).strftime("%Y-%m-%d %H:%M:%S JST"),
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
            self.notifier.post_tf2b_sfv_dryrun(m, kind=kind)
        except Exception as exc:
            _log(f"discord warn: {exc}")
        _append(AUDIT_PATH, {"event": "REPORT", "ts": _iso(), "data": m})
        try:
            self._write_component_snapshot(m)
        except Exception as exc:
            _log(f"component_pnl warn: {exc}")
        try:
            from antigravity.quant_pipeline.aggregate_sfv_component_pnl import (  # noqa: WPS433
                aggregate_daily,
            )

            aggregate_daily(write_parquet=True)
        except Exception as exc:
            _log(f"phase3 aggregate warn: {exc}")
        attr1 = m.get("attribution_phase1") or {}
        attr2 = m.get("attribution_phase2") or {}
        _log(
            f"[REPORT/{kind}] L3={m['TF2B_SFV']['pnl_bp']:+.2f} L0={m['TF2B_SFV_CTRL']['pnl_bp']:+.2f} "
            f"Δ={m['delta_pnl_bp']:+.2f} "
            f"fbv={float(attr2.get('fbv_bp') or 0):+.1f} "
            f"sent={float(attr2.get('sentinel_bp') or 0):+.1f} "
            f"inter={float(attr2.get('interaction_bp') or 0):+.1f} "
            f"A={m['gate']['state_a_signals']} "
            f"p1_alone={float(attr1.get('sentinel_alone_bp') or 0):+.2f}bp"
        )

    def run(self) -> int:
        OUT.mkdir(parents=True, exist_ok=True)
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        signal.signal(signal.SIGINT, self.stop)
        signal.signal(signal.SIGTERM, self.stop)
        _log(
            f"START TF2B_SFV dryrun lanes=L0/L1/L2/L3 stack=StateA×FBV×Sentinel "
            f"source={self.market_source} report={self.report_interval_sec}s WIRE=NO"
        )
        self.feed.start()
        self.report(kind="start")
        last_snap = None
        try:
            while self.running:
                if STOP_FLAG.exists():
                    _log("stop_flag")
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
                if not (last_snap.best_bid and last_snap.best_ask and last_snap.best_bid < last_snap.best_ask):
                    time.sleep(0.2)
                    continue
                self._tick(last_snap, now)
                if now - self.last_state_save >= 10.0:
                    self.save_state()
                    self.last_state_save = now
                if now - self.last_report >= self.report_interval_sec:
                    self.report(kind="periodic")
                    self.last_report = now
                time.sleep(0.05)
        finally:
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
            lock = OUT / "LANE_LOCK.json"
            if lock.exists():
                try:
                    d = json.loads(lock.read_text(encoding="utf-8"))
                    d["status"] = "STOPPED"
                    d["stopped_jst"] = _jst()
                    lock.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                except Exception:
                    pass
            _log("STOPPED TF2B_SFV dryrun")
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="TF2B_SFV Dry-Run (4-lane ANOVA · StateA × FBV × Sentinel)")
    ap.add_argument("--symbol", default="FX_BTC_JPY")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--report-interval", type=float, default=3600.0)
    ap.add_argument("--market-source", default=os.environ.get("MARKET_SOURCE", "shared_feeder"))
    args = ap.parse_args()
    me = os.getpid()
    needle = "antigravity.quant_pipeline.run_dryrun_tf2b_sfv"
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if needle in cmd and "python" in cmd:
            print(f"REFUSE: already running pid={pid}", file=sys.stderr)
            return 2
    os.environ["ENABLE_REAL_TRADING"] = "false"
    return Tf2bSfvDryRun(
        symbol=args.symbol,
        interval_sec=args.interval,
        report_interval_sec=args.report_interval,
        market_source=args.market_source,
    ).run()


if __name__ == "__main__":
    raise SystemExit(main())
