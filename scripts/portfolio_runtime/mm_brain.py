# -*- coding: utf-8 -*-
"""MM IntentBrain — wraps Unified decide_strategy without mutating platform state.

Owns local Position / WorkingOrder copies only. Upstream Unified DRYRUN is RO.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from antigravity.quant_pipeline.run_unified_dryrun_platform import (
    Position,
    WorkingOrder,
    decide_strategy,
)
from scripts.portfolio_runtime import MM_STRATEGIES, ORDER_SIZE_BTC
from scripts.portfolio_runtime.contracts import OrderIntentMeta
from scripts.research.tape_feature_lab.loaders import TapeChunk


def metrics_from_chunk(chunk: TapeChunk, lookback: int = 25) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build minimal m/flow dicts from tape tip (no Unified platform mutation)."""
    n = chunk.n
    i0 = max(0, n - lookback)
    buy = float(chunk.print_buy_qty[i0:n].sum()) if n else 0.0
    sell = float(chunk.print_sell_qty[i0:n].sum()) if n else 0.0
    ofi = (buy - sell) / (buy + sell + 1e-9)
    tip = n - 1
    skew = float(chunk.micro_skew_bp[tip]) if n else 0.0
    # wobi proxy: signed micro-skew normalized roughly into [-1, 1]
    wobi = max(-1.0, min(1.0, skew / 5.0))
    m = {
        "wobi": wobi,
        "recent_ofi": ofi,
        "z_score": skew / 2.0,
        "micro_dev_bp": skew,
        "norm_disloc": skew,
    }
    flow = {
        "td_2s": ofi,
        "td_5s": ofi,
        "tr_2s": ofi,
        "tb_2s": max(0.0, -ofi) * 0.01,
        "ta_2s": max(0.0, ofi) * 0.01,
        "tb_200ms": float(chunk.print_buy_qty[tip]) if n else 0.0,
        "ta_200ms": float(chunk.print_sell_qty[tip]) if n else 0.0,
        "cancel_spread": skew,
    }
    return m, flow


@dataclass
class MmBrainResult:
    intents: List[OrderIntentMeta] = field(default_factory=list)
    desired_legs: Dict[str, float] = field(default_factory=dict)
    decisions: Dict[str, Tuple[Optional[str], Optional[float], str]] = field(default_factory=dict)


class MmIntentBrain:
    def __init__(self, strategy_ids: Tuple[str, ...] = MM_STRATEGIES) -> None:
        self.strategy_ids = tuple(strategy_ids)
        self.positions: Dict[str, Optional[Position]] = {s: None for s in self.strategy_ids}
        self.working: Dict[str, Optional[WorkingOrder]] = {s: None for s in self.strategy_ids}
        self._rounds: Dict[str, int] = {s: 0 for s in self.strategy_ids}

    def step(self, chunk: TapeChunk, *, apply_local_fills: bool = True) -> MmBrainResult:
        out = MmBrainResult()
        if chunk is None or chunk.n <= 0:
            for sid in self.strategy_ids:
                out.desired_legs[sid] = 0.0
            return out
        tip = chunk.n - 1
        bb = float(chunk.bb[tip])
        ba = float(chunk.ba[tip])
        mid = float(chunk.mid[tip])
        now = float(chunk.wall_ms[tip]) / 1000.0
        skew = float(chunk.micro_skew_bp[tip])
        bid_d = float(chunk.bid_depth5[tip])
        ask_d = float(chunk.ask_depth5[tip])
        l1 = bid_d / (bid_d + ask_d + 1e-9)
        m, flow = metrics_from_chunk(chunk)

        for sid in self.strategy_ids:
            pos = self.positions.get(sid)
            working = self.working.get(sid)
            side, px, reason = decide_strategy(
                sid,
                pos,
                working,
                m,
                flow,
                bb,
                ba,
                mid,
                now,
                micro_skew_bp=skew,
                l1_ratio=l1,
                freeze_ms=0.0,
            )
            out.decisions[sid] = (side, px, reason)

            if side is None or px is None or reason in ("PULL", "UNKNOWN"):
                if pos is not None:
                    sign = 1.0 if pos.side == "BUY" else -1.0
                    out.desired_legs[sid] = sign * ORDER_SIZE_BTC
                else:
                    out.desired_legs[sid] = 0.0
                    self.working[sid] = None
                continue

            is_exit = pos is not None and (
                reason.startswith("SL")
                or reason.startswith("TP")
                or "MAX_HOLD" in reason
                or "IH_EXIT" in reason
                or "PROT_CAP_EXIT" in reason
                or "PROT_TIMEOUT_EXIT" in reason
                or reason.startswith("SOFT_EXIT")
                or ("CROSS" in reason and "RESTING" not in reason)
            )
            style = "TAKER_CROSS" if "CROSS" in reason or reason.startswith("SL") else "MAKER_POST"
            out.intents.append(
                OrderIntentMeta(
                    strategy_id=sid,
                    sleeve="MM_D",
                    side=side,
                    size_btc=ORDER_SIZE_BTC,
                    limit_price=int(round(float(px))),
                    order_style=style,
                    repeg_flag=False,
                    urgency=0.7 if is_exit else 0.4,
                    reason=reason,
                    signal_ts=now,
                    feature_tag="unified_decide_strategy",
                )
            )

            if apply_local_fills:
                # Theoretical local state only (decision clock). Not venue residual.
                if pos is None and side in ("BUY", "SELL") and "EXIT" not in reason:
                    # quote working; fill when print crosses (simple theoretical)
                    self.working[sid] = WorkingOrder(
                        order_id=f"MM-{sid}-{int(now*1000)}",
                        side=side,
                        price=float(px),
                        size=ORDER_SIZE_BTC,
                        post_time=now,
                        post_mid=mid,
                        tag=reason,
                    )
                    # immediate theoretical touch-fill for shadow brain progress
                    hit = (side == "BUY" and float(chunk.print_sell_qty[tip]) > 0) or (
                        side == "SELL" and float(chunk.print_buy_qty[tip]) > 0
                    )
                    if hit or abs(float(m["recent_ofi"])) > 0.15:
                        self.positions[sid] = Position(
                            side=side,
                            size=ORDER_SIZE_BTC,
                            entry_price=float(px),
                            entry_time=now,
                            entry_tag=reason,
                        )
                        self.working[sid] = None
                        self._rounds[sid] += 1
                elif pos is not None and is_exit:
                    self.positions[sid] = None
                    self.working[sid] = None
                    self._rounds[sid] += 1

            pos2 = self.positions.get(sid)
            if pos2 is not None:
                sign = 1.0 if pos2.side == "BUY" else -1.0
                out.desired_legs[sid] = sign * ORDER_SIZE_BTC
            else:
                out.desired_legs[sid] = 0.0

        return out

    @property
    def virtual_rounds(self) -> int:
        return int(sum(self._rounds.values()))
