# -*- coding: utf-8 -*-
"""PortfolioRouter — TF M2 dup-cap/netting + MM sleeve aggregation.

Imports live portfolio_gate for TF decisions (no copy-drift). MM sleeve is
independent; cross-sleeve aggressive netting is OFF by default.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from scripts.live.m2_portfolio_live.portfolio_gate import (
    OpenLeg,
    PortfolioState,
    decide_entry,
)
from scripts.portfolio_runtime import (
    MAX_GROSS_EXPOSURE_BTC,
    MM_STRATEGIES,
    ORDER_SIZE_BTC,
    TF_M2_STRATEGIES,
)
from scripts.portfolio_runtime.contracts import OrderIntentMeta, TargetPositionIntent

JST = timezone(timedelta(hours=9))


# Lane B post-only maker lives in lane_b_maker.PostOnlyMakerRouter —
# inventory never mixes into this Lane A TF target_net_btc path.
from scripts.portfolio_runtime.lane_b_maker import (  # noqa: E402
    LANE_B_STRATEGIES,
    PostOnlyMakerRouter,
)

__all__ = ["PortfolioRouter", "PostOnlyMakerRouter", "LANE_B_STRATEGIES"]


class PortfolioRouter:
    """Aggregate raw brain intents into TargetPositionIntent (Lane A TF).

    ``mm_delta_enabled=False`` (default): legacy MM sleeves are logged/blocked and
    never contribute to ``target_net_btc``. Lane B post-only maker is a separate
    router (``PostOnlyMakerRouter``) and must never net into this target.
    """

    def __init__(self, *, mm_delta_enabled: bool = False) -> None:
        self.state = PortfolioState()
        self.mm_legs: Dict[str, OpenLeg] = {}
        self.mm_delta_enabled = bool(mm_delta_enabled)

    def route(
        self,
        *,
        tip_wall_ms: int,
        tf_desired: Mapping[str, float],
        mm_desired: Mapping[str, float],
        raw_intents: Sequence[OrderIntentMeta],
        ts_jst: Optional[str] = None,
    ) -> TargetPositionIntent:
        actions: List[str] = []
        accepted: List[OrderIntentMeta] = []
        per_strategy: Dict[str, float] = {sid: 0.0 for sid in TF_M2_STRATEGIES}
        per_strategy.update({sid: 0.0 for sid in MM_STRATEGIES})

        # --- TF sleeve via portfolio_gate.decide_entry ---
        # Rebuild theoretical open legs from desired map for admission checks on ENTRY only.
        for intent in raw_intents:
            if intent.sleeve != "TF_M2":
                continue
            if intent.reason.startswith("EXIT_") or intent.reason == "HOLD_EXIT_QUOTE":
                # exits / holds always pass through
                accepted.append(intent)
                actions.append(f"TF:{intent.strategy_id}:{intent.reason}:PASS")
                continue
            if intent.reason != "ENTRY_QUOTE":
                accepted.append(intent)
                actions.append(f"TF:{intent.strategy_id}:{intent.reason}:PASS")
                continue
            decision, reason = decide_entry(
                self.state,
                strategy_id=intent.strategy_id,
                side=intent.side,
                size_btc=intent.size_btc,
            )
            actions.append(f"TF:{intent.strategy_id}:ENTRY:{decision}:{reason}")
            if decision == "ALLOW":
                accepted.append(intent)
                self.state.legs[intent.strategy_id] = OpenLeg(
                    strategy_id=intent.strategy_id,
                    side=intent.side,
                    size_btc=float(intent.size_btc),
                    entry_ts=float(intent.signal_ts),
                    entry_px=float(intent.limit_price or 0.0),
                )
            elif decision == "NET":
                # close opposing leg; do not add new gross
                opp = reason.replace("net_vs_", "")
                if opp in self.state.legs:
                    del self.state.legs[opp]
                accepted.append(
                    OrderIntentMeta(
                        strategy_id=intent.strategy_id,
                        sleeve="TF_M2",
                        side=intent.side,
                        size_btc=intent.size_btc,
                        limit_price=intent.limit_price,
                        order_style="CANCEL",
                        repeg_flag=False,
                        urgency=0.9,
                        reason=f"NETTED:{reason}",
                        signal_ts=intent.signal_ts,
                        feature_tag=intent.feature_tag,
                    )
                )
            else:
                # SKIP — drop entry intent
                pass

        # Sync TF desired legs from brain (authoritative theoretical) after admission.
        for sid in TF_M2_STRATEGIES:
            des = float(tf_desired.get(sid) or 0.0)
            per_strategy[sid] = des
            if abs(des) < 1e-12:
                self.state.legs.pop(sid, None)
            else:
                side = "BUY" if des > 0 else "SELL"
                if sid not in self.state.legs:
                    self.state.legs[sid] = OpenLeg(
                        strategy_id=sid,
                        side=side,
                        size_btc=abs(des),
                        entry_ts=float(tip_wall_ms) / 1000.0,
                        entry_px=0.0,
                    )
                else:
                    self.state.legs[sid].side = side
                    self.state.legs[sid].size_btc = abs(des)

        # --- MM sleeve: blocked from delta/net until Post-Only maker path ---
        for intent in raw_intents:
            if intent.sleeve != "MM_D":
                continue
            if not self.mm_delta_enabled:
                actions.append(
                    f"MM:{intent.strategy_id}:{intent.reason}:BLOCK_DELTA"
                )
                continue
            accepted.append(intent)
            actions.append(f"MM:{intent.strategy_id}:{intent.reason}:PASS")

        for sid in MM_STRATEGIES:
            des = (
                float(mm_desired.get(sid) or 0.0) if self.mm_delta_enabled else 0.0
            )
            per_strategy[sid] = des
            if abs(des) < 1e-12:
                self.mm_legs.pop(sid, None)
            else:
                side = "BUY" if des > 0 else "SELL"
                self.mm_legs[sid] = OpenLeg(
                    strategy_id=sid,
                    side=side,
                    size_btc=abs(des),
                    entry_ts=float(tip_wall_ms) / 1000.0,
                    entry_px=0.0,
                )

        # Target net/gross from TF (+ optional MM). With mm_delta_enabled=False
        # only TF_M2 strategies contribute — prevents MM quote flips crossing.
        target_net = float(sum(per_strategy.values()))
        target_gross = float(sum(abs(v) for v in per_strategy.values()))
        # Soft note if soft gross exceeds research soft cap (hard cap is LIVE shell)
        if target_gross > MAX_GROSS_EXPOSURE_BTC + 1e-12:
            actions.append(f"NOTE:soft_gross={target_gross:.4f}>shell_cap")

        return TargetPositionIntent(
            ts_jst=ts_jst or datetime.now(JST).isoformat(),
            tip_wall_ms=int(tip_wall_ms),
            target_net_btc=target_net,
            target_gross_btc=target_gross,
            per_strategy=per_strategy,
            intents=tuple(accepted),
            router_actions=tuple(actions),
        )
