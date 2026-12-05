"""FSM: Maker-Offset ENTER (3s stale-pull) → HOLD → Trail/TP15 / Hard SL.

Phase8: no AgingGuard / no 15s blanket cut. Max hold 180–300s.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional


class FSMState(str, Enum):
    FLAT = "FLAT"
    ENTER = "ENTER"  # working maker entry (await fill or 3s pull)
    HOLD = "HOLD"
    FLATTEN_SOFT = "FLATTEN_SOFT"  # trail / TP maker
    FLATTEN_HARD = "FLATTEN_HARD"  # SL / timeout taker


@dataclass
class Position:
    side: str = ""
    size_btc: float = 0.0
    entry_px: float = 0.0
    entry_ts_ms: int = 0
    unrealized_bp: float = 0.0
    exit_px: float = 0.0
    hard_stop_px: float = 0.0
    mfe_bp: float = 0.0
    trail_armed: bool = False
    tp_px: float = 0.0


@dataclass
class EnterWorking:
    side: str = ""
    limit_px: float = 0.0
    size_btc: float = 0.0
    posted_ts_ms: int = 0
    expire_ts_ms: int = 0  # hard pull deadline (posted + 3000ms)


@dataclass
class ExecutionFSM:
    state: FSMState = FSMState.FLAT
    pos: Position = field(default_factory=Position)
    enter: Optional[EnterWorking] = None
    last_event: str = ""
    hard_stop_bp: float = -4.5
    maker_timeout_ms: int = 3000
    tp_bp: float = 15.0
    trail_arm_bp: float = 4.0
    trail_drop_bp: float = 1.5
    max_hold_ms: int = 300_000

    @staticmethod
    def maker_offset_px(side: str, bid: float, ask: float, mid: float, ratio: float = 0.97) -> float:
        """PEG2-B: BUY near best bid slightly inside; SELL near best ask slightly inside."""
        side_u = side.upper()
        r = float(ratio)
        if side_u == "BUY":
            # best_bid + (mid - best_bid) * (1 - ratio)
            return float(bid + (mid - bid) * (1.0 - r))
        return float(ask - (ask - mid) * (1.0 - r))

    def request_enter(
        self,
        side: str,
        limit_px: float,
        size_btc: float,
        ts_ms: int,
        timeout_ms: Optional[int] = None,
    ) -> None:
        if self.state != FSMState.FLAT:
            self.last_event = f"REJECT_ENTER_REQ_{self.state.value}"
            return
        to = int(timeout_ms if timeout_ms is not None else self.maker_timeout_ms)
        self.state = FSMState.ENTER
        self.enter = EnterWorking(
            side=side.upper(),
            limit_px=float(limit_px),
            size_btc=float(size_btc),
            posted_ts_ms=int(ts_ms),
            expire_ts_ms=int(ts_ms) + to,
        )
        self.last_event = "ENTER_REQUESTED_MAKER"

    def should_pull_stale(self, now_ms: int) -> bool:
        """True when ENTER working past 3.0s — must cancel (no stale fill)."""
        if self.state != FSMState.ENTER or self.enter is None:
            return False
        return int(now_ms) >= int(self.enter.expire_ts_ms)

    def pull_enter(self, reason: str = "STALE_3S") -> None:
        if self.state != FSMState.ENTER:
            self.last_event = f"REJECT_PULL_{self.state.value}"
            return
        self.enter = None
        self.state = FSMState.FLAT
        self.last_event = f"ENTER_PULLED:{reason}"

    def on_enter_filled(self, side: str, size_btc: float, px: float, ts_ms: int) -> None:
        if self.state not in (FSMState.FLAT, FSMState.ENTER):
            self.last_event = f"REJECT_ENTER_FROM_{self.state.value}"
            return
        side_u = side.upper()
        if side_u == "BUY":
            hs = px * (1.0 + self.hard_stop_bp / 10000.0)
            tp = px * (1.0 + self.tp_bp / 10000.0)
        else:
            hs = px * (1.0 - self.hard_stop_bp / 10000.0)
            tp = px * (1.0 - self.tp_bp / 10000.0)
        self.state = FSMState.HOLD
        self.enter = None
        self.pos = Position(
            side=side_u,
            size_btc=size_btc,
            entry_px=px,
            entry_ts_ms=ts_ms,
            hard_stop_px=hs,
            tp_px=tp,
            mfe_bp=0.0,
            trail_armed=False,
        )
        self.last_event = "ENTER_FILLED"

    def mark_hold_pnl(self, mid: float) -> None:
        if self.state != FSMState.HOLD or self.pos.entry_px <= 0 or mid <= 0:
            return
        if self.pos.side == "BUY":
            u = (mid / self.pos.entry_px - 1.0) * 10000.0
        else:
            u = (self.pos.entry_px / mid - 1.0) * 10000.0
        self.pos.unrealized_bp = u
        if u > self.pos.mfe_bp:
            self.pos.mfe_bp = u
        if self.pos.mfe_bp >= self.trail_arm_bp:
            self.pos.trail_armed = True

    def set_exit_px(self, px: float) -> None:
        if self.state in (FSMState.HOLD, FSMState.FLATTEN_SOFT) and px > 0:
            self.pos.exit_px = float(px)

    def trail_hit(self) -> bool:
        if not self.pos.trail_armed:
            return False
        return self.pos.unrealized_bp <= (self.pos.mfe_bp - self.trail_drop_bp)

    def tp_hit(self, mid: float) -> bool:
        if self.pos.tp_px <= 0 or mid <= 0:
            return False
        if self.pos.side == "BUY":
            return mid >= self.pos.tp_px
        return mid <= self.pos.tp_px

    def sl_hit(self, mid: float) -> bool:
        if self.pos.hard_stop_px <= 0 or mid <= 0:
            return False
        if self.pos.side == "BUY":
            return mid <= self.pos.hard_stop_px or self.pos.unrealized_bp <= self.hard_stop_bp
        return mid >= self.pos.hard_stop_px or self.pos.unrealized_bp <= self.hard_stop_bp

    def max_hold_hit(self, now_ms: int) -> bool:
        return self.hold_ms(now_ms) >= int(self.max_hold_ms)

    def request_flatten_soft(self, reason: str = "TRAIL_OR_TP") -> None:
        if self.state != FSMState.HOLD:
            self.last_event = f"REJECT_SOFT_{self.state.value}"
            return
        self.state = FSMState.FLATTEN_SOFT
        self.last_event = f"FLATTEN_SOFT:{reason}"

    def request_flatten_hard(self, reason: str = "HARD_STOP") -> None:
        if self.state not in (FSMState.HOLD, FSMState.FLATTEN_SOFT, FSMState.ENTER):
            self.last_event = f"REJECT_HARD_{self.state.value}"
            return
        self.state = FSMState.FLATTEN_HARD
        self.last_event = f"FLATTEN_HARD:{reason}"

    def on_flatten_filled(self) -> Dict[str, Any]:
        snap = {
            "side": self.pos.side,
            "size_btc": self.pos.size_btc,
            "entry_px": self.pos.entry_px,
            "exit_px": self.pos.exit_px,
            "unrealized_bp": self.pos.unrealized_bp,
            "hard_stop_px": self.pos.hard_stop_px,
            "mfe_bp": self.pos.mfe_bp,
            "trail_armed": self.pos.trail_armed,
            "from_state": self.state.value,
        }
        self.state = FSMState.FLAT
        self.pos = Position()
        self.enter = None
        self.last_event = "FLATTEN_FILLED"
        return snap

    def in_position(self) -> bool:
        return self.state == FSMState.HOLD and self.pos.size_btc > 0

    def hold_ms(self, now_ms: int) -> int:
        if not self.in_position() and self.state not in (FSMState.FLATTEN_SOFT, FSMState.FLATTEN_HARD):
            return 0
        if self.pos.entry_ts_ms <= 0:
            return 0
        return max(0, int(now_ms - self.pos.entry_ts_ms))
