#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WOBIMM3 policy — BUY-only maker successor of TF2B_WOBI3 LIVE.

Not a revival of two-sided WOBIMM. Shorts stay forbidden.
WIRE=NO. This module does not post, cancel, or read .env.

Law: a working BUY is not a new entry every tick.
plan HOLD (no TF2BP this tick) keeps the quote.
Pull only when the quote is unfavorable.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

SIDE = "BUY_ONLY"
SIZE_BTC = 0.001
MAX_INV_BTC = 0.001

MU_PULL_BP = -0.5
DRIFT_PULL_BP = 0.5
INVERT_WOBI = -0.35
INVERT_OFI = -0.15

SPREAD_MAX_BP = 2.0
FAVORABLE_WOBI = 0.20
FAVORABLE_Z = -0.20
FAVORABLE_MDEV = -0.30
FAVORABLE_DWOBI = -0.02
FAVORABLE_OFI = 0.0  # require strictly greater
DEPLETION_VEL = 0.25
ADOPT_MAX_BP = 5.0

KEEP = "KEEP"
PULL = "PULL"
ENTER = "ENTER"
WAIT = "WAIT"
EXIT = "EXIT"


@dataclass(frozen=True)
class Wobi3Market:
    spread_bp: float = 0.0
    wobi: float = 0.0
    z_score: float = 0.0
    micro_dev_bp: float = 0.0
    d_wobi_dt: float = 0.0
    recent_ofi: float = 0.0
    ask_depletion_vel: float = 0.0


@dataclass(frozen=True)
class Wobi3Quote:
    working_side: Optional[str] = None
    is_long: bool = False
    plan_intent: str = "HOLD"
    plan_reason: str = ""
    mu_1s_bp: Optional[float] = None
    drift_bp: float = 0.0
    wobi: float = 0.0
    recent_ofi: float = 0.0


def entry_gate(m: Wobi3Market, *, skip_spread_gate: bool = False) -> tuple[bool, str]:
    """LIVE-fit buy gate. No p_fill.

    Oct 28–30 LIVE fill pairs (n=147): ofi<=0 and wobi<0.20 were negative EV.
    The only plus slice was wobi>=0.20 and ofi>0 (n=14, EV +1.01bp).
    Depletion without that bid pressure was a fake-breakout loser — not a bypass.

    skip_spread_gate: HONEST maker paper (CSR-662). Spread width is not an EV-loss
    gate for board-imitation; default False preserves LIVE / legacy callers.
    """
    if not skip_spread_gate and m.spread_bp > SPREAD_MAX_BP:
        return False, f"SPREAD_TOO_WIDE ({m.spread_bp:.1f}bp)"
    if m.recent_ofi <= FAVORABLE_OFI:
        return False, f"ADVERSE_FLOW (ofi={m.recent_ofi:+.2f}<=0)"
    if m.wobi < FAVORABLE_WOBI:
        return False, f"ADVERSE_FLOW (wobi={m.wobi:+.2f} < {FAVORABLE_WOBI:+.2f})"
    if m.z_score < FAVORABLE_Z or m.micro_dev_bp < FAVORABLE_MDEV or m.d_wobi_dt < FAVORABLE_DWOBI:
        return False, f"ADVERSE_FLOW (wobi={m.wobi:+.2f} z={m.z_score:+.2f})"
    if m.ask_depletion_vel >= DEPLETION_VEL:
        return True, (
            f"QUEUE_DEPLETION_BREAKOUT (depletion={m.ask_depletion_vel:.2f}/s "
            f"ofi={m.recent_ofi:+.2f})"
        )
    return True, f"WOBI3_FAVORABLE (wobi={m.wobi:+.2f} z={m.z_score:+.2f} ofi={m.recent_ofi:+.2f})"


def clamp_adopt_entry(venue_avg: float, mid: float, max_bp: float = ADOPT_MAX_BP) -> float:
    """Do not book leftover inventory at a stale venue average."""
    avg = float(venue_avg or 0.0)
    mark = float(mid or 0.0)
    if mark <= 0:
        return avg
    if avg <= 0:
        return mark
    if abs(avg / mark - 1.0) * 1e4 > float(max_bp):
        return mark
    return avg


def pressure_flip(unrealized_bp: float, wobi: float, recent_ofi: float) -> bool:
    """Long into vanished bid pressure with no cushion — flatten."""
    return unrealized_bp <= 0.0 and wobi <= 0.0 and recent_ofi <= 0.0


def _confirmed_unfavorable(q: Wobi3Quote) -> Optional[str]:
    if q.mu_1s_bp is not None and q.mu_1s_bp <= MU_PULL_BP:
        return "edge_mu"
    if q.drift_bp > DRIFT_PULL_BP:
        return "edge_drift"
    if q.wobi < INVERT_WOBI and q.recent_ofi < INVERT_OFI:
        return "edge_invert"
    return None


def decide(q: Wobi3Quote) -> tuple[str, str]:
    """One tick of WOBIMM3.

    Returns (action, reason).
    action is KEEP / PULL / ENTER / WAIT / EXIT.
    """
    side = (q.working_side or "").upper()
    if side == "SELL" and not q.is_long:
        return PULL, "cover_only"
    if q.is_long:
        intent = (q.plan_intent or "").upper()
        if intent == "EXIT":
            return EXIT, q.plan_reason or "plan_exit"
        return KEEP, "in_position"
    if side == "BUY":
        why = _confirmed_unfavorable(q)
        if why:
            return PULL, why
        return KEEP, "working_quote"
    intent = (q.plan_intent or "").upper()
    if intent == "ENTER":
        return ENTER, q.plan_reason or "plan_enter"
    return WAIT, q.plan_reason or "no_entry"
