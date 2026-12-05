# -*- coding: utf-8 -*-
"""Fail-closed kill switch — daily loss / streak / API errors → STOPPED."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from scripts.live.tf_breakout_ev_live import (
    DAILY_LOSS_BP,
    DAILY_LOSS_JPY,
    MAX_API_ERRORS,
    MAX_CONSEC_LOSSES,
)

JST = timezone(timedelta(hours=9))


def jst_day_key(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else datetime.now(JST).timestamp(), JST)
    return dt.strftime("%Y-%m-%d")


@dataclass
class KillSwitchState:
    day_key: str = ""
    day_pnl_jpy: float = 0.0
    day_pnl_bp: float = 0.0
    consec_losses: int = 0
    api_errors: int = 0
    stopped: bool = False
    stop_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "day_key": self.day_key,
            "day_pnl_jpy": self.day_pnl_jpy,
            "day_pnl_bp": self.day_pnl_bp,
            "consec_losses": self.consec_losses,
            "api_errors": self.api_errors,
            "stopped": self.stopped,
            "stop_reason": self.stop_reason,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "KillSwitchState":
        return cls(
            day_key=str(d.get("day_key") or ""),
            day_pnl_jpy=float(d.get("day_pnl_jpy") or 0.0),
            day_pnl_bp=float(d.get("day_pnl_bp") or 0.0),
            consec_losses=int(d.get("consec_losses") or 0),
            api_errors=int(d.get("api_errors") or 0),
            stopped=bool(d.get("stopped") or False),
            stop_reason=str(d.get("stop_reason") or ""),
        )


@dataclass
class KillSwitch:
    path: Path
    state: KillSwitchState = field(default_factory=KillSwitchState)
    daily_loss_jpy: float = DAILY_LOSS_JPY
    daily_loss_bp: float = DAILY_LOSS_BP
    max_consec_losses: int = MAX_CONSEC_LOSSES
    max_api_errors: int = MAX_API_ERRORS

    def __post_init__(self) -> None:
        self.load()
        self.roll_day()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.state = KillSwitchState.from_dict(raw)
        except Exception:
            pass

    def persist(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self.state.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    def roll_day(self, ts: Optional[float] = None) -> None:
        key = jst_day_key(ts)
        if self.state.day_key != key:
            self.state.day_key = key
            self.state.day_pnl_jpy = 0.0
            self.state.day_pnl_bp = 0.0
            # consec_losses / api_errors / stopped persist across day boundary
            self.persist()

    def trip(self, reason: str) -> None:
        self.state.stopped = True
        self.state.stop_reason = reason
        self.persist()

    def record_trade(self, *, pnl_jpy: float, pnl_bp: float, ts: Optional[float] = None) -> Optional[str]:
        self.roll_day(ts)
        if self.state.stopped:
            return self.state.stop_reason or "already_stopped"
        self.state.day_pnl_jpy += float(pnl_jpy)
        self.state.day_pnl_bp += float(pnl_bp)
        if pnl_jpy < 0 or pnl_bp < 0:
            self.state.consec_losses += 1
        else:
            self.state.consec_losses = 0
        reason = self._eval()
        self.persist()
        return reason

    def record_api_error(self) -> Optional[str]:
        if self.state.stopped:
            return self.state.stop_reason or "already_stopped"
        self.state.api_errors += 1
        reason = self._eval()
        self.persist()
        return reason

    def _eval(self) -> Optional[str]:
        if self.state.day_pnl_jpy <= self.daily_loss_jpy:
            self.trip(f"daily_loss_jpy={self.state.day_pnl_jpy:.4f}")
            return self.state.stop_reason
        if self.state.day_pnl_bp <= self.daily_loss_bp:
            self.trip(f"daily_loss_bp={self.state.day_pnl_bp:.4f}")
            return self.state.stop_reason
        if self.state.consec_losses >= self.max_consec_losses:
            self.trip(f"consec_losses={self.state.consec_losses}")
            return self.state.stop_reason
        if self.state.api_errors >= self.max_api_errors:
            self.trip(f"api_errors={self.state.api_errors}")
            return self.state.stop_reason
        return None

    def check(self) -> Optional[str]:
        if self.state.stopped:
            return self.state.stop_reason or "stopped"
        return self._eval()
