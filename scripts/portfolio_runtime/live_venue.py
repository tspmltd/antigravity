# -*- coding: utf-8 -*-
"""AsyncVenueWorker — background bitFlyer private REST cache for 100ms loop."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional


def net_from_positions(rows: List[Dict[str, Any]]) -> float:
    net = 0.0
    for p in rows or []:
        try:
            sz = float(p.get("size") or 0.0)
            side = str(p.get("side") or "").upper()
            if side == "BUY":
                net += sz
            elif side == "SELL":
                net -= sz
        except Exception:
            continue
    return float(net)


@dataclass
class VenueSnapshot:
    ts: float = 0.0
    collateral_jpy: float = 0.0
    open_pl_jpy: float = 0.0
    actual_net_btc: float = 0.0
    open_orders: List[Dict[str, Any]] = field(default_factory=list)
    positions: List[Dict[str, Any]] = field(default_factory=list)
    err: Optional[str] = None
    poll_n: int = 0


class AsyncVenueWorker:
    """Daemon thread polling getcollateral / getpositions / getchildorders.

    Main loop MUST only call ``snapshot()`` / ``trigger()`` — never block on REST.
    """

    def __init__(
        self,
        client: Any = None,
        *,
        enabled: bool = True,
        poll_s: float = 2.0,
        product_code: str = "FX_BTC_JPY",
        on_error: Optional[Callable[[str, bool], None]] = None,
        on_ok: Optional[Callable[[], None]] = None,
    ) -> None:
        self.client = client
        self.enabled = bool(enabled)
        self.poll_s = float(poll_s)
        self.product_code = product_code
        self.on_error = on_error
        self.on_ok = on_ok
        self._lock = threading.Lock()
        self._snap = VenueSnapshot()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        if self.enabled and self.client is not None:
            self.start()

    def start(self) -> None:
        if not self.enabled or self.client is None:
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="AsyncVenueWorker", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        th = self._thread
        if th and th.is_alive():
            th.join(timeout=2.0)

    def trigger(self) -> None:
        """Immediate refresh after order placement / fill."""
        self._wake.set()

    def snapshot(self) -> VenueSnapshot:
        """Non-blocking cache read."""
        with self._lock:
            s = self._snap
            return VenueSnapshot(
                ts=s.ts,
                collateral_jpy=s.collateral_jpy,
                open_pl_jpy=s.open_pl_jpy,
                actual_net_btc=s.actual_net_btc,
                open_orders=list(s.open_orders),
                positions=list(s.positions),
                err=s.err,
                poll_n=s.poll_n,
            )

    def _run(self) -> None:
        while not self._stop.is_set():
            self._poll_once()
            self._wake.wait(timeout=self.poll_s)
            self._wake.clear()

    def _poll_once(self) -> None:
        err: Optional[str] = None
        is_429 = False
        coll_jpy = 0.0
        open_pl = 0.0
        positions: List[Dict[str, Any]] = []
        orders: List[Dict[str, Any]] = []
        try:
            col = self.client.get_collateral() or {}
            coll_jpy = float(col.get("collateral") or 0.0)
            open_pl = float(col.get("open_position_pnl") or 0.0)
            positions = self.client.get_positions(self.product_code) or []
            orders = (
                self.client.get_child_orders(
                    product_code=self.product_code, child_order_state="ACTIVE"
                )
                or []
            )
            if self.on_ok:
                self.on_ok()
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            err = f"{type(exc).__name__}:{msg}"
            is_429 = "429" in msg or "Rate Limit" in msg or "Ban" in msg
            if self.on_error:
                self.on_error(err, is_429)
        net = net_from_positions(positions)
        with self._lock:
            prev_n = self._snap.poll_n
            self._snap = VenueSnapshot(
                ts=time.time(),
                collateral_jpy=coll_jpy if err is None else self._snap.collateral_jpy,
                open_pl_jpy=open_pl if err is None else self._snap.open_pl_jpy,
                actual_net_btc=net if err is None else self._snap.actual_net_btc,
                open_orders=orders if err is None else list(self._snap.open_orders),
                positions=positions if err is None else list(self._snap.positions),
                err=err,
                poll_n=prev_n + 1,
            )
