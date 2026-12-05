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
from antigravity.quant_pipeline.liveparity import (  # noqa: E402
    CrossExitSlip,
    LatencyBuffer,
    ToxicFillBias,
)
from antigravity.quant_pipeline.liveparity.tape_writer import (  # noqa: E402
    LiveparityTapeWriter,
)
from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
    WOBIDirectionalEngine3,
    calculate_optimal_order_price,
    _log,
)
from scripts.unified.rule_hot_reloader import (  # noqa: E402
    RuleHotReloader,
    append_shadow_eval_event,
)
from scripts.unified.challenger_arena import (  # noqa: E402
    ChallengerArenaReloader,
    feature_snapshot,
    gates_allow_entry,
)
from antigravity.quant_pipeline.distilled_policy import (  # noqa: E402
    apply_entry_skew,
    get_policy_lut,
)
from scripts.research.entry_ev_observer import (  # noqa: E402
    extract_unified_post_features,
    get_observer as _get_entry_ev_observer,
)
from scripts.research.position_ev_evaluator import (  # noqa: E402
    get_position_ev_evaluator as _get_pos_ev,
)

ARENA_REGISTRY_PATH = AG / "data" / "strategies" / "challengers" / "arena_registry.json"
PRUNED_REGISTRY_PATH = AG / "data" / "strategies" / "pruned_registry.json"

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

# Lane B (Treatment): distilled LUT overlay on frozen PROT baseline (A untouched)
# GO 2026-11-22: drop WOBIMM4x2_* — near-identical to MS1x2_* under liveparity (CLONE_INFLATION)
ML_AB_LANES = ("MS1x2_PROT_MLB",)
ML_AB_BASE_MAP = {
    "MS1x2_PROT_MLB": "MS1x2_PROT",
}

# GO 2026-11-22: elite set (MS1x2 LaneA/B kept for UNIFIED A/B; WOBIMM near-dup removed)
# GO 2026-12-01: pure-add MS1x2_PROT_MODEL_D (Model D Quote Skew + IH) — baseline untouched
ELITE_ACTIVE_STRATEGIES: Tuple[str, ...] = (
    "MS1x2_PROT",
    "MS1x2_PROT_MLB",
    "MS1x2_PROT_MODEL_D",
    "VR1_PROT",
    "VR1",
    "MS1_D1xS10_PROT",
    "MS1_D1xS10",
    "MS1_D2xS10_PROT",
    "MS1_D2xS10",
)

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

# Liveparity sim model (GO A′) — stamped on every ledger row
SIM_MODEL = "liveparity_v1"
SIM_MODEL_CALIBRATION_N = 282
# v2_strict: MaxHold-first + PROT/-1.5 + exit ToxicFillBias (ledger rotated)
SIM_MODEL_VERSION = "live282_v2_strict"
POST_ACK_SEC = 0.08  # LatencyBuffer post-ack gate before fillable
TAPE_INTERVAL_SEC = 0.20  # Phase2 HF tape sidecar (100–250ms band)
MAX_HOLD_S = 90.0
TP_BP = 1.5
SL_BP = -4.0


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
    trade_rets: List[float] = field(default_factory=list)

    @property
    def win_rate(self) -> float:
        return (100.0 * self.wins / self.trades) if self.trades > 0 else 0.0

    @property
    def avg_pnl_bp(self) -> float:
        return (self.total_pnl_bp / self.trades) if self.trades > 0 else 0.0

    @property
    def avg_hold_s(self) -> float:
        return (self.sum_hold_sec / self.trades) if self.trades > 0 else 0.0

    def note_trade(self, ret_bp: float) -> None:
        self.trade_rets.append(float(ret_bp))

    def honest_scorecard(self) -> Dict[str, Any]:
        from scripts.research.prot_normal_paired import scorecard_from_rets

        card = scorecard_from_rets(self.name, self.trade_rets, category=self.category)
        # Prefer live equity-curve DD already tracked; fall back to rets-derived.
        if self.max_drawdown_bp > 0:
            card["max_dd_bp"] = round(float(self.max_drawdown_bp), 4)
            card["max_drawdown_bp"] = card["max_dd_bp"]
        return card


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
    
    Supports Normal (`BASE`), Protected (`BASE_PROT`), Lane-B (`BASE_PROT_MLB`),
    and Model-D (`MS1x2_PROT_MODEL_D`).
    Lane A (`MS1x2_PROT`) parameters are never mutated; MLB/MODEL_D are overlays only.
    """
    is_model_d = strat_name.endswith("_MODEL_D") or strat_name == "MS1x2_PROT_MODEL_D"
    is_mlb = strat_name.endswith("_MLB")
    if is_model_d:
        core_name = strat_name[: -len("_MODEL_D")] if strat_name.endswith("_MODEL_D") else "MS1x2_PROT"
    else:
        core_name = ML_AB_BASE_MAP.get(strat_name, strat_name[:-4] if is_mlb else strat_name)
    is_prot = core_name.endswith("_PROT")
    base_name = core_name[:-5] if is_prot else core_name

    # Model D: InventoryHazard exit overlay (baseline PROT path unchanged for others)
    if is_model_d and pos is not None:
        age = now - pos.entry_time
        ret_bp = (
            ((mid - pos.entry_price) / pos.entry_price * 1e4)
            if pos.side == "BUY"
            else ((pos.entry_price - mid) / pos.entry_price * 1e4)
        )
        drawdown_bp = max(0.0, -ret_bp)
        mfe_recovery_bp = max(0.0, float(pos.mfe_bp) + min(0.0, ret_bp))
        try:
            from antigravity.quant_pipeline.mm_model_d_policy import ModelDPolicy

            # stateless thr check via module-level helper path — platform injects later
            # for decide_strategy we evaluate IH with a throwaway policy (LUT only)
            _pol = ModelDPolicy()
            mode, p_h, cev = _pol.decide_ih_exit(
                hold_sec=age,
                drawdown_bp=drawdown_bp,
                mfe_recovery_bp=mfe_recovery_bp,
                mae_bp=float(getattr(pos, "mae_bp", 0.0) or 0.0),
            )
        except Exception:
            mode, p_h, cev = None, 0.0, 0.0
        if mode in ("CROSS", "MAKER"):
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            if mode == "CROSS":
                exit_px = bb if exit_side == "SELL" else ba
                tag = "MODEL_D_IH_EXIT_CROSS"
            else:
                exit_px = ba if exit_side == "SELL" else bb
                tag = "MODEL_D_IH_EXIT_MAKER"
            return (
                exit_side,
                exit_px,
                f"{tag} (p={p_h:.3f} cev={cev:+.2f} ret={ret_bp:+.2f}bp)",
            )

    # Lane B: InventoryHazard ContEV OR p exit (EXIT_HAZARD only; never entry veto)
    # CROSS: p>=0.65 emergency cross LIMIT; MAKER: ContEV<0 & p<0.65 passive LIMIT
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
            from antigravity.quant_pipeline.distilled_policy import decide_ih_exit_mode

            mode, p_h, cev = decide_ih_exit_mode(
                age, drawdown_bp, mfe_recovery_bp, lut=get_policy_lut()
            )
        except Exception:
            mode, p_h, cev = None, 0.0, 0.0
        if mode in ("CROSS", "MAKER"):
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            if mode == "CROSS":
                # Unfavorable touch → taker/cross LIMIT
                exit_px = bb if exit_side == "SELL" else ba
                tag = "ML_INVENTORY_HAZARD_EXIT_CROSS"
            else:
                # Passiveing maker LIMIT (opposite-side touch; no forced-cross slip path)
                exit_px = ba if exit_side == "SELL" else bb
                tag = "ML_INVENTORY_HAZARD_EXIT_MAKER"
            try:
                append_shadow_eval_event(
                    {
                        "event": "DRYRUN_IH_EXIT",
                        "rule_id": "ML_INVENTORY_HAZARD_EXIT",
                        "strategy": strat_name,
                        "mode": mode,
                        "p_hardstop": float(p_h),
                        "continuation_ev_bp": float(cev) if cev == cev else None,
                        "hold_sec": float(age),
                        "drawdown_bp": float(drawdown_bp),
                        "mfe_recovery_bp": float(mfe_recovery_bp),
                        "ret_bp": float(ret_bp),
                        "decision": mode,
                        "ab_epoch": "IH_CONTEV_PHASE_BC_V1",
                    },
                    path=SHADOW_EVAL_LOG,
                )
            except Exception:
                pass
            return (
                exit_side,
                exit_px,
                f"{tag} (p={p_h:.3f} cev={cev:+.2f} ret={ret_bp:+.2f}bp)",
            )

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
    # Order: MAX_HOLD cross > PROT CAP/TIMEOUT > TP maker > SL > soft > resting
    # (strict90: never let TP / PROT_RESTING_LOCK bypass age>=MAX_HOLD_S)
    # -------------------------------------------------------------
    if pos is not None:
        age = now - pos.entry_time
        ret_bp = ((mid - pos.entry_price) / pos.entry_price * 1e4) if pos.side == "BUY" else ((pos.entry_price - mid) / pos.entry_price * 1e4)

        # A) Forced max-hold cross — before TP maker / PROT lock
        if age >= MAX_HOLD_S:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = bb if exit_side == "SELL" else ba  # unfavorable touch → taker cross
            return exit_side, exit_px, f"MAX_HOLD_CROSS (ret={ret_bp:+.2f}bp age={age:.1f}s)"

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

        # C) Take Profit maker (only reachable when age < MAX_HOLD_S)
        if ret_bp >= TP_BP and age < MAX_HOLD_S:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            return exit_side, exit_px, f"TP (ret={ret_bp:+.2f}bp age={age:.1f}s)"

        # D) Stop Loss (age handled above)
        if ret_bp <= SL_BP:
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
    if name.endswith("_MODEL_D") or name == "MS1x2_PROT_MODEL_D":
        return "Legacy [PROT+MODEL_D]"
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

        # Elite-only active set (GO 2026-11-21). decide_strategy still knows full BASE set.
        # Lane A baseline (MS1x2_PROT) remains parameter-frozen.
        # Model D is a pure-add overlay lane (does not mutate MS1x2_PROT).
        self.strat_names: List[str] = list(ELITE_ACTIVE_STRATEGIES)
        from antigravity.quant_pipeline.mm_model_d_policy import ModelDPolicy

        self.model_d_policy = ModelDPolicy()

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
                    f"{name} (PROT+ModelD QuoteSkew+IH)"
                    if (name.endswith("_MODEL_D") or name == "MS1x2_PROT_MODEL_D")
                    else (
                        f"{name} (PROT+ML distilled LUT Lane-B)"
                        if name.endswith("_MLB")
                        else f"{name} ({'急落回避+CAP' if name.endswith('_PROT') else '通常'})"
                    )
                ),
            )
            for name in self.strat_names
        }

        self.last_report_t = time.time()
        self.start_t = time.time()
        self.order_counter = 0

        # Shadow Rule Reloader (Observation-Only)
        self.shadow_reloader = RuleHotReloader(AG / "data" / "config" / "active_shadow_rules.json", check_interval_sec=60.0)

        # Challenger Arena — hot-reload; Lane A untouched
        self.challenger_reloader = ChallengerArenaReloader(
            ARENA_REGISTRY_PATH, check_interval_sec=60.0
        )
        self.pruned_ids: set = set()
        self._pruned_mtime: float = 0.0
        self._reload_pruned_registry(force=True)
        self._sync_challenger_slots()

        # Liveparity layers (ToxicFillBias / CrossExitSlip / LatencyBuffer)
        self.toxic_bias = ToxicFillBias()
        self.cross_slip = CrossExitSlip(
            version=SIM_MODEL_VERSION, calibration_n=SIM_MODEL_CALIBRATION_N
        )
        self.latency = LatencyBuffer(post_ack_sec=POST_ACK_SEC, cancel_rtt_sec=0.12)
        self.mid_hist: Deque[Tuple[float, float]] = deque(maxlen=120)
        self.liveparity_counters = {
            "toxic_refuse": 0,
            "toxic_shift": 0,
            "cross_slip_applied": 0,
            "latency_post_gate_skips": 0,
            "entries_accepted": 0,
        }
        self.tape = LiveparityTapeWriter(
            interval_sec=TAPE_INTERVAL_SEC, sim_model=SIM_MODEL
        )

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
            f"(elite={len(ELITE_ACTIVE_STRATEGIES)} CH_arena=off) interval={self.interval}s "
            f"LIVE=OFF sim_model={SIM_MODEL} tape_interval={TAPE_INTERVAL_SEC}s"
        )
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
        self._write_liveparity_state(time.time())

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
            self.mid_hist.append((now_sec, mid))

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

            # 3. Evaluate & Settle all strategies in parallel (skip PRUNED)
            self._reload_pruned_registry()
            for strat in list(self.strat_names):
                if strat in self.pruned_ids:
                    continue
                self._step_strategy(
                    strat, m, flow, bb, ba, mid, now_sec,
                    tick_execs=tick_execs,
                    micro_skew_bp=micro_skew_bp,
                    l1_ratio=l1_ratio,
                    freeze_ms=freeze_ms,
                )

            # 3-A. Challenger arena hot-reload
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
                        append_shadow_eval_event(
                            {
                                "event": "DRYRUN_SHADOW_VETO",
                                "time": _format_iso(now_sec),
                                "is_shadow_veto": True,
                                "veto_rule_id": veto_rule_id,
                                "features": shadow_features,
                            },
                            path=SHADOW_EVAL_LOG,
                        )
                except Exception:
                    pass

            # 3-C. Immediate tape sample at strategy tick
            spread_bp = (ba - bb) / mid * 1e4 if mid > 0 else 0.0
            self.tape.maybe_write(
                now_sec,
                bb=bb,
                ba=ba,
                mid=mid,
                bb_sz=bb_sz,
                ba_sz=ba_sz,
                spread_bp=spread_bp,
                micro_skew_bp=micro_skew_bp,
                tick_execs=tick_execs,
                bids_top=tb[:5],
                asks_top=ta[:5],
                liveparity_counters=self.liveparity_counters,
                force=True,
            )

            # 4. Periodical Leaderboard Report
            if now_sec - self.last_report_t >= self.report_interval:
                self._generate_leaderboard(now_sec)
                self.last_report_t = now_sec

            # 5. HF tape sidecar during remaining interval (no extra process)
            deadline = t_loop_start + self.interval
            while self.running and time.time() < deadline:
                t_now = time.time()
                bb2, ba2, mid2 = self._fetch_board_snapshot(t_now)
                tick2 = self._poll_execs(t_now)
                if bb2 > 0 and ba2 > bb2 and mid2 > 0:
                    bb_sz2 = self.bids.get(bb2, 0.0)
                    ba_sz2 = self.asks.get(ba2, 0.0)
                    micro2 = (bb2 * ba_sz2 + ba2 * bb_sz2) / (bb_sz2 + ba_sz2 + 1e-12)
                    skew2 = (micro2 - mid2) / mid2 * 1e4
                    tb2 = [
                        {"price": p, "size": s}
                        for p, s in sorted(self.bids.items(), reverse=True)[:5]
                    ]
                    ta2 = [
                        {"price": p, "size": s}
                        for p, s in sorted(self.asks.items())[:5]
                    ]
                    self.tape.maybe_write(
                        t_now,
                        bb=bb2,
                        ba=ba2,
                        mid=mid2,
                        bb_sz=bb_sz2,
                        ba_sz=ba_sz2,
                        spread_bp=(ba2 - bb2) / mid2 * 1e4,
                        micro_skew_bp=skew2,
                        tick_execs=tick2,
                        bids_top=tb2,
                        asks_top=ta2,
                        liveparity_counters=self.liveparity_counters,
                    )
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                time.sleep(min(TAPE_INTERVAL_SEC, remaining))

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
        # LatencyBuffer: order not fillable until post_ack elapses
        if wo is not None and (now - float(wo.post_time)) < POST_ACK_SEC:
            self.liveparity_counters["latency_post_gate_skips"] += 1
        elif wo is not None:
            for order, src in paper.consume(tick_execs, bb, ba, now):
                fill_px = float(order.price)
                fill_side = order.side
                if pos is None:
                    # ToxicFillBias on entry after queue depleted
                    mom_1s = self._mid_mom_1s_bp(now, mid)
                    adverse_tape = (
                        float(flow.get("ta_200ms") or 0.0)
                        if fill_side == "BUY"
                        else float(flow.get("tb_200ms") or 0.0)
                    )
                    dec = self.toxic_bias.decide(
                        fill_side,
                        mom_1s,
                        adverse_tape=adverse_tape,
                        queue_depleted=True,
                    )
                    if not dec.allow:
                        self.liveparity_counters["toxic_refuse"] += 1
                        # Reject toxic fill: pull quote, do not open
                        paper.request_cancel(fill_side, now)
                        self.working_orders[name] = None
                        st.working_side = ""
                        st.working_price = 0.0
                        wo = None
                        break
                    if dec.fill_px_shift_bp != 0.0:
                        fill_px, _ = self.toxic_bias.apply_px_shift(
                            fill_side, fill_px, dec.fill_px_shift_bp
                        )
                        self.liveparity_counters["toxic_shift"] += 1
                        src = f"{src}|TOXIC_SHIFT"
                    self.liveparity_counters["entries_accepted"] += 1
                    self.positions[name] = Position(
                        side=fill_side,
                        size=SIZE_BTC,
                        entry_price=fill_px,
                        entry_time=now,
                        entry_tag=wo.tag,
                        entry_fill_src=src,
                    )
                    st.current_pos = SIZE_BTC if fill_side == "BUY" else -SIZE_BTC
                    # EntryEV observe-only (does not alter fill)
                    try:
                        ofi_now = float(m.get("recent_ofi") or 0.0) if isinstance(m, dict) else 0.0
                        _get_entry_ev_observer().on_fill_result(
                            source="UNIFIED",
                            strategy_id=name,
                            filled=True,
                            now=now,
                            entry_px=fill_px,
                            current_ofi_1s=ofi_now,
                        )
                        _get_pos_ev().on_fill(
                            source="UNIFIED",
                            strategy_id=name,
                            side=fill_side,
                            entry_px=fill_px,
                            now=now,
                            group="UNIFIED",
                        )
                    except Exception:
                        pass
                else:
                    # Exit maker: same ToxicFillBias as entry (refuse keeps position)
                    mom_1s = self._mid_mom_1s_bp(now, mid)
                    adverse_tape = (
                        float(flow.get("ta_200ms") or 0.0)
                        if fill_side == "BUY"
                        else float(flow.get("tb_200ms") or 0.0)
                    )
                    dec = self.toxic_bias.decide(
                        fill_side,
                        mom_1s,
                        adverse_tape=adverse_tape,
                        queue_depleted=True,
                    )
                    if not dec.allow:
                        self.liveparity_counters["toxic_refuse"] += 1
                        paper.request_cancel(fill_side, now)
                        self.working_orders[name] = None
                        st.working_side = ""
                        st.working_price = 0.0
                        wo = None
                        break
                    if dec.fill_px_shift_bp != 0.0:
                        fill_px, _ = self.toxic_bias.apply_px_shift(
                            fill_side, fill_px, dec.fill_px_shift_bp
                        )
                        self.liveparity_counters["toxic_shift"] += 1
                        src = f"{src}|TOXIC_SHIFT"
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
                    st.note_trade(ret_bp)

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
                    try:
                        _get_entry_ev_observer().on_path_outcome(
                            source="UNIFIED",
                            strategy_id=name,
                            realized_pnl_bp=ret_bp,
                            now=now,
                            mid=mid,
                        )
                        _get_pos_ev().on_close(source="UNIFIED", strategy_id=name)
                    except Exception:
                        pass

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
            try:
                _get_entry_ev_observer().on_mark(
                    source="UNIFIED", strategy_id=name, mid=mid, now=now
                )
            except Exception:
                pass
            # PositionEV SHADOW-only (never alters exit decision)
            try:
                _get_pos_ev().on_tick(
                    source="UNIFIED",
                    strategy_id=name,
                    mid=mid,
                    now=now,
                    mfe_bp=float(pos.mfe_bp),
                    mae_bp=-float(pos.mae_bp),  # platform stores adverse magnitude
                    group="UNIFIED",
                    bb=bb,
                    ba=ba,
                    m=m if isinstance(m, dict) else {},
                    flow=flow if isinstance(flow, dict) else {},
                )
            except Exception:
                pass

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
        # VCP②: after MFE arm, lock at breakeven floor via passive maker (not market dump)
        # Never override MAX_HOLD / SL / CAP / TIMEOUT forced crosses.
        if chal and pos is not None:
            ec = chal.get("exit_controls") or {}
            if str(ec.get("exit_type") or "") == "PASSIVE_MAKER_LOCK":
                arm = float(ec.get("breakeven_arm_mfe_bp") or 1.5)
                floor = float(ec.get("breakeven_floor_bp") or 0.1)
                hold_age = now - pos.entry_time
                cur_ret = (
                    ((mid - pos.entry_price) / pos.entry_price * 1e4)
                    if pos.side == "BUY"
                    else ((pos.entry_price - mid) / pos.entry_price * 1e4)
                )
                rs = str(reason or "")
                forced = (
                    hold_age >= MAX_HOLD_S
                    or "MAX_HOLD" in rs
                    or rs.startswith("SL")
                    or "CAP_EXIT" in rs
                    or "TIMEOUT_EXIT" in rs
                    or "ML_INVENTORY_HAZARD_EXIT_CROSS" in rs
                )
                if (
                    not forced
                    and float(pos.mfe_bp) >= arm
                    and cur_ret <= floor
                ):
                    exit_side = "SELL" if pos.side == "BUY" else "BUY"
                    exit_px = ba if exit_side == "SELL" else bb
                    target_side, target_px, reason = (
                        exit_side,
                        exit_px,
                        "CH_BREAKEVEN_LOCK",
                    )
        if pos is None and name.endswith("_MLB"):
            target_side, target_px, reason = _apply_mlb_entry_skew(
                True, target_side, target_px, reason, bb, ba, mid, micro_skew_bp
            )
        # Model D causal Quote Skew (no veto): deepen quote when danger >= past rolling p75
        if pos is None and (name.endswith("_MODEL_D") or name == "MS1x2_PROT_MODEL_D"):
            if target_side is not None and target_px is not None and reason not in ("PULL", "UNKNOWN"):
                ts2, px2, suffix, _skewed = self.model_d_policy.decide_entry_skew(
                    side=target_side,
                    px=float(target_px),
                    bb=bb,
                    ba=ba,
                    mid=mid,
                    flow=flow if isinstance(flow, dict) else {},
                    micro_skew_bp=float(micro_skew_bp),
                )
                if suffix:
                    target_side, target_px, reason = ts2, px2, f"{reason}{suffix}"
            else:
                # still observe danger causally when flat/no quote
                self.model_d_policy.decide_entry_skew(
                    side=None,
                    px=None,
                    bb=bb,
                    ba=ba,
                    mid=mid,
                    flow=flow if isinstance(flow, dict) else {},
                    micro_skew_bp=float(micro_skew_bp),
                )

        # Immediate aggressive TAKER CROSS EXIT (MAX_HOLD, SL, PROT, ML hazard)
        if pos is not None and target_side is not None and target_px is not None:
            is_cross_exit = (
                reason.startswith("SL")
                or "MAX_HOLD" in reason
                or "CAP_EXIT" in reason
                or "TIMEOUT_EXIT" in reason
                or "ML_INVENTORY_HAZARD_EXIT_CROSS" in reason
                or "MODEL_D_IH_EXIT_CROSS" in reason
                or (
                    "ML_INVENTORY_HAZARD_EXIT" in reason
                    and "MAKER" not in reason
                    and "CROSS" not in reason
                )  # legacy tag → cross
                or (pos.side == "BUY" and target_side == "SELL" and target_px <= bb)
                or (pos.side == "SELL" and target_side == "BUY" and target_px >= ba)
            )
            # MAKER IH exit: resting LIMIT (no CrossExitSlip)
            if "ML_INVENTORY_HAZARD_EXIT_MAKER" in reason or "MODEL_D_IH_EXIT_MAKER" in reason:
                is_cross_exit = False
            # Ensure TP and RESTING limit orders are treated as resting maker orders
            if is_cross_exit and not reason.startswith("TP") and not reason.startswith("RESTING"):
                fill_px = float(target_px)
                fill_side = target_side
                # CrossExitSlip: adverse overshoot on forced cross (liveparity)
                slip_bp = float(self.cross_slip.slip_bp(reason))
                if fill_side == "SELL":
                    fill_px = fill_px * (1.0 + slip_bp / 10000.0)
                else:
                    fill_px = fill_px * (1.0 - slip_bp / 10000.0)
                self.liveparity_counters["cross_slip_applied"] += 1
                # LatencyBuffer: mark cross as ack-delayed (smoke of OMS RTT)
                self.latency.enqueue_cancel(now, {"side": fill_side, "reason": reason})
                self.latency.pop_ready(now + 1.0)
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
                st.note_trade(ret_bp)

                if st.total_pnl_bp > st.peak_pnl_bp:
                    st.peak_pnl_bp = st.total_pnl_bp
                dd = st.peak_pnl_bp - st.total_pnl_bp
                if dd > st.max_drawdown_bp:
                    st.max_drawdown_bp = dd

                try:
                    _get_entry_ev_observer().on_path_outcome(
                        source="UNIFIED",
                        strategy_id=name,
                        realized_pnl_bp=ret_bp,
                        now=now,
                        mid=mid,
                    )
                    _get_pos_ev().on_close(source="UNIFIED", strategy_id=name)
                except Exception:
                    pass
                exit_wo = WorkingOrder(
                    order_id=f"ORD_EXIT_{name}_{now:.3f}",
                    side=fill_side,
                    price=fill_px,
                    size=SIZE_BTC,
                    post_time=now,
                    post_mid=mid,
                    tag=reason,
                )
                self._record_trade(
                    name,
                    pos,
                    exit_wo,
                    ret_bp,
                    pnl_jpy,
                    hold_s,
                    now,
                    exit_fill_src="TAKER_CROSS_LIVEPARITY",
                    exit_slip_bp=slip_bp,
                )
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
                # EntryEV: unfilled cancel (entry posts only)
                if pos is None:
                    try:
                        ofi_now = float(m.get("recent_ofi") or 0.0) if isinstance(m, dict) else 0.0
                        _get_entry_ev_observer().on_fill_result(
                            source="UNIFIED",
                            strategy_id=name,
                            filled=False,
                            now=now,
                            current_ofi_1s=ofi_now,
                        )
                    except Exception:
                        pass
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
                # EntryEV POST snapshot (entry only; exit posts excluded)
                if pos is None:
                    try:
                        feats = extract_unified_post_features(
                            m=m if isinstance(m, dict) else {},
                            flow=flow if isinstance(flow, dict) else {},
                            bb=bb,
                            ba=ba,
                            mid=mid,
                            mid_hist=list(self.mid_hist),
                            now=now,
                            micro_skew_bp=micro_skew_bp,
                        )
                        _get_entry_ev_observer().on_post(
                            source="UNIFIED",
                            strategy_id=name,
                            side=target_side,
                            features=feats,
                            posted=True,
                            now=now,
                        )
                    except Exception:
                        pass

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

    def _mid_mom_1s_bp(self, now: float, mid: float) -> float:
        """Causal mid momentum over ~1s from local mid_hist (no fwd labels)."""
        if mid <= 0 or not self.mid_hist:
            return 0.0
        target = now - 1.0
        ref = None
        for t, m in self.mid_hist:
            if t <= target:
                ref = m
            else:
                break
        if ref is None or ref <= 0:
            ref = self.mid_hist[0][1]
        return (mid - ref) / ref * 1e4

    def _write_liveparity_state(self, now: float) -> None:
        payload = {
            "ts_jst": _format_iso(now),
            "sim_model": SIM_MODEL,
            "sim_model_version": SIM_MODEL_VERSION,
            "calibration_n": SIM_MODEL_CALIBRATION_N,
            "liveparity_counters": dict(self.liveparity_counters),
            "cross_slip": self.cross_slip.metadata(),
            "tape": {
                "rows_written": self.tape.rows_written,
                "interval_sec": self.tape.interval_sec,
                "current_file": str(self.tape._fp_path) if self.tape._fp_path else None,
                "out_dir": str(self.tape.out_dir),
            },
            "pid": os.getpid(),
            "AUTO_APPLY_LIVE": False,
            "LIVE": "OFF",
        }
        try:
            STATE_FILE.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except Exception as exc:
            _log(f"liveparity state write failed: {exc}")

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
        exit_slip_bp: float = 0.0,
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
            "fill_rule": "QUEUE_STRICT_OWN+LIVEPARITY",
            "sim_model": SIM_MODEL,
            "sim_model_version": SIM_MODEL_VERSION,
            "calibration_n": SIM_MODEL_CALIBRATION_N,
            "exit_slip_bp": round(float(exit_slip_bp), 4),
            "liveparity": {
                "toxic_refuse": self.liveparity_counters["toxic_refuse"],
                "toxic_shift": self.liveparity_counters["toxic_shift"],
                "cross_slip_applied": self.liveparity_counters["cross_slip_applied"],
            },
        }
        with LEDGER_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if self.liveparity_counters["cross_slip_applied"] % 25 == 0:
            self._write_liveparity_state(now)

    def _reload_pruned_registry(self, force: bool = False) -> None:
        """Hot-load pruned_registry.json; pause PRUNED strategies without process stop."""
        try:
            if not PRUNED_REGISTRY_PATH.exists():
                self.pruned_ids = set()
                self._pruned_mtime = 0.0
                return
            mtime = PRUNED_REGISTRY_PATH.stat().st_mtime
            if (not force) and mtime == self._pruned_mtime:
                return
            data = json.loads(PRUNED_REGISTRY_PATH.read_text(encoding="utf-8"))
            lock = data.get("governance_lock") or {}
            if lock.get("LIVE") not in (None, "OFF"):
                return
            ids = set()
            for row in data.get("pruned") or []:
                if str(row.get("status") or "") == "PRUNED":
                    sid = str(row.get("strategy_id") or "")
                    if sid:
                        ids.add(sid)
            self.pruned_ids = ids
            self._pruned_mtime = mtime
        except Exception as exc:
            _log(f"pruned_registry reload failed: {exc}")

    def _generate_leaderboard(self, now: float) -> None:
        self._reload_pruned_registry()
        # Representative only: drop CH_* clones from scoring/display
        rows = [
            s
            for s in self.stats.values()
            if (not s.name.startswith("CH_")) and (s.name not in self.pruned_ids)
        ]
        cards = {s.name: s.honest_scorecard() for s in rows}
        rows.sort(
            key=lambda s: (
                cards[s.name]["median_bp"],
                cards[s.name]["leave_top3_net_bp"],
                s.total_pnl_bp,
            ),
            reverse=True,
        )

        from scripts.research.prot_normal_paired import compute_paired_prot_normal

        row_dicts = [
            {
                **cards[r.name],
                "wins": r.wins,
                "win_rate": r.win_rate,
                "pnl_bp": r.total_pnl_bp,
            }
            for r in rows
        ]
        active_n = len(rows)
        pruned_n = len(self.pruned_ids)
        paired = compute_paired_prot_normal(
            row_dicts, active_n=active_n, pruned_n=pruned_n
        )

        lines = [
            f"# Unified DRYRUN Multi-Strategy Leaderboard",
            f"",
            f"**Generated:** {_format_iso(now)}  ",
            f"**Uptime:** {timedelta(seconds=int(now - self.start_t))}  ",
            paired["total_strategies_line"],
            f"**Scoring:** representative (CH excluded) · rank=median→leave_top3 · "
            f"PROTΔ=complete pairs only  ",
            f"**Elite active:** {len(ELITE_ACTIVE_STRATEGIES)}  ",
            f"**Sim model:** `{SIM_MODEL}` (calib={SIM_MODEL_CALIBRATION_N}, ver={SIM_MODEL_VERSION})  ",
            f"**Fill rule:** QUEUE_STRICT_OWN+LIVEPARITY | Exit: TAKER_CROSS_LIVEPARITY (+CrossExitSlip)  ",
            f"**Liveparity:** toxic_refuse={self.liveparity_counters['toxic_refuse']} "
            f"toxic_shift={self.liveparity_counters['toxic_shift']} "
            f"cross_slip={self.liveparity_counters['cross_slip_applied']} "
            f"entries_ok={self.liveparity_counters['entries_accepted']}  ",
            f"**HF tape:** interval={TAPE_INTERVAL_SEC}s rows={self.tape.rows_written} "
            f"dir=`liveparity_tape/`  ",
            f"**Queue Metrics:** queue_fills={sum(p.queue_fills for p in self.papers.values())} "
            f"head_cross={sum(p.head_cross_fills for p in self.papers.values())} "
            f"blocked_cross={sum(p.blocked_cross for p in self.papers.values())}  ",
            f"**Unified Ledger:** [`{LEDGER_FILE.name}`](file://{LEDGER_FILE})  ",
            f"",
            f"### 🛡️ Group Summary: PROT vs Normal — Paired Only (no clone sum / no unpaired Δ)",
            *paired["summary_md_lines"],
            f"",
            f"| Rank | Strategy | Category | N | median_bp | leave_top3 | PF | MaxDD | Sum (bp) | WR | Pos |",
            f"|:---:|:---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|:---:|",
        ]

        for i, s in enumerate(rows, 1):
            c = cards[s.name]
            pos_str = f"{s.current_pos:+.3f}" if s.current_pos != 0 else "FLAT"
            lines.append(
                f"| #{i} | **{s.name}** | {s.category} | {c['n']} | "
                f"**{c['median_bp']:+.2f}** | **{c['leave_top3_net_bp']:+.2f}** | "
                f"{c['pf']:.2f} | {c['max_dd_bp']:.2f} | {s.total_pnl_bp:+.2f} | "
                f"{s.win_rate:.1f}% | `{pos_str}` |"
            )

        md_content = "\n".join(lines) + "\n"
        LEADERBOARD_MD.write_text(md_content, encoding="utf-8")
        self._write_liveparity_state(now)

        # Also print top 5 to stdout
        _log(
            f"=== LEADERBOARD SNAPSHOT sim_model={SIM_MODEL} "
            f"(Rep Trades={sum(s.trades for s in rows)} strategies={len(rows)}) "
            f"toxic_refuse={self.liveparity_counters['toxic_refuse']} "
            f"cross_slip={self.liveparity_counters['cross_slip_applied']} ==="
        )
        for s in rows[:5]:
            c = cards[s.name]
            _log(
                f"  #{s.name}: N={c['n']} med={c['median_bp']:+.2f} "
                f"L3={c['leave_top3_net_bp']:+.2f} PF={c['pf']:.2f} "
                f"DD={c['max_dd_bp']:.1f} sum={s.total_pnl_bp:+.2f}bp"
            )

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
        try:
            self.tape.close()
        except Exception:
            pass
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
