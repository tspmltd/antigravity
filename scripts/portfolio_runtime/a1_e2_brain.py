# -*- coding: utf-8 -*-
"""A1 netting + single-owner TF lifecycle (X3) + MM-scoped LUT helpers.

Architecture (Phase-1 R1+X3):
  - TfEdgeEmitter: tip pulses → edge tokens (1 fire = 1 lifecycle; re-arm on 0)
  - TfSingleOwnerSM: SOLE owner of IDLE→ENTERING→HOLDING→EXITING→IDLE
  - X3 exits (TF): Catastrophe → opposing OVERHEAT → FlowDecay/ContEV
  - MM LUT / wall_collapse: Lane B only (use_mm_exits=True); detached from TF
  - R1: export tf_active / regime_state so Lane B pauses while TF holds
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from scripts.portfolio_runtime import ORDER_SIZE_BTC, TF_M2_STRATEGIES
from scripts.portfolio_runtime.contracts import OrderIntentMeta
from scripts.portfolio_runtime.gapcore_uds_client import (
    URGENCY_CROSS,
    URGENCY_EMERGENCY,
    URGENCY_PASSIVE,
)

log = logging.getLogger(__name__)

CATASTROPHIC_SL_BP = -90.0
HARD_P_HARDSTOP = 0.65
CANCEL_SPIKE_VETO = 0.45
DEPLETION_VETO = 0.35
REPLENISH_VACUUM = 0.25
VIOLENT_WALL_DEPLETION = 0.55
# X3 flow / cost-aware defaults (TF path; no MM LUT)
EXIT_COST_FLOOR_BP = 1.5
FLOW_HOLD_TH = 0.05
FLOW_SURGE_OPP = -0.25
CONT_EV_FLOW_SCALE = 8.0
CONT_EV_MFE_SCALE = 0.15
CONT_EV_TIME_DECAY = 0.02

FEATURE_BY_STRATEGY = {
    "TF_OVERHEAT_STALL_900": "overheat_stall_rev",
    "TF_BREAKOUT_FLOW_EV_900": "breakout_flow_900s",
    "TF_TAKER_TREND_VR20_IMB85_120": "taker_trend_10s_vr20_imb85_long",
}
TREND_SIDS = frozenset(
    {"TF_BREAKOUT_FLOW_EV_900", "TF_TAKER_TREND_VR20_IMB85_120"}
)

_DEFAULT_MICRO_CFG = (
    Path(__file__).resolve().parents[2] / "config" / "a1_e2_microstructure.json"
)
_MICRO_CFG_LOADED: Optional[Path] = None


def load_microstructure_thresholds(path: Optional[Path] = None) -> Dict[str, float]:
    """Load versioned production thresholds; mutate module defaults in-place."""
    global CATASTROPHIC_SL_BP, HARD_P_HARDSTOP, CANCEL_SPIKE_VETO
    global DEPLETION_VETO, REPLENISH_VACUUM, VIOLENT_WALL_DEPLETION, _MICRO_CFG_LOADED
    cfg_path = Path(path) if path else _DEFAULT_MICRO_CFG
    out = {
        "cancel_spike_veto": CANCEL_SPIKE_VETO,
        "depletion_veto": DEPLETION_VETO,
        "replenish_vacuum": REPLENISH_VACUUM,
        "violent_wall_depletion": VIOLENT_WALL_DEPLETION,
        "hard_p_hardstop": HARD_P_HARDSTOP,
        "catastrophic_sl_bp": CATASTROPHIC_SL_BP,
    }
    if not cfg_path.exists():
        log.warning("microstructure config missing: %s — using baked defaults", cfg_path)
        return out
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        th = raw.get("thresholds") or raw
        CANCEL_SPIKE_VETO = float(th.get("cancel_spike_veto", CANCEL_SPIKE_VETO))
        DEPLETION_VETO = float(th.get("depletion_veto", DEPLETION_VETO))
        REPLENISH_VACUUM = float(th.get("replenish_vacuum", REPLENISH_VACUUM))
        VIOLENT_WALL_DEPLETION = float(
            th.get("violent_wall_depletion", VIOLENT_WALL_DEPLETION)
        )
        HARD_P_HARDSTOP = float(th.get("hard_p_hardstop", HARD_P_HARDSTOP))
        CATASTROPHIC_SL_BP = float(th.get("catastrophic_sl_bp", CATASTROPHIC_SL_BP))
        _MICRO_CFG_LOADED = cfg_path
        out = {
            "cancel_spike_veto": CANCEL_SPIKE_VETO,
            "depletion_veto": DEPLETION_VETO,
            "replenish_vacuum": REPLENISH_VACUUM,
            "violent_wall_depletion": VIOLENT_WALL_DEPLETION,
            "hard_p_hardstop": HARD_P_HARDSTOP,
            "catastrophic_sl_bp": CATASTROPHIC_SL_BP,
            "schema_version": raw.get("schema_version"),
            "path": str(cfg_path),
        }
        log.info(
            "loaded microstructure thresholds from %s spike=%.4f dep=%.4f rep=%.4f",
            cfg_path,
            CANCEL_SPIKE_VETO,
            DEPLETION_VETO,
            REPLENISH_VACUUM,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("microstructure config load failed (%s) — baked defaults", exc)
    return out


def ensure_microstructure_thresholds_loaded(path: Optional[Path] = None) -> Dict[str, float]:
    """Idempotent load for production Runtime100 startup (tests leave defaults)."""
    if _MICRO_CFG_LOADED is not None and path is None:
        return {
            "cancel_spike_veto": CANCEL_SPIKE_VETO,
            "depletion_veto": DEPLETION_VETO,
            "replenish_vacuum": REPLENISH_VACUUM,
            "violent_wall_depletion": VIOLENT_WALL_DEPLETION,
            "hard_p_hardstop": HARD_P_HARDSTOP,
            "catastrophic_sl_bp": CATASTROPHIC_SL_BP,
            "path": str(_MICRO_CFG_LOADED),
        }
    return load_microstructure_thresholds(path)


class ExitPhase(str, Enum):
    EV_HOLD = "EV_HOLD"
    FLATTEN_SOFT = "FLATTEN_SOFT"
    FLATTEN_HARD = "FLATTEN_HARD"


@dataclass
class E2Decision:
    target: int
    urgency: str
    reason: str
    phase: ExitPhase
    entry_attr: str = ""
    p_hardstop: float = 0.0
    cont_ev_bp: float = 0.0
    lut_ok: bool = False


@dataclass
class LutEval:
    p_hardstop: float
    cont_ev_bp: float
    lut_ok: bool
    source: str  # lut|flow_fallback
    error: str = ""


def a1_net_target(
    desired_legs: Dict[str, float],
    *,
    unit_btc: float = 0.001,
    block_pyramid: bool = True,
) -> Tuple[int, str]:
    nonzero = {
        k: float(v)
        for k, v in desired_legs.items()
        if abs(float(v or 0)) >= unit_btc * 0.5
    }
    if not nonzero:
        return 0, "FLAT"
    signs = {1 if v > 0 else -1 for v in nonzero.values()}
    net = sum(nonzero.values())
    attr = "+".join(sorted(nonzero.keys()))
    if block_pyramid and len(nonzero) > 1 and len(signs) == 1:
        t = 1 if net > 0 else -1
        return t, f"ENTRY_A1_PYRAMID_SUPPRESS:{attr}"
    if abs(net) < unit_btc * 0.5:
        return 0, f"FLAT_NETTED:{attr}"
    t = 1 if net > 0 else -1
    return t, f"ENTRY_A1:{attr}"


def entry_veto_reason(entry_target: int, tip: Dict[str, float]) -> Optional[str]:
    """Block toxic directional entries from microstructure tip features."""
    if entry_target == 0:
        return None
    spike = float(tip.get("cancel_spike_no_taker") or 0.0)
    if spike >= CANCEL_SPIKE_VETO:
        return f"ENTRY_VETO_CANCEL_SPIKE:{spike:.3f}"
    replenish = float(tip.get("book_replenish_ratio") or 1.0)
    if entry_target > 0:
        # Long needs ask liquidity; opposing ask vacuum / bid collapse toxic for chase
        dep_ask = float(tip.get("queue_depletion_rate_ask") or 0.0)
        wall_ask = float(tip.get("wall_collapse_ask") or 0.0)
        if wall_ask >= 1.0 or (dep_ask >= DEPLETION_VETO and replenish < REPLENISH_VACUUM):
            return f"ENTRY_VETO_ASK_VACUUM:dep={dep_ask:.3f}:rep={replenish:.3f}"
    else:
        dep_bid = float(tip.get("queue_depletion_rate_bid") or 0.0)
        wall_bid = float(tip.get("wall_collapse_bid") or 0.0)
        if wall_bid >= 1.0 or (dep_bid >= DEPLETION_VETO and replenish < REPLENISH_VACUUM):
            return f"ENTRY_VETO_BID_VACUUM:dep={dep_bid:.3f}:rep={replenish:.3f}"
    return None


def wall_collapse_for_position(actual_lots: int, tip: Dict[str, float]) -> Tuple[bool, bool]:
    """Return (soft_collapse, violent_collapse) for open position support wall."""
    if actual_lots > 0:
        dep = float(tip.get("queue_depletion_rate_bid") or 0.0)
        wall = float(tip.get("wall_collapse_bid") or 0.0)
        rep = float(tip.get("book_replenish_ratio") or 1.0)
    elif actual_lots < 0:
        dep = float(tip.get("queue_depletion_rate_ask") or 0.0)
        wall = float(tip.get("wall_collapse_ask") or 0.0)
        rep = float(tip.get("book_replenish_ratio") or 1.0)
    else:
        return False, False
    violent = wall >= 1.0 or dep >= VIOLENT_WALL_DEPLETION
    soft = wall >= 1.0 or (dep >= DEPLETION_VETO and rep < REPLENISH_VACUUM)
    return soft, violent


class PositionEvLut:
    """O(1) InventoryHazard LUT wrapper with flow-based fail-soft fallback."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path
        self._lut: Any = None
        self._warned = False
        self.last_source = "uninitialized"
        self.last_error = ""
        self._try_load()

    def _try_load(self) -> None:
        try:
            from antigravity.quant_pipeline.distilled_policy import (
                DistilledPolicyLUT,
                continuation_ev_bp,
            )

            self._continuation_ev_bp = continuation_ev_bp
            self._lut = DistilledPolicyLUT(self.path)
            if not self._lut.hazard_valid:
                self.last_error = self._lut._load_error or "LUT_INVALID"
                self.last_source = "flow_fallback"
                if not self._warned:
                    log.warning("Position-EV LUT unavailable: %s — flow fallback", self.last_error)
                    self._warned = True
            else:
                self.last_source = "lut"
                self.last_error = ""
        except Exception as exc:  # noqa: BLE001
            self._lut = None
            self.last_error = f"LUT_IMPORT:{type(exc).__name__}:{exc}"
            self.last_source = "flow_fallback"
            if not self._warned:
                log.warning("Position-EV LUT load failed: %s — flow fallback", self.last_error)
                self._warned = True

    def evaluate(
        self,
        *,
        hold_sec: float,
        unrealized_bp: float,
        mfe_bp: float = 0.0,
    ) -> LutEval:
        drawdown = max(0.0, -float(unrealized_bp))
        mfe_rec = max(0.0, float(mfe_bp))
        if self._lut is not None:
            try:
                self._lut.reload()
            except Exception:
                pass
            if getattr(self._lut, "hazard_valid", False):
                ev = self._lut.evaluate_inventory_hazard(hold_sec, drawdown, mfe_rec)
                if ev.get("hazard_valid"):
                    p = float(ev.get("p_hardstop") or 0.0)
                    cev = float(self._continuation_ev_bp(p, mfe_rec))
                    if not math.isfinite(cev):
                        cev = (1.0 - p) * mfe_rec - p * 3.5
                    self.last_source = "lut"
                    self.last_error = ""
                    return LutEval(p, cev, True, "lut")
                self.last_error = str(ev.get("error") or "LUT_INVALID")
        # Flow fallback: higher drawdown / longer hold → higher p
        p = min(1.0, 0.15 + 0.02 * hold_sec + 0.08 * drawdown)
        cev = (1.0 - p) * mfe_rec - p * 3.5
        self.last_source = "flow_fallback"
        if not self._warned:
            log.warning("Position-EV using flow fallback (%s)", self.last_error or "no_lut")
            self._warned = True
        return LutEval(p, cev, False, "flow_fallback", self.last_error)


def flow_cont_ev_bp(
    *,
    pos_sign: int,
    tip: Dict[str, float],
    hold_sec: float,
    mfe_bp: float,
) -> Tuple[float, float, float]:
    """Cost-aware continuation EV from directional flow (TF X3; no MM LUT).

    Returns (cont_ev_bp, exit_cost_bp, aligned_ofi).
    """
    ofi = float(tip.get("recent_ofi") or 0.0)
    aligned = ofi * float(pos_sign)
    spread = float(tip.get("spread_bp") or 0.0)
    if spread <= 0:
        spread = 2.0 * EXIT_COST_FLOOR_BP
    exit_cost = max(EXIT_COST_FLOOR_BP, 0.5 * spread)
    cont = (
        CONT_EV_FLOW_SCALE * aligned
        + CONT_EV_MFE_SCALE * max(0.0, float(mfe_bp))
        - CONT_EV_TIME_DECAY * max(0.0, float(hold_sec))
    )
    return float(cont), float(exit_cost), float(aligned)


class E2ExitStateMachine:
    """Irreversible exit phases for venue actual lots.

    TF production: ``use_mm_exits=False`` (X3 flow path; MM LUT/wall detached).
    MM / Lane B only: ``use_mm_exits=True`` may consult LUT + wall_collapse.
    """

    def __init__(
        self,
        *,
        catastrophic_sl_bp: float = CATASTROPHIC_SL_BP,
        lut: Optional[PositionEvLut] = None,
        use_mm_exits: bool = False,
    ) -> None:
        self.phase = ExitPhase.EV_HOLD
        self.catastrophic_sl_bp = float(catastrophic_sl_bp)
        self.entry_attr = ""
        self.use_mm_exits = bool(use_mm_exits)
        self.lut = lut if (lut is not None or use_mm_exits) else None
        if self.use_mm_exits and self.lut is None:
            self.lut = PositionEvLut()
        self.mfe_bp = 0.0
        self.entry_ts: float = 0.0
        self.open_sid: str = ""

    def reset_flat(self) -> None:
        self.phase = ExitPhase.EV_HOLD
        self.entry_attr = ""
        self.mfe_bp = 0.0
        self.entry_ts = 0.0
        self.open_sid = ""

    def _advance(self, to: ExitPhase) -> None:
        order = [ExitPhase.EV_HOLD, ExitPhase.FLATTEN_SOFT, ExitPhase.FLATTEN_HARD]
        if order.index(to) > order.index(self.phase):
            self.phase = to

    def step(
        self,
        *,
        actual_lots: int,
        entry_target: int,
        entry_reason: str,
        unrealized_bp: float,
        p_hardstop: Optional[float] = None,
        cont_ev_bp: Optional[float] = None,
        wall_collapsed: bool = False,
        violent_wall: bool = False,
        entry_veto: bool = False,
        hold_sec: Optional[float] = None,
        now_ts: Optional[float] = None,
        tip: Optional[Dict[str, float]] = None,
        opposing_overheat: bool = False,
    ) -> E2Decision:
        tip = tip or {}

        if actual_lots == 0 and self.phase != ExitPhase.EV_HOLD:
            if self.phase in (ExitPhase.FLATTEN_SOFT, ExitPhase.FLATTEN_HARD):
                self.reset_flat()

        if actual_lots == 0:
            veto = entry_veto
            veto_reason = None
            if not veto and entry_target != 0:
                veto_reason = entry_veto_reason(entry_target, tip)
                veto = veto_reason is not None
            if veto:
                return E2Decision(
                    0,
                    URGENCY_PASSIVE,
                    veto_reason or "ENTRY_VETO",
                    ExitPhase.EV_HOLD,
                )
            if entry_target == 0:
                return E2Decision(0, URGENCY_PASSIVE, "FLAT", ExitPhase.EV_HOLD, entry_reason)
            self.entry_attr = entry_reason
            self.mfe_bp = 0.0
            if now_ts is not None:
                self.entry_ts = float(now_ts)
            return E2Decision(
                entry_target,
                URGENCY_PASSIVE,
                entry_reason or "ENTRY_A1",
                ExitPhase.EV_HOLD,
                entry_reason,
            )

        # Track MFE while open
        self.mfe_bp = max(self.mfe_bp, float(unrealized_bp))
        if hold_sec is None:
            if now_ts is not None and self.entry_ts > 0:
                hold_sec = max(0.0, float(now_ts) - self.entry_ts)
            else:
                hold_sec = 0.0

        pos_sign = 1 if actual_lots > 0 else -1
        p = 0.0
        lut_ok = False

        # --- X3 TF path (default): no MM LUT / wall ---
        if not self.use_mm_exits:
            explicit_cev = cont_ev_bp is not None
            if not explicit_cev:
                cev, exit_cost, aligned = flow_cont_ev_bp(
                    pos_sign=pos_sign,
                    tip=tip,
                    hold_sec=float(hold_sec),
                    mfe_bp=self.mfe_bp,
                )
            else:
                cev = float(cont_ev_bp)
                exit_cost = EXIT_COST_FLOOR_BP
                aligned = float(tip.get("recent_ofi") or 0.0) * float(pos_sign)

            if unrealized_bp <= self.catastrophic_sl_bp:
                self._advance(ExitPhase.FLATTEN_HARD)
                return E2Decision(
                    0,
                    URGENCY_EMERGENCY,
                    "FLATTEN_HARD_CATASTROPHIC",
                    self.phase,
                    self.entry_attr,
                    p,
                    cev,
                    lut_ok,
                )
            if opposing_overheat:
                self._advance(ExitPhase.FLATTEN_SOFT)
                return E2Decision(
                    0,
                    URGENCY_PASSIVE,
                    "FLATTEN_SOFT_OVERHEAT_CROSS",
                    self.phase,
                    self.entry_attr,
                    p,
                    cev,
                    lut_ok,
                )
            if aligned <= FLOW_SURGE_OPP and not explicit_cev:
                self._advance(ExitPhase.FLATTEN_HARD)
                return E2Decision(
                    0,
                    URGENCY_CROSS,
                    "FLATTEN_HARD_FLOW_SURGE",
                    self.phase,
                    self.entry_attr,
                    p,
                    cev,
                    lut_ok,
                )
            # explicit cont_ev override (e.g. force-flat) or flow/cost decay
            want_soft = (
                (explicit_cev and cev < 0.0)
                or (aligned < FLOW_HOLD_TH and cev <= -exit_cost)
                or (self.phase != ExitPhase.EV_HOLD)
            )
            if want_soft:
                if self.phase == ExitPhase.EV_HOLD:
                    self._advance(ExitPhase.FLATTEN_SOFT)
                if self.phase == ExitPhase.FLATTEN_HARD:
                    return E2Decision(
                        0,
                        URGENCY_CROSS,
                        "FLATTEN_HARD",
                        self.phase,
                        self.entry_attr,
                        p,
                        cev,
                        lut_ok,
                    )
                reason = (
                    "FLATTEN_SOFT_FLOW_DECAY"
                    if aligned < FLOW_HOLD_TH
                    else "FLATTEN_SOFT_CONTEV"
                )
                return E2Decision(
                    0,
                    URGENCY_PASSIVE,
                    reason,
                    self.phase,
                    self.entry_attr,
                    p,
                    cev,
                    lut_ok,
                )
            keep = pos_sign
            return E2Decision(
                keep,
                URGENCY_PASSIVE,
                "EV_HOLD",
                ExitPhase.EV_HOLD,
                self.entry_attr,
                p,
                cev,
                lut_ok,
            )

        # --- MM Lane B path: LUT + wall (domain-matched only) ---
        soft_wall, violent = wall_collapse_for_position(actual_lots, tip)
        if wall_collapsed:
            soft_wall = True
        if violent_wall:
            violent = True

        if p_hardstop is None or cont_ev_bp is None:
            assert self.lut is not None
            ev = self.lut.evaluate(
                hold_sec=float(hold_sec),
                unrealized_bp=float(unrealized_bp),
                mfe_bp=self.mfe_bp,
            )
            p = float(ev.p_hardstop if p_hardstop is None else p_hardstop)
            cev = float(ev.cont_ev_bp if cont_ev_bp is None else cont_ev_bp)
            lut_ok = bool(ev.lut_ok)
        else:
            p = float(p_hardstop)
            cev = float(cont_ev_bp)
            lut_ok = True

        if unrealized_bp <= self.catastrophic_sl_bp:
            self._advance(ExitPhase.FLATTEN_HARD)
            return E2Decision(
                0,
                URGENCY_EMERGENCY,
                "FLATTEN_HARD_CATASTROPHIC",
                self.phase,
                self.entry_attr,
                p,
                cev,
                lut_ok,
            )
        if p >= HARD_P_HARDSTOP or violent:
            self._advance(ExitPhase.FLATTEN_HARD)
            reason = (
                "FLATTEN_HARD_P_HARDSTOP"
                if p >= HARD_P_HARDSTOP
                else "FLATTEN_HARD_WALL_COLLAPSE"
            )
            return E2Decision(
                0,
                URGENCY_CROSS,
                reason,
                self.phase,
                self.entry_attr,
                p,
                cev,
                lut_ok,
            )

        want_soft = (cev < 0.0) or soft_wall
        if want_soft or self.phase != ExitPhase.EV_HOLD:
            if self.phase == ExitPhase.EV_HOLD:
                self._advance(ExitPhase.FLATTEN_SOFT)
            if self.phase == ExitPhase.FLATTEN_HARD:
                return E2Decision(
                    0,
                    URGENCY_CROSS,
                    "FLATTEN_HARD",
                    self.phase,
                    self.entry_attr,
                    p,
                    cev,
                    lut_ok,
                )
            reason = "FLATTEN_SOFT_CONTEV" if cev < 0.0 else "FLATTEN_SOFT_WALL"
            if self.phase != ExitPhase.EV_HOLD and not want_soft:
                reason = "FLATTEN_SOFT"
            return E2Decision(
                0,
                URGENCY_PASSIVE,
                reason,
                self.phase,
                self.entry_attr,
                p,
                cev,
                lut_ok,
            )

        keep = 1 if actual_lots > 0 else -1
        return E2Decision(
            keep,
            URGENCY_PASSIVE,
            "EV_HOLD",
            ExitPhase.EV_HOLD,
            self.entry_attr,
            p,
            cev,
            lut_ok,
        )


# ---------------------------------------------------------------------------
# Single-owner TF lifecycle (edge consume + X3 + R1 export)
# ---------------------------------------------------------------------------


class LifecyclePhase(str, Enum):
    IDLE = "IDLE"
    ENTERING = "ENTERING"
    HOLDING = "HOLDING"
    EXITING = "EXITING"


@dataclass
class TfEdgePulse:
    strategy_id: str
    side: str
    pulse: float
    feature: str


@dataclass
class _OwnedLeg:
    side: str
    entry_ts: float
    entry_mid: float
    phase: LifecyclePhase = LifecyclePhase.HOLDING
    mfe_bp: float = 0.0
    mae_bp: float = 0.0
    exit_reason: str = ""


@dataclass
class TfOwnerResult:
    intents: List[OrderIntentMeta] = field(default_factory=list)
    desired_legs: Dict[str, float] = field(default_factory=dict)
    closed_n: int = 0
    tf_active: bool = False
    regime_state: str = "TF_IDLE"
    edges_consumed: int = 0
    overheat_fires: int = 0


class TfEdgeEmitter:
    """Edge-triggered tip consumer: requires reset-to-zero before re-arm."""

    def __init__(self, strategy_ids: Tuple[str, ...] = TF_M2_STRATEGIES) -> None:
        self.strategy_ids = tuple(strategy_ids)
        self._prev: Dict[str, float] = {sid: 0.0 for sid in self.strategy_ids}
        self._armed: Dict[str, bool] = {sid: True for sid in self.strategy_ids}

    def detect(self, tip: Dict[str, float]) -> List[TfEdgePulse]:
        out: List[TfEdgePulse] = []
        for sid in self.strategy_ids:
            feat = FEATURE_BY_STRATEGY.get(sid, "")
            pulse = float(tip.get(feat) or 0.0)
            prev = self._prev[sid]
            if pulse == 0.0:
                self._armed[sid] = True
            edge = (
                self._armed[sid]
                and prev == 0.0
                and pulse != 0.0
            )
            if edge:
                side = "BUY" if pulse > 0 else "SELL"
                out.append(TfEdgePulse(sid, side, pulse, feat))
                self._armed[sid] = False  # consumed until reset-to-zero
            self._prev[sid] = pulse
        return out

    def peek_level(self, tip: Dict[str, float], sid: str) -> float:
        feat = FEATURE_BY_STRATEGY.get(sid, "")
        return float(tip.get(feat) or 0.0)


class TfSingleOwnerSM:
    """SOLE TF lifecycle owner — X3 exits, edge-token entries, R1 regime export.

    TfTipStateMachine is a thin facade over this owner (edge emit only + step).
    """

    def __init__(self, strategy_ids: Tuple[str, ...] = TF_M2_STRATEGIES) -> None:
        self.strategy_ids = tuple(strategy_ids)
        self.edges = TfEdgeEmitter(self.strategy_ids)
        self.legs: Dict[str, Optional[_OwnedLeg]] = {sid: None for sid in self.strategy_ids}
        self.last_entry_ts: Dict[str, float] = {sid: 0.0 for sid in self.strategy_ids}
        self.last_exit_ts: Dict[str, float] = {sid: 0.0 for sid in self.strategy_ids}
        self.last_exit_kind: Dict[str, str] = {sid: "" for sid in self.strategy_ids}
        self.n_entries = 0
        self.n_exits = 0
        self.n_overheat_fires = 0
        self.n_edges_consumed = 0
        self._e2_by_sid: Dict[str, E2ExitStateMachine] = {
            sid: E2ExitStateMachine(use_mm_exits=False) for sid in self.strategy_ids
        }

    @property
    def tf_active(self) -> bool:
        return any(leg is not None for leg in self.legs.values())

    @property
    def regime_state(self) -> str:
        return "TF_ACTIVE" if self.tf_active else "TF_IDLE"

    def regime(self) -> Dict[str, Any]:
        open_sids = [s for s, leg in self.legs.items() if leg is not None]
        return {
            "tf_active": self.tf_active,
            "regime_state": self.regime_state,
            "open_sids": open_sids,
            "r1_pause_mm": self.tf_active,
        }

    def _pnl_bp(self, side: str, entry: float, mid: float) -> float:
        if entry <= 0 or mid <= 0:
            return 0.0
        if side == "BUY":
            return (mid - entry) / entry * 1e4
        return (entry - mid) / entry * 1e4

    def _close(self, sid: str, now: float, kind: str) -> None:
        self.legs[sid] = None
        self.last_exit_ts[sid] = now
        self.last_exit_kind[sid] = kind
        self.n_exits += 1
        # Disarm until tip resets to 0 (blocks level-triggered re-entry churn)
        self.edges._armed[sid] = False

    def step(
        self,
        tip: Dict[str, float],
        *,
        signal_ts: float,
        mid: float,
        bb: float = 0.0,
        ba: float = 0.0,
    ) -> TfOwnerResult:
        out = TfOwnerResult()
        now = float(signal_ts)
        mid_f = float(mid) if mid and mid > 0 else 0.0
        tip = tip or {}

        # Detect edges first (including OVERHEAT for cross-exit + entry)
        pulses = self.edges.detect(tip)
        oh_edge = next((p for p in pulses if p.strategy_id == "TF_OVERHEAT_STALL_900"), None)
        oh_level = float(tip.get("overheat_stall_rev") or 0.0)
        if oh_edge is not None:
            self.n_overheat_fires += 1
            out.overheat_fires = 1

        # --- Exits on open legs (X3) before new entries ---
        for sid in self.strategy_ids:
            leg = self.legs[sid]
            feat = FEATURE_BY_STRATEGY.get(sid, "")
            if leg is None or mid_f <= 0:
                if leg is None:
                    out.desired_legs[sid] = 0.0
                continue

            unreal = self._pnl_bp(leg.side, leg.entry_mid, mid_f)
            leg.mfe_bp = max(leg.mfe_bp, unreal)
            leg.mae_bp = min(leg.mae_bp, unreal)
            hold = max(0.0, now - leg.entry_ts)
            lots = 1 if leg.side == "BUY" else -1

            opposing_oh = False
            if sid in TREND_SIDS and oh_level != 0.0:
                # OVERHEAT fade opposite to open trend/breakout
                if lots > 0 and oh_level < 0:
                    opposing_oh = True
                elif lots < 0 and oh_level > 0:
                    opposing_oh = True

            e2 = self._e2_by_sid[sid]
            d = e2.step(
                actual_lots=lots,
                entry_target=lots,
                entry_reason=f"HOLD:{sid}",
                unrealized_bp=unreal,
                tip=tip,
                now_ts=now,
                hold_sec=hold,
                opposing_overheat=opposing_oh,
            )
            if d.target == 0:
                if "OVERHEAT" in d.reason:
                    kind = "OVERHEAT_CROSS"
                elif "FLOW_DECAY" in d.reason or "CONTEV" in d.reason:
                    kind = "FLOW_DECAY"
                elif "FLOW_SURGE" in d.reason:
                    kind = "FLOW_SURGE"
                elif "CATASTROPHIC" in d.reason:
                    kind = "CATASTROPHIC"
                else:
                    kind = d.reason
                out.intents.append(
                    OrderIntentMeta(
                        strategy_id=sid,
                        sleeve="TF_M2",
                        side="SELL" if leg.side == "BUY" else "BUY",
                        size_btc=ORDER_SIZE_BTC,
                        limit_price=int(round(ba)) if leg.side == "BUY" and ba > 0 else (
                            int(round(bb)) if bb > 0 else None
                        ),
                        order_style="TAKER_DELTA"
                        if d.phase == ExitPhase.FLATTEN_HARD
                        else "MAKER_POST",
                        repeg_flag=False,
                        urgency=0.9 if d.phase == ExitPhase.FLATTEN_HARD else 0.5,
                        reason=f"EXIT_{kind}",
                        signal_ts=now,
                        feature_tag=feat,
                    )
                )
                self._close(sid, now, kind)
                e2.reset_flat()
                out.closed_n += 1
                out.desired_legs[sid] = 0.0
                continue

            # Still holding
            sign = 1.0 if leg.side == "BUY" else -1.0
            out.desired_legs[sid] = sign * ORDER_SIZE_BTC
            out.intents.append(
                OrderIntentMeta(
                    strategy_id=sid,
                    sleeve="TF_M2",
                    side="SELL" if leg.side == "BUY" else "BUY",
                    size_btc=ORDER_SIZE_BTC,
                    limit_price=int(round(ba)) if leg.side == "BUY" and ba > 0 else (
                        int(round(bb)) if bb > 0 else None
                    ),
                    order_style="HOLD",
                    repeg_flag=False,
                    urgency=0.3,
                    reason="HOLD",
                    signal_ts=now,
                    feature_tag=feat,
                )
            )

        # --- Entries: consume edge tokens only when that sid is flat ---
        for pulse in pulses:
            sid = pulse.strategy_id
            if self.legs[sid] is not None or mid_f <= 0:
                continue
            # Entry veto via microstructure
            entry_t = 1 if pulse.side == "BUY" else -1
            veto = entry_veto_reason(entry_t, tip)
            if veto:
                out.intents.append(
                    OrderIntentMeta(
                        strategy_id=sid,
                        sleeve="TF_M2",
                        side=pulse.side,
                        size_btc=ORDER_SIZE_BTC,
                        limit_price=None,
                        order_style="HOLD",
                        repeg_flag=False,
                        urgency=0.0,
                        reason=veto,
                        signal_ts=now,
                        feature_tag=pulse.feature,
                    )
                )
                continue
            self.legs[sid] = _OwnedLeg(
                side=pulse.side,
                entry_ts=now,
                entry_mid=mid_f,
                phase=LifecyclePhase.HOLDING,
            )
            self.last_entry_ts[sid] = now
            self.n_entries += 1
            self.n_edges_consumed += 1
            out.edges_consumed += 1
            sign = 1.0 if pulse.side == "BUY" else -1.0
            out.desired_legs[sid] = sign * ORDER_SIZE_BTC
            out.intents.append(
                OrderIntentMeta(
                    strategy_id=sid,
                    sleeve="TF_M2",
                    side=pulse.side,
                    size_btc=ORDER_SIZE_BTC,
                    limit_price=int(round(bb if pulse.side == "BUY" else ba))
                    if (bb > 0 and ba > 0)
                    else None,
                    order_style="TAKER_DELTA",
                    repeg_flag=False,
                    urgency=0.5,
                    reason="ENTRY_QUOTE",
                    signal_ts=now,
                    feature_tag=pulse.feature,
                )
            )

        for sid in self.strategy_ids:
            out.desired_legs.setdefault(sid, 0.0)

        out.tf_active = self.tf_active
        out.regime_state = self.regime_state
        return out

    def hold_stats(self) -> Dict[str, Any]:
        open_holds = {}
        for sid, leg in self.legs.items():
            if leg is None:
                open_holds[sid] = None
            else:
                open_holds[sid] = {
                    "side": leg.side,
                    "entry_ts": leg.entry_ts,
                    "entry_mid": leg.entry_mid,
                    "phase": leg.phase.value,
                }
        return {
            "n_entries": self.n_entries,
            "n_exits": self.n_exits,
            "n_overheat_fires": self.n_overheat_fires,
            "n_edges_consumed": self.n_edges_consumed,
            "open": open_holds,
            "last_exit_kind": dict(self.last_exit_kind),
            "regime": self.regime(),
        }
