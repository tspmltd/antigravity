"""GAPCORE-style risk: JST daily PnL persistence, 20 orders/min, 3.0s cooldown."""
from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Deque, Tuple

JST = timezone(timedelta(hours=9))
DEFAULT_STATE = Path(__file__).resolve().parents[1] / "config" / "risk_state.json"


@dataclass
class RiskGuard:
    daily_loss_limit_jpy: float = -1000.0
    max_orders_per_minute: int = 20
    cooldown_ms: int = 3000
    state_path: Path = field(default_factory=lambda: DEFAULT_STATE)
    realized_pnl_jpy: float = 0.0
    day_key: str = ""
    _order_ts_ms: Deque[int] = field(default_factory=deque)
    _last_order_ts_ms: int = 0
    _halted: bool = False
    _halt_reason: str = ""

    def __post_init__(self) -> None:
        self.state_path = Path(self.state_path)
        self._load()

    def jst_day_key(self, ts_ms: int) -> str:
        return datetime.fromtimestamp(ts_ms / 1000.0, tz=JST).strftime("%Y-%m-%d")

    def _load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            d = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.day_key = str(d.get("day_key") or "")
            self.realized_pnl_jpy = float(d.get("realized_pnl_jpy") or 0.0)
            self._halted = bool(d.get("halted") or False)
            self._halt_reason = str(d.get("halt_reason") or "")
        except Exception:
            pass

    def persist(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "day_key": self.day_key,
            "realized_pnl_jpy": self.realized_pnl_jpy,
            "halted": self._halted,
            "halt_reason": self._halt_reason,
            "updated_jst": datetime.now(JST).isoformat(),
        }
        self.state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def roll_day(self, ts_ms: int) -> None:
        key = self.jst_day_key(ts_ms)
        if self.day_key and self.day_key != key:
            self.realized_pnl_jpy = 0.0
            self._halted = False
            self._halt_reason = ""
            self._order_ts_ms.clear()
            self._last_order_ts_ms = 0
        self.day_key = key

    def record_pnl_jpy(self, pnl_jpy: float, ts_ms: int) -> None:
        self.roll_day(ts_ms)
        self.realized_pnl_jpy += float(pnl_jpy)
        if self.realized_pnl_jpy <= self.daily_loss_limit_jpy:
            self._halted = True
            self._halt_reason = (
                f"DAILY_LOSS_CAP realized={self.realized_pnl_jpy:.1f} "
                f"limit={self.daily_loss_limit_jpy:.1f}"
            )
        self.persist()

    def allow_order(self, ts_ms: int) -> Tuple[bool, str]:
        self.roll_day(ts_ms)
        if self._halted:
            return False, self._halt_reason or "HALTED"
        if self._last_order_ts_ms and (ts_ms - self._last_order_ts_ms) < self.cooldown_ms:
            return False, f"COOLDOWN {ts_ms - self._last_order_ts_ms}ms<{self.cooldown_ms}ms"
        while self._order_ts_ms and ts_ms - self._order_ts_ms[0] > 60_000:
            self._order_ts_ms.popleft()
        if len(self._order_ts_ms) >= self.max_orders_per_minute:
            return False, f"RATE_LIMIT orders/min={len(self._order_ts_ms)}"
        return True, "OK"

    def register_order(self, ts_ms: int) -> None:
        self.roll_day(ts_ms)
        self._order_ts_ms.append(ts_ms)
        self._last_order_ts_ms = ts_ms
        self.persist()

    def status(self) -> dict:
        return {
            "halted": self._halted,
            "halt_reason": self._halt_reason,
            "realized_pnl_jpy": self.realized_pnl_jpy,
            "day_key": self.day_key,
            "orders_last_min": len(self._order_ts_ms),
            "max_orders_per_minute": self.max_orders_per_minute,
            "cooldown_ms": self.cooldown_ms,
        }
