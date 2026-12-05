# -*- coding: utf-8 -*-
"""Bidirectional UDS client for TF_RUNTIME100 ↔ gapcore paper/live bridge.

Private API keys must NEVER be loaded in this process.
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

STRATEGY_ID = "TF_RUNTIME100"
DEFAULT_UDS = "/tmp/gapcore_tf_runtime100.sock"
DEFAULT_TTL_MS = 3000

LANE_TF = "TF_DIRECTIONAL"
URGENCY_PASSIVE = "PASSIVE_BBO"
URGENCY_CROSS = "CROSS_LIMIT"
URGENCY_EMERGENCY = "EMERGENCY_MARKET"


_PRIVATE_API_ENV = (
    "BITFLYER_API_KEY",
    "BITFLYER_API_SECRET",
    "BF_API_KEY",
    "BF_API_SECRET",
    "BITFLYER_ACCESS_KEY",
    "BITFLYER_ACCESS_SECRET",
)


def scrub_private_api_env() -> list:
    """Remove Private API credentials from process env (Split-Brain lock).

    Importing ``antigravity`` package may load dotenv into os.environ; Warm Path
    must scrub before any UDS session so credentials cannot reach venue clients.
    """
    removed = []
    for k in _PRIVATE_API_ENV:
        if k in os.environ:
            removed.append(k)
            os.environ.pop(k, None)
    return removed


def _assert_no_private_api(*, scrub: bool = True) -> None:
    """Refuse bitFlyer Private API credentials in the Python brain process."""
    if scrub:
        scrub_private_api_env()
    leaked = [k for k in _PRIVATE_API_ENV if os.environ.get(k)]
    if leaked:
        raise RuntimeError(f"Private API env forbidden in Warm Path: {leaked}")


@dataclass
class StateSnapshot:
    target: int = 0
    actual: int = 0
    pending: int = 0
    required: int = 0
    avg_entry_px: float = 0.0
    oldest_fill_age_s: float = 0.0
    realized_day_pnl_jpy: float = 0.0
    open_pl_jpy: float = 0.0
    halted: bool = False
    halt_reason: str = ""
    daily_limit_jpy: float = 500.0
    urgency: str = ""
    lane: str = ""
    ts_ms: int = 0
    ok: bool = True
    rejected: bool = False
    reject_reason: str = ""
    would_submit_lots: int = 0
    raw: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "StateSnapshot":
        return cls(
            target=int(d.get("target") or 0),
            actual=int(d.get("actual") or 0),
            pending=int(d.get("pending") or 0),
            required=int(d.get("required") or 0),
            avg_entry_px=float(d.get("avg_entry_px") or 0.0),
            oldest_fill_age_s=float(d.get("oldest_fill_age_s") or 0.0),
            realized_day_pnl_jpy=float(d.get("realized_day_pnl_jpy") or 0.0),
            open_pl_jpy=float(d.get("open_pl_jpy") or 0.0),
            halted=bool(d.get("halted")),
            halt_reason=str(d.get("halt_reason") or ""),
            daily_limit_jpy=float(d.get("daily_limit_jpy") or 500.0),
            urgency=str(d.get("urgency") or ""),
            lane=str(d.get("lane") or ""),
            ts_ms=int(d.get("ts_ms") or 0),
            ok=bool(d.get("ok", True)),
            rejected=bool(d.get("rejected")),
            reject_reason=str(d.get("reject_reason") or ""),
            would_submit_lots=int(d.get("would_submit_lots") or 0),
            raw=dict(d),
        )


class GapcoreUdsClient:
    """Long-lived NDJSON stream: send intents, receive StateSnapshots.

    Only the reader thread receives; senders wait on a condition.
    """

    def __init__(
        self,
        uds_path: str = DEFAULT_UDS,
        *,
        ttl_ms: int = DEFAULT_TTL_MS,
        on_snapshot: Optional[Callable[[StateSnapshot], None]] = None,
        assert_no_keys: bool = True,
    ) -> None:
        if assert_no_keys:
            _assert_no_private_api()
        self.uds_path = uds_path
        self.ttl_ms = int(ttl_ms)
        self.on_snapshot = on_snapshot
        self._sock: Optional[socket.socket] = None
        self._wlock = threading.Lock()
        self._cond = threading.Condition()
        self._rev = 0
        self._last = StateSnapshot()
        self._seq = 0
        self._reader: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._buf = b""

    @property
    def last(self) -> StateSnapshot:
        return self._last

    def connect(self, timeout: float = 2.0) -> StateSnapshot:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(self.uds_path)
        sock.settimeout(None)
        self._sock = sock
        self._stop.clear()
        self._reader = threading.Thread(
            target=self._read_loop, name="gapcore-uds-rx", daemon=True
        )
        self._reader.start()
        # Wait for initial snapshot
        return self.wait_until(lambda s: s.ts_ms > 0 or s.ok, timeout=timeout)

    def close(self) -> None:
        self._stop.set()
        with self._wlock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except Exception:
                    pass
                self._sock = None
        with self._cond:
            self._cond.notify_all()
        if self._reader and self._reader.is_alive():
            self._reader.join(timeout=1.0)

    def wait_until(
        self, pred: Callable[[StateSnapshot], bool], timeout: float = 2.0
    ) -> StateSnapshot:
        deadline = time.time() + timeout
        with self._cond:
            while True:
                if pred(self._last):
                    return self._last
                remaining = deadline - time.time()
                if remaining <= 0:
                    return self._last
                self._cond.wait(timeout=remaining)

    def send_intent(
        self,
        target: int,
        *,
        reason: str = "",
        urgency: str = URGENCY_PASSIVE,
        lane: str = LANE_TF,
        limit_price_ticks: int = 0,
        ttl_ms: Optional[int] = None,
    ) -> StateSnapshot:
        if target not in (-1, 0, 1):
            raise ValueError(f"A1 target must be -1|0|+1, got {target}")
        self._rev += 1
        before = self._seq
        msg = {
            "type": "intent",
            "strategy_id": STRATEGY_ID,
            "target": int(target),
            "reason": reason,
            "limit_price_ticks": int(limit_price_ticks),
            "ts_ms": int(time.time() * 1000),
            "lane": lane,
            "urgency": urgency,
            "ttl_ms": int(ttl_ms if ttl_ms is not None else self.ttl_ms),
            "client_rev": self._rev,
        }
        self._send_raw(msg)
        return self.wait_until(lambda s: self._seq > before, timeout=2.0)

    def heartbeat(self) -> StateSnapshot:
        before = self._seq
        msg = {
            "type": "heartbeat",
            "strategy_id": STRATEGY_ID,
            "target": 0,
            "reason": "HB",
            "ts_ms": int(time.time() * 1000),
            "ttl_ms": self.ttl_ms,
            "lane": LANE_TF,
        }
        self._send_raw(msg)
        return self.wait_until(lambda s: self._seq > before, timeout=2.0)

    def _send_raw(self, msg: Dict[str, Any]) -> None:
        raw = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self._wlock:
            if self._sock is None:
                raise RuntimeError("not connected")
            self._sock.sendall(raw)

    def _publish(self, snap: StateSnapshot) -> None:
        with self._cond:
            self._last = snap
            self._seq += 1
            self._cond.notify_all()
        if self.on_snapshot:
            try:
                self.on_snapshot(snap)
            except Exception:
                pass

    def _read_loop(self) -> None:
        assert self._sock is not None
        sock = self._sock
        while not self._stop.is_set():
            try:
                chunk = sock.recv(4096)
            except Exception:
                break
            if not chunk:
                break
            self._buf += chunk
            while b"\n" in self._buf:
                line, self._buf = self._buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line.decode("utf-8"))
                except Exception:
                    continue
                self._publish(StateSnapshot.from_dict(d))
