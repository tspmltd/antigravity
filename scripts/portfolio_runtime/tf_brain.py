# -*- coding: utf-8 -*-
"""TF M2 IntentBrain — StrategyEngine adapter + tip edge facade.

``TfTipStateMachine`` is a thin facade: tip pulses are edge-emitted and the
SOLE lifecycle owner is ``TfSingleOwnerSM`` in ``a1_e2_brain`` (X3 exits + R1).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from scripts.portfolio_runtime import ORDER_SIZE_BTC, TF_M2_STRATEGIES
from scripts.portfolio_runtime.a1_e2_brain import (
    FEATURE_BY_STRATEGY,
    TfOwnerResult,
    TfSingleOwnerSM,
)
from scripts.portfolio_runtime.contracts import OrderIntentMeta
from scripts.portfolio_runtime.features_m2 import compute_m2_features
from scripts.research.tf_dryrun.engine import (
    StrategyEngine,
    find_start_index,
)
from scripts.research.tf_dryrun.strategies import TfStrategySpec, specs_by_id
from scripts.research.tape_feature_lab.loaders import TapeChunk


@dataclass
class TfBrainResult:
    intents: List[OrderIntentMeta] = field(default_factory=list)
    desired_legs: Dict[str, float] = field(default_factory=dict)  # signed size
    closed_n: int = 0
    tf_active: bool = False
    regime_state: str = "TF_IDLE"


class TfTipStateMachine:
    """Facade over ``TfSingleOwnerSM`` (edge emit + X3 lifecycle ownership).

    Kept for Runtime100 / test import stability. Does not own exit policy —
    all hold/exit decisions live in ``a1_e2_brain.TfSingleOwnerSM``.
    """

    def __init__(self, strategy_ids: Tuple[str, ...] = TF_M2_STRATEGIES) -> None:
        specs = specs_by_id()
        self.strategy_ids = tuple(strategy_ids)
        self.specs: Dict[str, TfStrategySpec] = {}
        for sid in self.strategy_ids:
            spec = specs.get(sid)
            if spec is None:
                raise KeyError(f"unknown TF strategy_id={sid}")
            self.specs[sid] = spec
        self.owner = TfSingleOwnerSM(self.strategy_ids)

    # --- delegate state for parity with prior API ---
    @property
    def legs(self) -> Dict[str, Any]:
        return self.owner.legs

    @property
    def cool_until(self) -> Dict[str, float]:
        # Edge re-arm replaces fixed cooldown; expose zeros for compat
        return {sid: 0.0 for sid in self.strategy_ids}

    @property
    def last_entry_ts(self) -> Dict[str, float]:
        return self.owner.last_entry_ts

    @property
    def last_exit_ts(self) -> Dict[str, float]:
        return self.owner.last_exit_ts

    @property
    def last_exit_kind(self) -> Dict[str, str]:
        return self.owner.last_exit_kind

    @property
    def n_entries(self) -> int:
        return self.owner.n_entries

    @property
    def n_exits(self) -> int:
        return self.owner.n_exits

    @property
    def tf_active(self) -> bool:
        return self.owner.tf_active

    @property
    def regime_state(self) -> str:
        return self.owner.regime_state

    def regime(self) -> Dict[str, Any]:
        return self.owner.regime()

    def step(
        self,
        tip: Dict[str, float],
        *,
        signal_ts: float,
        mid: float,
        bb: float = 0.0,
        ba: float = 0.0,
    ) -> TfBrainResult:
        owned: TfOwnerResult = self.owner.step(
            tip, signal_ts=signal_ts, mid=mid, bb=bb, ba=ba
        )
        return TfBrainResult(
            intents=list(owned.intents),
            desired_legs=dict(owned.desired_legs),
            closed_n=int(owned.closed_n),
            tf_active=bool(owned.tf_active),
            regime_state=str(owned.regime_state),
        )

    def hold_stats(self) -> Dict[str, Any]:
        return self.owner.hold_stats()


class TfIntentBrain:
    """Adapter over StrategyEngine for the three M2 strategies (chunk path)."""

    def __init__(self, strategy_ids: Tuple[str, ...] = TF_M2_STRATEGIES) -> None:
        specs = specs_by_id()
        self.strategy_ids = tuple(strategy_ids)
        self.engines: Dict[str, StrategyEngine] = {}
        for sid in self.strategy_ids:
            spec = specs.get(sid)
            if spec is None:
                raise KeyError(f"unknown TF strategy_id={sid}")
            self.engines[sid] = StrategyEngine(spec=spec)

    def step(self, chunk: TapeChunk, feats: Optional[Dict[str, Any]] = None) -> TfBrainResult:
        if chunk is None or chunk.n <= 0:
            return TfBrainResult()
        if feats is None:
            feats = compute_m2_features(chunk)
        out = TfBrainResult()
        tip_i = chunk.n - 1
        tip_ts = float(chunk.wall_ms[tip_i]) / 1000.0
        bb = float(chunk.bb[tip_i])
        ba = float(chunk.ba[tip_i])

        for sid, eng in self.engines.items():
            arr = feats.get(eng.spec.feature)
            if arr is None:
                out.desired_legs[sid] = 0.0
                continue
            start_i = find_start_index(chunk, eng.last_wall_ms)
            closed = eng.process_chunk(chunk, arr, start_i=start_i)
            out.closed_n += len(closed)
            for tr in closed:
                exit_side = "SELL" if tr.side == "BUY" else "BUY"
                out.intents.append(
                    OrderIntentMeta(
                        strategy_id=sid,
                        sleeve="TF_M2",
                        side=exit_side,
                        size_btc=ORDER_SIZE_BTC,
                        limit_price=int(round(tr.exit_px)),
                        order_style="TAKER_CROSS"
                        if "FORCE" in str(tr.exit_kind).upper() or "CROSS" in str(tr.exit_kind).upper()
                        else "MAKER_POST",
                        repeg_flag="repeg" in str(tr.exit_kind).lower(),
                        urgency=0.8,
                        reason=f"EXIT_{tr.exit_kind}",
                        signal_ts=float(tr.exit_ts),
                        feature_tag=eng.spec.feature,
                    )
                )

            if eng.pos is not None:
                sign = 1.0 if eng.pos.side == "BUY" else -1.0
                out.desired_legs[sid] = sign * ORDER_SIZE_BTC
                exit_side = "SELL" if eng.pos.side == "BUY" else "BUY"
                px = int(round(ba if exit_side == "SELL" else bb))
                out.intents.append(
                    OrderIntentMeta(
                        strategy_id=sid,
                        sleeve="TF_M2",
                        side=exit_side,
                        size_btc=ORDER_SIZE_BTC,
                        limit_price=px,
                        order_style="MAKER_REPEG" if eng.exit_pfill_repeg else "MAKER_POST",
                        repeg_flag=bool(eng.exit_pfill_repeg and eng.pos.want_maker_exit),
                        urgency=0.5,
                        reason="HOLD_EXIT_QUOTE",
                        signal_ts=tip_ts,
                        feature_tag=eng.spec.feature,
                    )
                )
            else:
                out.desired_legs[sid] = 0.0
                if eng.last_sig_side in ("BUY", "SELL"):
                    px = int(round(bb if eng.last_sig_side == "BUY" else ba))
                    out.intents.append(
                        OrderIntentMeta(
                            strategy_id=sid,
                            sleeve="TF_M2",
                            side=eng.last_sig_side,
                            size_btc=ORDER_SIZE_BTC,
                            limit_price=px,
                            order_style="MAKER_POST",
                            repeg_flag=False,
                            urgency=0.4,
                            reason="ENTRY_QUOTE",
                            signal_ts=tip_ts,
                            feature_tag=eng.spec.feature,
                        )
                    )
        return out

    def tip_signal_sides(
        self, chunk: TapeChunk, feats: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Optional[str]]:
        """Parity helper: feature sign at tip (same mapping as legacy detect_signals)."""
        if feats is None:
            feats = compute_m2_features(chunk)
        i = chunk.n - 1
        out: Dict[str, Optional[str]] = {}
        for sid, eng in self.engines.items():
            arr = feats.get(eng.spec.feature)
            if arr is None or i >= len(arr):
                out[sid] = None
                continue
            v = float(arr[i])
            if not (v == v):
                out[sid] = None
            elif v > 0:
                out[sid] = "BUY"
            elif v < 0:
                out[sid] = "SELL"
            else:
                out[sid] = None
        return out


__all__ = [
    "FEATURE_BY_STRATEGY",
    "TfBrainResult",
    "TfTipStateMachine",
    "TfIntentBrain",
]
