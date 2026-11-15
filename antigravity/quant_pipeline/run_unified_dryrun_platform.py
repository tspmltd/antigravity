#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified Multi-Strategy DRYRUN Platform (WIRE=NO).

Runs all DRYRUN strategies and signal cells in a SINGLE Python process:
  - Single Ingestion Loop (Reads shared_feeder & executions.jsonl once)
  - Single Feature Calculation:
      * WOBI, OFI, MicroDev, CVD, Cancel/Refill
      * TICK Leading Indicators: Micro-Skew, L1 Depth Ratio, Refill Freeze, 200ms Taker Flow
  - Multi-Strategy Parallel Evaluator:
      * Normal (急落回避なし): 18 Strategies
          - Legacy 9: WOBIMM4, WOBIMM4x2, MS1_WOBI, MS1x2, MS2, TF1a, TF2a, ABS1, VR1
            (WOBIMM5 removed: was identical to WOBIMM4x2; real WOBIMM5 = Position-EV LIVE chassis elsewhere)
          - New 9-Cell: MS1_D1xS08, MS1_D1xS06, MS1_D1xS10, MS1_D2xS08, MS1_D2xS10, MS1_D2xS06, MS1_D3xS10, MS1_D3xS08, MS1_D3xS11
      * PROT (急落回避付き): 18 Strategies (Suffix: `_PROT`)
          - Triple Confluence Pre-Breakout Warning (Skew<=-0.40bp ∧ L1<=0.15 ∧ TakerSell>=0.008)
          - Action: ev_hold Cancel 禁止 (指値LOCK維持) ＋ 1.5秒反発待機 ＋ 緊急CAP脱出 (-3.5bp)
  - Total 36 Strategies evaluated in parallel!
  - Independent Paper OMS for each strategy/cell
      * Fill = HonestPaperBook(strict_own_size=True): queue ahead must be eaten by
        opposing taker prints (or HEAD_CROSS only after own size eaten). Touch≠fill.
  - Single Unified Ledger & Real-time Leaderboard Markdown
"""
from __future__ import annotations

import argparse
import json
import math
import os
import signal
import sys
import time
from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

os.environ["ENABLE_REAL_TRADING"] = "false"

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.honest_paper_fill import (  # noqa: E402
    HonestPaperBook,
)
from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
    WOBIDirectionalEngine3,
    calculate_optimal_order_price,
    _log,
)
from scripts.unified.rule_hot_reloader import RuleHotReloader  # noqa: E402
from scripts.unified.challenger_arena import (  # noqa: E402
    ChallengerArenaReloader,
    feature_snapshot,
    gates_allow_entry,
)
from antigravity.quant_pipeline.distilled_policy import (  # noqa: E402
    apply_entry_skew,
    get_policy_lut,
)

ARENA_REGISTRY_PATH = AG / "data" / "strategies" / "challengers" / "arena_registry.json"

SIZE_BTC = 0.001
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

# Lane B (Treatment): distilled LUT overlay on frozen PROT baselines (A untouched)
ML_AB_LANES = ("WOBIMM4x2_PROT_MLB", "MS1x2_PROT_MLB")
ML_AB_BASE_MAP = {
    "WOBIMM4x2_PROT_MLB": "WOBIMM4x2_PROT",
    "MS1x2_PROT_MLB": "MS1x2_PROT",
}

JST = timezone(timedelta(hours=9))


def _format_iso(t: Optional[float] = None) -> str:
    ts = t if t is not None else time.time()
    return datetime.fromtimestamp(ts, JST).isoformat()


OUT_DIR = AG / "data" / "mm_research" / "unified_dryrun"
OUT_DIR.mkdir(parents=True, exist_ok=True)
SHADOW_EVAL_LOG = AG / "data" / "audit" / "unified_shadow_eval.jsonl"

LEDGER_FILE = OUT_DIR / "unified_ledger.jsonl"
LEADERBOARD_MD = OUT_DIR / "leaderboard.md"
STATE_FILE = AG / "data" / "unified_dryrun_platform_state.json"
PID_FILE = AG / "data" / "unified_dryrun_platform.pid"
FEEDER_EXECS = AG / "data" / "market_feeder" / "executions.jsonl"


# =========================================================================
# Virtual Position & Order Model for each Strategy
# =========================================================================

@dataclass
class WorkingOrder:
    order_id: str
    side: str
    price: float
    size: float
    post_time: float
    post_mid: float
    tag: str


@dataclass
class Position:
    side: str
    size: float
    entry_price: float
    entry_time: float
    entry_tag: str
    entry_fill_src: str = ""
    mfe_bp: float = 0.0
    mae_bp: float = 0.0
    adverse_warned: bool = False
    adverse_warn_t: float = 0.0


@dataclass
class StrategyStats:
    name: str
    category: str
    description: str
    trades: int = 0
    wins: int = 0
    losses: int = 0
    total_pnl_bp: float = 0.0
    total_pnl_jpy: float = 0.0
    sum_hold_sec: float = 0.0
    max_drawdown_bp: float = 0.0
    peak_pnl_bp: float = 0.0
    current_pos: float = 0.0
    working_side: str = ""
    working_price: float = 0.0

    @property
    def win_rate(self) -> float:
        return (100.0 * self.wins / self.trades) if self.trades > 0 else 0.0

    @property
    def avg_pnl_bp(self) -> float:
        return (self.total_pnl_bp / self.trades) if self.trades > 0 else 0.0

    @property
    def avg_hold_s(self) -> float:
        return (self.sum_hold_sec / self.trades) if self.trades > 0 else 0.0


# =========================================================================
# Strategy Definitions & Decision Functions
# =========================================================================

BASE_STRATEGIES = [
    # Legacy 9 (WOBIMM5 dropped: identical alias of WOBIMM4x2 in this platform)
    "MS1_WOBI", "MS1x2", "MS2", "WOBIMM4", "WOBIMM4x2", "TF1a", "TF2a", "ABS1", "VR1",
    # New 9-Cell
    "MS1_D1xS08", "MS1_D1xS06", "MS1_D1xS10",
    "MS1_D2xS08", "MS1_D2xS10", "MS1_D2xS06",
    "MS1_D3xS10", "MS1_D3xS08", "MS1_D3xS11",
]


def decide_strategy(
    strat_name: str,
    pos: Optional[Position],
    working: Optional[WorkingOrder],
    m: Dict[str, Any],
    flow: Dict[str, Any],
    bb: float,
    ba: float,
    mid: float,
    now: float,
    micro_skew_bp: float = 0.0,
    l1_ratio: float = 0.5,
    freeze_ms: float = 0.0,
) -> Tuple[Optional[str], Optional[float], str]:
    """Decide (side, price, reason) for given strategy.
    
    Supports Normal (`BASE`), Protected (`BASE_PROT`), and Lane-B (`BASE_PROT_MLB`).
    Lane A (`*_PROT`) parameters are never mutated; MLB applies distilled LUT only.
    """
    is_mlb = strat_name.endswith("_MLB")
    core_name = ML_AB_BASE_MAP.get(strat_name, strat_name[:-4] if is_mlb else strat_name)
    is_prot = core_name.endswith("_PROT")
    base_name = core_name[:-5] if is_prot else core_name

    # Lane B: InventoryHazard exit before frozen PROT body
    if is_mlb and pos is not None:
        age = now - pos.entry_time
        ret_bp = (
            ((mid - pos.entry_price) / pos.entry_price * 1e4)
            if pos.side == "BUY"
            else ((pos.entry_price - mid) / pos.entry_price * 1e4)
        )
        drawdown_bp = max(0.0, -ret_bp)
        mfe_recovery_bp = max(0.0, float(pos.mfe_bp) + min(0.0, ret_bp))
        try:
            lut = get_policy_lut()
            hit, p_h = lut.should_hazard_exit(age, drawdown_bp, mfe_recovery_bp)
        except Exception:
            hit, p_h = False, 0.0
        if hit:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = bb if exit_side == "SELL" else ba
            return exit_side, exit_px, f"ML_INVENTORY_HAZARD_EXIT (p={p_h:.3f} ret={ret_bp:+.2f}bp)"

    wobi = float(m.get("wobi") or 0.0)
    ofi = float(m.get("recent_ofi") or 0.0)
    z = float(m.get("z_score") or 0.0)
    micro_dev = float(m.get("micro_dev_bp") or m.get("norm_disloc") or 0.0)
    spread_bp = (ba - bb) / bb * 1e4 if bb > 0 else 0.0

    td_2s = float(flow.get("td_2s") or 0.0)
    td_5s = float(flow.get("td_5s") or 0.0)
    tr_2s = float(flow.get("tr_2s") or 0.0)
    tb_2s = float(flow.get("tb_2s") or 0.0)
    ta_2s = float(flow.get("ta_2s") or 0.0)
    tb_200ms = float(flow.get("tb_200ms") or 0.0)
    ta_200ms = float(flow.get("ta_200ms") or 0.0)
    c_spread = float(flow.get("cancel_spread") or 0.0)

    # -------------------------------------------------------------
    # 1. EXIT DECISION (if position exists)
    # -------------------------------------------------------------
    if pos is not None:
        age = now - pos.entry_time
        ret_bp = ((mid - pos.entry_price) / pos.entry_price * 1e4) if pos.side == "BUY" else ((pos.entry_price - mid) / pos.entry_price * 1e4)

        # A) Take Profit: >= +1.5 bp (Common for all)
        if ret_bp >= 1.5:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            return exit_side, exit_px, f"TP (ret={ret_bp:+.2f}bp age={age:.1f}s)"

        # B) 急落回避プロテクション（_PROT 付き専用ロジック）
        if is_prot:
            # 1. リアルタイム急変シグナル検知 (Triple Confluence)
            if not pos.adverse_warned:
                if pos.side == "BUY":
                    # 急落警戒 (BUYポジションに対する逆行崩壊)
                    if micro_skew_bp <= -0.40 and l1_ratio <= 0.15 and ta_200ms >= 0.008:
                        pos.adverse_warned = True
                        pos.adverse_warn_t = now
                else:
                    # 急騰警戒 (SELLポジションに対する逆行踏み上げ)
                    if micro_skew_bp >= 0.40 and l1_ratio >= 0.85 and tb_200ms >= 0.008:
                        pos.adverse_warned = True
                        pos.adverse_warn_t = now

            if pos.adverse_warned:
                warn_age = now - pos.adverse_warn_t

                # 2. 緊急脱出 CAP (-3.5 bp): 問答無用でクロス成行脱出
                if ret_bp <= -3.5:
                    exit_side = "SELL" if pos.side == "BUY" else "BUY"
                    exit_px = bb if exit_side == "SELL" else ba  # 即時クロス
                    return exit_side, exit_px, f"PROT_CAP_EXIT (ret={ret_bp:+.2f}bp warn_age={warn_age:.1f}s)"

                # 3. タイムアウト脱出: 発火後 2.0s 経過しても反発せず含み損 <= -2.0bp
                if warn_age >= 2.0 and ret_bp <= -2.0:
                    exit_side = "SELL" if pos.side == "BUY" else "BUY"
                    exit_px = bb if exit_side == "SELL" else ba  # 即時クロス
                    return exit_side, exit_px, f"PROT_TIMEOUT_EXIT (ret={ret_bp:+.2f}bp)"

                # 4. 指値LOCK維持 (反発猶予中: ev_holdキャンセルを禁止し利確指値を死守)
                exit_side = "SELL" if pos.side == "BUY" else "BUY"
                exit_px = ba if exit_side == "SELL" else bb
                return exit_side, exit_px, "PROT_RESTING_LOCK"

        # C) ノーマルEXIT判定（急落回避なし、または非警告時）
        # Stop Loss: <= -4.0 bp or age >= 90s
        if ret_bp <= -4.0 or age >= 90.0:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = bb if exit_side == "SELL" else ba  # Taker / cross to cut loss
            return exit_side, exit_px, f"SL (ret={ret_bp:+.2f}bp age={age:.1f}s)"
        if age >= 25.0 and ((pos.side == "BUY" and ofi < -0.10) or (pos.side == "SELL" and ofi > 0.10)):
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            return exit_side, exit_px, f"SOFT_EXIT (ret={ret_bp:+.2f}bp age={age:.1f}s)"

        # Maintain resting exit order
        exit_side = "SELL" if pos.side == "BUY" else "BUY"
        exit_px = ba if exit_side == "SELL" else bb
        return exit_side, exit_px, "RESTING_EXIT"

    # -------------------------------------------------------------
    # 2. ENTRY DECISION (if flat) - Identical for Normal & PROT
    # -------------------------------------------------------------

    # --- Group A: Legacy Strategies ---
    if base_name == "MS1_WOBI":
        if ofi > 0 and wobi >= 0.20:
            return "BUY", bb, "MS1_ENTRY_BUY"
        return None, None, "PULL"

    if base_name == "MS1x2":
        if ofi > 0 and wobi >= 0.20:
            return "BUY", bb, "MS1X2_BUY"
        elif ofi < 0 and wobi <= -0.20:
            return "SELL", ba, "MS1X2_SELL"
        return None, None, "PULL"

    if base_name == "MS2":
        if ofi > 0.05 and wobi >= 0.25 and z >= -0.10:
            return "BUY", bb, "MS2_BUY"
        return None, None, "PULL"

    if base_name in ("WOBIMM4", "WOBIMM4x2"):
        # Market Making spread harvesting on favorable side
        if wobi >= 0.20 and ofi >= 0.0:
            return "BUY", bb, f"{base_name}_BUY"
        elif base_name == "WOBIMM4x2" and wobi <= -0.20 and ofi <= 0.0:
            return "SELL", ba, f"{base_name}_SELL"
        return None, None, "PULL"

    if base_name in ("TF1a", "TF2a"):
        # Trend Following momentum
        if z >= 0.50 and ofi > 0.10:
            return "BUY", bb, f"{base_name}_BUY"
        elif z <= -0.50 and ofi < -0.10:
            return "SELL", ba, f"{base_name}_SELL"
        return None, None, "PULL"

    if base_name == "ABS1":
        if abs(wobi) >= 0.35 and abs(z) >= 1.0:
            side = "BUY" if wobi > 0 else "SELL"
            px = bb if side == "BUY" else ba
            return side, px, "ABS1_BREAK"
        return None, None, "PULL"

    if base_name == "VR1":
        if spread_bp >= 2.0 and ofi > 0 and wobi >= 0.15:
            return "BUY", bb, "VR1_SPREAD_BUY"
        return None, None, "PULL"

    # --- Group B: New MS1 9-Cell Top Candidates ---
    # BUY-only (D1)
    if base_name == "MS1_D1xS08":
        if wobi >= 0.25 and ofi >= 0.05 and tr_2s >= 0.40 and ta_2s <= 0.005:
            return "BUY", bb, "D1xS08_FIRE"
        return None, None, "PULL"

    if base_name == "MS1_D1xS06":
        if micro_dev >= 0.25 and tr_2s >= 0.25 and ofi > 0:
            return "BUY", bb, "D1xS06_FIRE"
        return None, None, "PULL"

    if base_name == "MS1_D1xS10":
        if spread_bp >= 1.5 and wobi >= 0.20 and ofi > 0 and c_spread > 0 and td_2s >= 0:
            return "BUY", bb, "D1xS10_FIRE"
        return None, None, "PULL"

    # SELL-BUY (D2)
    if base_name == "MS1_D2xS08":
        if wobi >= 0.25 and ofi >= 0.05 and tr_2s >= 0.40 and ta_2s <= 0.005:
            return "BUY", bb, "D2xS08_BUY"
        elif wobi <= -0.25 and ofi <= -0.05 and tr_2s <= -0.40 and tb_2s <= 0.005:
            return "SELL", ba, "D2xS08_SELL"
        return None, None, "PULL"

    if base_name == "MS1_D2xS10":
        if spread_bp >= 1.5 and wobi >= 0.20 and ofi > 0 and c_spread > 0 and td_2s >= 0:
            return "BUY", bb, "D2xS10_BUY"
        elif spread_bp >= 1.5 and wobi <= -0.20 and ofi < 0 and c_spread < 0 and td_2s <= 0:
            return "SELL", ba, "D2xS10_SELL"
        return None, None, "PULL"

    if base_name == "MS1_D2xS06":
        if micro_dev >= 0.25 and tr_2s >= 0.25 and ofi > 0:
            return "BUY", bb, "D2xS06_BUY"
        elif micro_dev <= -0.25 and tr_2s <= -0.25 and ofi < 0:
            return "SELL", ba, "D2xS06_SELL"
        return None, None, "PULL"

    # SELL-only (D3)
    if base_name == "MS1_D3xS10":
        if spread_bp >= 1.5 and wobi <= -0.20 and ofi < 0 and c_spread < 0 and td_2s <= 0:
            return "SELL", ba, "D3xS10_FIRE"
        return None, None, "PULL"

    if base_name == "MS1_D3xS08":
        if wobi <= -0.25 and ofi <= -0.05 and tr_2s <= -0.40 and tb_2s <= 0.005:
            return "SELL", ba, "D3xS08_FIRE"
        return None, None, "PULL"

    if base_name == "MS1_D3xS11":
        if td_2s < 0 and td_5s < 0 and wobi <= -0.20 and ofi < 0:
            return "SELL", ba, "D3xS11_FIRE"
        return None, None, "PULL"

    return None, None, "UNKNOWN"


def _apply_mlb_entry_skew(
    is_mlb: bool,
    side: Optional[str],
    px: Optional[float],
    reason: str,
    bb: float,
    ba: float,
    mid: float,
    micro_skew_bp: float,
) -> Tuple[Optional[str], Optional[float], str]:
    if not is_mlb or side is None or px is None:
        return side, px, reason
    if reason in ("PULL", "UNKNOWN") or "EXIT" in reason or reason.startswith("SL") or reason.startswith("TP"):
        return side, px, reason
    try:
        lut = get_policy_lut()
        mu = float(micro_skew_bp)
        m_adv = abs(float(micro_skew_bp)) if micro_skew_bp < 0 else 0.0
        adj = lut.offset_adjust_bp(mu, m_adv)
        new_px = apply_entry_skew(side, float(px), bb, ba, mid, adj)
        return side, new_px, f"{reason}|SKEW({adj:+.3f}bp)"
    except Exception:
        return side, px, reason


def _get_category(name: str) -> str:
    if name.startswith("CH_"):
        return "Challenger [Arena]"
    if name.endswith("_MLB"):
        return "Legacy [PROT+ML_B]"
    is_prot = name.endswith("_PROT")
    is_9cell = any(tag in name for tag in ("D1", "D2", "D3"))
    if is_9cell:
        return "9-Cell [PROT]" if is_prot else "9-Cell [Norm]"
    else:
        return "Legacy [PROT]" if is_prot else "Legacy [Norm]"


# =========================================================================
# Unified Platform Daemon Engine
# =========================================================================

class UnifiedDryrunPlatform:
    def __init__(self, interval: float = 1.0, report_interval: int = 1800, notify_discord: bool = False) -> None:
        self.interval = interval
        self.report_interval = report_interval
        self.notify_discord = notify_discord
        self.running = True

        # Initialize WOBI engine
        self.engine = WOBIDirectionalEngine3(depth_k=6, lambda_decay=0.5, alpha=1.0, beta=0.5, gamma=0.3)
        self.bids: Dict[float, float] = {}
        self.asks: Dict[float, float] = {}
        self.prev_bids: Optional[Dict[float, float]] = None
        self.prev_asks: Optional[Dict[float, float]] = None
        self.last_bid_refill_t = 0.0

        # Execution tracking
        self.exec_fp: Optional[Any] = None
        self.recent_execs: Deque[Tuple[float, str, float]] = deque()
        self._init_exec_stream()

        # Build 36 Strategies: 18 Normal + 18 PROT (急落回避付き) + 2 Lane-B MLB overlays
        # Lane A baselines (WOBIMM4x2_PROT / MS1x2_PROT) remain parameter-frozen.
        self.strat_names: List[str] = []
        for base in BASE_STRATEGIES:
            self.strat_names.append(base)            # 1. ついてないもの（Normal）
            self.strat_names.append(f"{base}_PROT")  # 2. 急落回避付き（PROT）
        for mlb in ML_AB_LANES:
            self.strat_names.append(mlb)

        self.positions: Dict[str, Optional[Position]] = {name: None for name in self.strat_names}
        self.working_orders: Dict[str, Optional[WorkingOrder]] = {name: None for name in self.strat_names}
        # One honest paper book per strategy (strict queue-ahead + own size depletion)
        self.papers: Dict[str, HonestPaperBook] = {
            name: HonestPaperBook(strict_own_size=True) for name in self.strat_names
        }
        self.prefill_pulls = 0
        self.stats: Dict[str, StrategyStats] = {
            name: StrategyStats(
                name=name,
                category=_get_category(name),
                description=(
                    f"{name} (PROT+ML distilled LUT Lane-B)"
                    if name.endswith("_MLB")
                    else f"{name} ({'急落回避+CAP' if name.endswith('_PROT') else '通常'})"
                ),
            )
            for name in self.strat_names
        }

        self.last_report_t = time.time()
        self.start_t = time.time()
        self.order_counter = 0

        # Shadow Rule Reloader (Observation-Only)
        self.shadow_reloader = RuleHotReloader(AG / "data" / "config" / "active_shadow_rules.json", check_interval_sec=60.0)

        # Challenger Arena (max 4) — hot-reload; Lane A untouched
        self.challenger_reloader = ChallengerArenaReloader(
            ARENA_REGISTRY_PATH, check_interval_sec=60.0
        )
        self._sync_challenger_slots()

    def _sync_challenger_slots(self) -> None:
        """Add/remove CH_* strategies from parallel evaluation without touching Lane A."""
        desired = set(self.challenger_reloader.strategy_ids())
        current = {n for n in self.strat_names if n.startswith("CH_")}
        for sid in desired - current:
            self.strat_names.append(sid)
            self.positions[sid] = None
            self.working_orders[sid] = None
            self.papers[sid] = HonestPaperBook(strict_own_size=True)
            self.stats[sid] = StrategyStats(
                name=sid,
                category="Challenger [Arena]",
                description=f"{sid} (challenger arena · LIVE=OFF)",
            )
            _log(f"CHALLENGER_ADDED {sid}")
        for sid in current - desired:
            # Drop from evaluation lists; leave historical ledger intact
            self.strat_names = [n for n in self.strat_names if n != sid]
            self.positions.pop(sid, None)
            self.working_orders.pop(sid, None)
            self.papers.pop(sid, None)
            self.stats.pop(sid, None)
            _log(f"CHALLENGER_REMOVED {sid}")

    def _init_exec_stream(self) -> None:
        if FEEDER_EXECS.exists():
            try:
                self.exec_fp = open(FEEDER_EXECS, "r", encoding="utf-8")
                self.exec_fp.seek(0, 2)  # seek to end
            except Exception as exc:
                _log(f"exec stream open failed: {exc}")

    def _poll_execs(self, now_sec: float) -> List[Dict[str, Any]]:
        """Append flow window + return this-tick public prints (need price for queue fill)."""
        tick: List[Dict[str, Any]] = []
        if not self.exec_fp:
            self._init_exec_stream()
            if not self.exec_fp:
                return tick
        while True:
            line = self.exec_fp.readline()
            if not line:
                break
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue
            for r in o.get("rows") or []:
                side = str(r.get("side") or "").upper()
                try:
                    sz = float(r.get("size") or 0.0)
                    px = float(r.get("price") or 0.0)
                except (TypeError, ValueError):
                    continue
                if side not in ("BUY", "SELL") or sz <= 0 or px <= 0:
                    continue
                tick.append({"side": side, "price": px, "size": sz})
                self.recent_execs.append((now_sec, side, sz))

        # Prune older than 6s
        while self.recent_execs and now_sec - self.recent_execs[0][0] > 6.0:
            self.recent_execs.popleft()
        return tick

    def run(self) -> None:
        _log(
            f"START UnifiedDryrunPlatform strategies={len(self.strat_names)} "
            f"(18 Normal + 18 PROT + {len(ML_AB_LANES)} MLB) interval={self.interval}s LIVE=OFF"
        )
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

        signal.signal(signal.SIGINT, self._handle_exit)
        signal.signal(signal.SIGTERM, self._handle_exit)

        # Generate initial leaderboard snapshot
        self._generate_leaderboard(time.time())

        # Main loop
        while self.running:
            t_loop_start = time.time()
            now_sec = t_loop_start

            # Read latest board snapshot
            bb, ba, mid = self._fetch_board_snapshot(now_sec)
            if bb <= 0 or ba <= 0 or ba <= bb:
                time.sleep(self.interval)
                continue

            tick_execs = self._poll_execs(now_sec)

            # 1. Update WOBI Directional Engine (ONCE)
            tb = [{"price": p, "size": s} for p, s in sorted(self.bids.items(), reverse=True)[:8]]
            ta = [{"price": p, "size": s} for p, s in sorted(self.asks.items())[:8]]
            m = self.engine.update_and_evaluate(tb, ta, bb, ba, now=now_sec) or {}

            # 2. TICK Leading Indicators & Flow Calculations (ONCE)
            bb_sz = self.bids.get(bb, 0.0)
            ba_sz = self.asks.get(ba, 0.0)
            micro_px = (bb * ba_sz + ba * bb_sz) / (bb_sz + ba_sz + 1e-12)
            micro_skew_bp = (micro_px - mid) / mid * 1e4
            l1_ratio = bb_sz / (bb_sz + ba_sz + 1e-12)

            # Refill tracking
            if self.prev_bids:
                if any(p not in self.prev_bids or self.bids[p] > self.prev_bids[p] for p in self.bids):
                    self.last_bid_refill_t = now_sec
            freeze_ms = (now_sec - self.last_bid_refill_t) * 1000.0 if self.last_bid_refill_t > 0 else 999.0

            tb_200ms = sum(sz for t, s, sz in self.recent_execs if now_sec - t <= 0.20 and s == "BUY")
            ta_200ms = sum(sz for t, s, sz in self.recent_execs if now_sec - t <= 0.20 and s == "SELL")

            tb_2s = sum(sz for t, s, sz in self.recent_execs if now_sec - t <= 2.0 and s == "BUY")
            ta_2s = sum(sz for t, s, sz in self.recent_execs if now_sec - t <= 2.0 and s == "SELL")
            td_2s = tb_2s - ta_2s
            tr_2s = td_2s / (tb_2s + ta_2s + 1e-6)

            tb_5s = sum(sz for t, s, sz in self.recent_execs if now_sec - t <= 5.0 and s == "BUY")
            ta_5s = sum(sz for t, s, sz in self.recent_execs if now_sec - t <= 5.0 and s == "SELL")
            td_5s = tb_5s - ta_5s

            curr_b = {float(x["price"]): float(x["size"]) for x in tb}
            curr_a = {float(x["price"]): float(x["size"]) for x in ta}
            if self.prev_bids and self.prev_asks:
                c_bid = sum(self.prev_bids[p] - curr_b.get(p, 0.0) for p in self.prev_bids if curr_b.get(p, 0.0) < self.prev_bids[p])
                c_ask = sum(self.prev_asks[p] - curr_a.get(p, 0.0) for p in self.prev_asks if curr_a.get(p, 0.0) < self.prev_asks[p])
                cancel_spread = c_ask - c_bid
                own_rf = 0.5
            else:
                cancel_spread = 0.0
                own_rf = 0.5
            self.prev_bids, self.prev_asks = curr_b, curr_a

            flow = {
                "tb_200ms": tb_200ms, "ta_200ms": ta_200ms,
                "tb_2s": tb_2s, "ta_2s": ta_2s, "td_2s": td_2s, "td_5s": td_5s,
                "tr_2s": tr_2s, "cancel_spread": cancel_spread, "own_refill_ratio": own_rf,
            }

            # 3. Evaluate & Settle all strategies in parallel
            for strat in list(self.strat_names):
                self._step_strategy(
                    strat, m, flow, bb, ba, mid, now_sec,
                    tick_execs=tick_execs,
                    micro_skew_bp=micro_skew_bp,
                    l1_ratio=l1_ratio,
                    freeze_ms=freeze_ms,
                )

            # 3-A. Challenger arena hot-reload (max 4)
            if self.challenger_reloader:
                try:
                    if self.challenger_reloader.maybe_reload(now_sec):
                        self._sync_challenger_slots()
                except Exception:
                    pass

            # 3-B. Shadow Rule Reloader (Observation-Only, Non-intrusive)
            if self.shadow_reloader:
                try:
                    self.shadow_reloader.maybe_reload(now_sec)
                    shadow_features = {
                        "spread_bp": (ba - bb) / mid * 1e4,
                        "wobi_l1": float(m.get("wobi", 0.0) if isinstance(m, dict) else 0.0),
                        "bid_depth_decay_1s": float(flow.get("td_2s", 0.0)),
                        "fake_cancel_only": 1.0 if (flow.get("cancel_spread", 0.0) > 0 and flow.get("tb_200ms", 0.0) <= 0) else 0.0,
                        "taker_aggressiveness": float(flow.get("tb_200ms", 0.0) + flow.get("ta_200ms", 0.0)),
                        "vol_10s_bp": abs(float(micro_skew_bp)),
                    }
                    is_shadow_veto, veto_rule_id = self.shadow_reloader.evaluate_shadow_veto(shadow_features)
                    if is_shadow_veto:
                        SHADOW_EVAL_LOG.parent.mkdir(parents=True, exist_ok=True)
                        with SHADOW_EVAL_LOG.open("a", encoding="utf-8") as _sfp:
                            _sfp.write(json.dumps({
                                "time": _format_iso(now_sec),
                                "is_shadow_veto": True,
                                "veto_rule_id": veto_rule_id,
                                "features": shadow_features,
                            }) + "\n")
                except Exception:
                    pass

            # 4. Periodical Leaderboard Report
            if now_sec - self.last_report_t >= self.report_interval:
                self._generate_leaderboard(now_sec)
                self.last_report_t = now_sec

            # Sleep remaining interval
            elapsed = time.time() - t_loop_start
            sleep_t = max(0.01, self.interval - elapsed)
            time.sleep(sleep_t)

        self._cleanup()

    def _step_strategy(
        self,
        name: str,
        m: Dict[str, Any],
        flow: Dict[str, Any],
        bb: float,
        ba: float,
        mid: float,
        now: float,
        tick_execs: Optional[List[Dict[str, Any]]] = None,
        micro_skew_bp: float = 0.0,
        l1_ratio: float = 0.5,
        freeze_ms: float = 0.0,
    ) -> None:
        pos = self.positions[name]
        wo = self.working_orders[name]
        st = self.stats[name]
        paper = self.papers[name]
        tick_execs = tick_execs or []

        bids_lv = [{"price": p, "size": s} for p, s in sorted(self.bids.items(), reverse=True)]
        asks_lv = [{"price": p, "size": s} for p, s in sorted(self.asks.items())]

        # Sync honest paper quote from current working order (queue join on post)
        paper.sync_quote(
            has_bid=wo is not None and wo.side == "BUY",
            bid_price=float(wo.price) if wo is not None and wo.side == "BUY" else 0.0,
            bid_size=SIZE_BTC,
            has_ask=wo is not None and wo.side == "SELL",
            ask_price=float(wo.price) if wo is not None and wo.side == "SELL" else 0.0,
            ask_size=SIZE_BTC,
            bids=bids_lv,
            asks=asks_lv,
            now=now,
        )

        # Queue / head-cross fill (touch alone never fills; queue must be depleted)
        if wo is not None:
            for order, src in paper.consume(tick_execs, bb, ba, now):
                fill_px = float(order.price)
                fill_side = order.side
                if pos is None:
                    self.positions[name] = Position(
                        side=fill_side,
                        size=SIZE_BTC,
                        entry_price=fill_px,
                        entry_time=now,
                        entry_tag=wo.tag,
                        entry_fill_src=src,
                    )
                    st.current_pos = SIZE_BTC if fill_side == "BUY" else -SIZE_BTC
                else:
                    ret_bp = (
                        (fill_px - pos.entry_price) / pos.entry_price * 1e4
                        if pos.side == "BUY"
                        else (pos.entry_price - fill_px) / pos.entry_price * 1e4
                    )
                    hold_s = now - pos.entry_time
                    pnl_jpy = (ret_bp / 1e4) * fill_px * SIZE_BTC

                    st.trades += 1
                    if ret_bp > 0:
                        st.wins += 1
                    else:
                        st.losses += 1
                    st.total_pnl_bp += ret_bp
                    st.total_pnl_jpy += pnl_jpy
                    st.sum_hold_sec += hold_s

                    if st.total_pnl_bp > st.peak_pnl_bp:
                        st.peak_pnl_bp = st.total_pnl_bp
                    dd = st.peak_pnl_bp - st.total_pnl_bp
                    if dd > st.max_drawdown_bp:
                        st.max_drawdown_bp = dd

                    exit_wo = WorkingOrder(
                        order_id=wo.order_id,
                        side=fill_side,
                        price=fill_px,
                        size=SIZE_BTC,
                        post_time=wo.post_time,
                        post_mid=wo.post_mid,
                        tag=f"{wo.tag}|{src}",
                    )
                    self._record_trade(name, pos, exit_wo, ret_bp, pnl_jpy, hold_s, now, exit_fill_src=src)
                    self.positions[name] = None
                    st.current_pos = 0.0

                self.working_orders[name] = None
                st.working_side = ""
                st.working_price = 0.0
                wo = None
                break

        # Update MFE / MAE if in position
        pos = self.positions[name]
        if pos is not None:
            cur_ret = ((mid - pos.entry_price) / pos.entry_price * 1e4) if pos.side == "BUY" else ((pos.entry_price - mid) / pos.entry_price * 1e4)
            pos.mfe_bp = max(pos.mfe_bp, cur_ret)
            pos.mae_bp = max(pos.mae_bp, -cur_ret)

        # Decide new target order / action (challengers clone base + entry gates)
        chal = self.challenger_reloader.get(name) if name.startswith("CH_") else None
        decide_name = str(chal["base_strategy"]) if chal else name
        target_side, target_px, reason = decide_strategy(
            decide_name, pos, wo, m, flow, bb, ba, mid, now,
            micro_skew_bp=micro_skew_bp,
            l1_ratio=l1_ratio,
            freeze_ms=freeze_ms,
        )
        if chal and pos is None and target_side is not None:
            feats = feature_snapshot(m, flow, bb, ba, mid)
            if not gates_allow_entry(list(chal.get("entry_gates") or []), feats):
                target_side, target_px, reason = None, None, "CH_GATE_PULL"
            else:
                reason = f"CH|{reason}"
        if pos is None and name.endswith("_MLB"):
            target_side, target_px, reason = _apply_mlb_entry_skew(
                True, target_side, target_px, reason, bb, ba, mid, micro_skew_bp
            )

        # Immediate aggressive TAKER CROSS EXIT (SL, PROT_CAP_EXIT, PROT_TIMEOUT_EXIT, ML hazard)
        if pos is not None and target_side is not None and target_px is not None:
            is_cross_exit = (
                reason.startswith("SL")
                or "CAP_EXIT" in reason
                or "TIMEOUT_EXIT" in reason
                or "ML_INVENTORY_HAZARD_EXIT" in reason
                or (pos.side == "BUY" and target_side == "SELL" and target_px <= bb)
                or (pos.side == "SELL" and target_side == "BUY" and target_px >= ba)
            )
            # Ensure TP and RESTING limit orders are treated as resting maker orders
            if is_cross_exit and not reason.startswith("TP") and not reason.startswith("RESTING"):
                fill_px = float(target_px)
                fill_side = target_side
                ret_bp = (
                    (fill_px - pos.entry_price) / pos.entry_price * 1e4
                    if pos.side == "BUY"
                    else (pos.entry_price - fill_px) / pos.entry_price * 1e4
                )
                hold_s = now - pos.entry_time
                pnl_jpy = (ret_bp / 1e4) * fill_px * SIZE_BTC

                st.trades += 1
                if ret_bp > 0:
                    st.wins += 1
                else:
                    st.losses += 1
                st.total_pnl_bp += ret_bp
                st.total_pnl_jpy += pnl_jpy
                st.sum_hold_sec += hold_s

                if st.total_pnl_bp > st.peak_pnl_bp:
                    st.peak_pnl_bp = st.total_pnl_bp
                dd = st.peak_pnl_bp - st.total_pnl_bp
                if dd > st.max_drawdown_bp:
                    st.max_drawdown_bp = dd

                exit_wo = WorkingOrder(
                    order_id=f"ORD_EXIT_{name}_{now:.3f}",
                    side=fill_side,
                    price=fill_px,
                    size=SIZE_BTC,
                    post_time=now,
                    post_mid=mid,
                    tag=reason,
                )
                self._record_trade(name, pos, exit_wo, ret_bp, pnl_jpy, hold_s, now, exit_fill_src="TAKER_CROSS_SNAPSHOT")
                self.positions[name] = None
                st.current_pos = 0.0

                if wo is not None:
                    paper.request_cancel(wo.side, now)
                self.working_orders[name] = None
                st.working_side = ""
                st.working_price = 0.0
                return

        if target_side is None or target_px is None:
            # Cancel / Pull working order (RTT window kept inside HonestPaperBook)
            if wo is not None:
                paper.request_cancel(wo.side, now)
                self.working_orders[name] = None
                st.working_side = ""
                st.working_price = 0.0
        else:
            # Place or update working order
            if wo is None or wo.side != target_side or abs(wo.price - target_px) >= 1.0:
                self.order_counter += 1
                oid = f"ORD_{name}_{self.order_counter}"
                self.working_orders[name] = WorkingOrder(
                    order_id=oid,
                    side=target_side,
                    price=target_px,
                    size=SIZE_BTC,
                    post_time=now,
                    post_mid=mid,
                    tag=reason,
                )
                st.working_side = target_side
                st.working_price = target_px
                # Join queue immediately so subsequent prints can eat ahead
                lv = bids_lv if target_side == "BUY" else asks_lv
                paper.post(target_side, float(target_px), SIZE_BTC, lv, now)

    def _fetch_board_snapshot(self, now_sec: float) -> Tuple[float, float, float]:
        latest_file = AG / "data" / "market_feeder" / "latest.json"
        if not latest_file.exists():
            return 0.0, 0.0, 0.0

        try:
            with latest_file.open("r", encoding="utf-8") as f:
                o = json.load(f)
            bb = float(o.get("best_bid") or 0.0)
            ba = float(o.get("best_ask") or 0.0)
            bids = o.get("bids") or []
            asks = o.get("asks") or []
            if bb > 0 and ba > bb and bids and asks:
                self.bids = {float(x["price"]): float(x["size"]) for x in bids[:10]}
                self.asks = {float(x["price"]): float(x["size"]) for x in asks[:10]}
                mid = float(o.get("mid") or (0.5 * (bb + ba)))
                return bb, ba, mid
        except Exception:
            pass
        return 0.0, 0.0, 0.0

    def _record_trade(
        self,
        name: str,
        pos: Position,
        exit_order: WorkingOrder,
        ret_bp: float,
        pnl_jpy: float,
        hold_s: float,
        now: float,
        exit_fill_src: str = "",
    ) -> None:
        rec = {
            "time": _format_iso(now),
            "strategy": name,
            "side": pos.side,
            "entry_px": pos.entry_price,
            "exit_px": exit_order.price,
            "entry_time": _format_iso(pos.entry_time),
            "exit_time": _format_iso(now),
            "hold_s": round(hold_s, 2),
            "ret_bp": round(ret_bp, 4),
            "pnl_jpy": round(pnl_jpy, 2),
            "mfe_bp": round(pos.mfe_bp, 2),
            "mae_bp": round(pos.mae_bp, 2),
            "entry_tag": pos.entry_tag,
            "exit_tag": exit_order.tag,
            "entry_fill_src": pos.entry_fill_src,
            "exit_fill_src": exit_fill_src,
            "fill_rule": "QUEUE_STRICT_OWN",
        }
        with LEDGER_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _generate_leaderboard(self, now: float) -> None:
        rows = list(self.stats.values())
        rows.sort(key=lambda s: (s.total_pnl_bp, s.win_rate), reverse=True)

        prot_rows = [r for r in rows if r.name.endswith("_PROT")]
        norm_rows = [r for r in rows if not r.name.endswith("_PROT")]

        prot_trades = sum(r.trades for r in prot_rows)
        prot_pnl = sum(r.total_pnl_bp for r in prot_rows)
        prot_wins = sum(r.wins for r in prot_rows)
        prot_wr = (100.0 * prot_wins / prot_trades) if prot_trades > 0 else 0.0

        norm_trades = sum(r.trades for r in norm_rows)
        norm_pnl = sum(r.total_pnl_bp for r in norm_rows)
        norm_wins = sum(r.wins for r in norm_rows)
        norm_wr = (100.0 * norm_wins / norm_trades) if norm_trades > 0 else 0.0

        lines = [
            f"# Unified DRYRUN Multi-Strategy Leaderboard",
            f"",
            f"**Generated:** {_format_iso(now)}  ",
            f"**Uptime:** {timedelta(seconds=int(now - self.start_t))}  ",
            f"**Total Strategies:** {len(rows)} (18 Normal + 18 PROT 急落回避付き)  ",
            f"**Fill rule:** QUEUE_STRICT_OWN (strict_own_size=True; prints must eat queue ahead + own size) | Exit: TAKER_CROSS_SNAPSHOT  ",
            f"**Queue Metrics:** queue_fills={sum(p.queue_fills for p in self.papers.values())} "
            f"head_cross={sum(p.head_cross_fills for p in self.papers.values())} "
            f"blocked_cross={sum(p.blocked_cross for p in self.papers.values())}  ",
            f"**Unified Ledger:** [`{LEDGER_FILE.name}`](file://{LEDGER_FILE})  ",
            f"",
            f"### 🛡️ Group Summary: PROT (急落回避付き) vs Normal (通常)",
            f"- **急落回避付き (PROT 18戦略):** Trades={prot_trades} | WR={prot_wr:.1f}% | Total PnL=**{prot_pnl:+.2f} bp**",
            f"- **通常版 (Normal 18戦略):** Trades={norm_trades} | WR={norm_wr:.1f}% | Total PnL=**{norm_pnl:+.2f} bp**",
            f"",
            f"| Rank | Strategy | Category | Trades | WinRate | Total PnL (bp) | Total PnL (円) | Avg EV (bp) | Avg Hold | Max DD (bp) | Current Pos |",
            f"|:---:|:---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|",
        ]

        for i, s in enumerate(rows, 1):
            pos_str = f"{s.current_pos:+.3f}" if s.current_pos != 0 else "FLAT"
            lines.append(
                f"| #{i} | **{s.name}** | {s.category} | {s.trades} | {s.win_rate:.1f}% | "
                f"**{s.total_pnl_bp:+.2f}** | {s.total_pnl_jpy:+.1f}円 | {s.avg_pnl_bp:+.2f} | "
                f"{s.avg_hold_s:.1f}s | {s.max_drawdown_bp:.2f} | `{pos_str}` |"
            )

        md_content = "\n".join(lines) + "\n"
        LEADERBOARD_MD.write_text(md_content, encoding="utf-8")

        # Also print top 5 to stdout
        _log(f"=== LEADERBOARD SNAPSHOT (Total Trades={sum(s.trades for s in rows)}) ===")
        for s in rows[:5]:
            _log(f"  #{s.name}: Trades={s.trades} WR={s.win_rate:.1f}% PnL={s.total_pnl_bp:+.2f}bp ({s.total_pnl_jpy:+.1f}円)")

        # Trigger Discord notification script asynchronously if enabled
        if self.notify_discord:
            try:
                import subprocess
                notify_script = AG / "scripts" / "ops" / "notify_unified_dryrun_discord.py"
                if notify_script.exists():
                    subprocess.Popen([sys.executable, str(notify_script)])
            except Exception as exc:
                _log(f"Discord notify trigger failed: {exc}")

    def _handle_exit(self, signum: int, frame: Any) -> None:
        _log(f"Caught signal {signum}, shutting down UnifiedDryrunPlatform...")
        self.running = False

    def _cleanup(self) -> None:
        self._generate_leaderboard(time.time())
        if PID_FILE.exists():
            PID_FILE.unlink(missing_ok=True)
        if self.exec_fp:
            self.exec_fp.close()
        _log("UnifiedDryrunPlatform cleanly stopped.")


def main() -> int:
    ap = argparse.ArgumentParser(description="Unified Multi-Strategy DRYRUN Platform")
    ap.add_argument("--interval", type=float, default=1.0, help="Loop interval seconds")
    ap.add_argument("--report-interval", type=int, default=1800, help="Report interval seconds (default: 30 min)")
    ap.add_argument("--notify-discord", action="store_true", default=False, help="Enable Discord notification")
    args = ap.parse_args()

    platform = UnifiedDryrunPlatform(
        interval=args.interval,
        report_interval=args.report_interval,
        notify_discord=args.notify_discord,
    )
    platform.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
