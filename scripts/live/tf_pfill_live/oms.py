# -*- coding: utf-8 -*-
"""Minimal LIVE OMS: LIMIT post, cancel→confirm→resend, venue 1:1 reconcile.

Lot cap 0.001 BTC. Never auto re-POST on OrderSubmitUnknownError.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol

from scripts.live.tf_pfill_live import PRODUCT, SIZE_BTC

FLAT_EPS = 5e-7
CANCEL_WAIT_S = 5.0
CANCEL_POLL_S = 0.25


class OrderClient(Protocol):
    def send_order(
        self,
        product_code: str = "FX_BTC_JPY",
        side: str = "BUY",
        size: float = 0.001,
        order_type: str = "LIMIT",
        price: Optional[float] = None,
    ) -> Dict[str, Any]: ...

    def cancel_child_order(
        self,
        product_code: str = "FX_BTC_JPY",
        child_order_acceptance_id: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def cancel_all_child_orders(self, product_code: str = "FX_BTC_JPY") -> Dict[str, Any]: ...

    def get_positions(self, product_code: str = "FX_BTC_JPY") -> List[Dict[str, Any]]: ...

    def get_child_orders(
        self,
        product_code: str = "FX_BTC_JPY",
        child_order_state: str = "ACTIVE",
        child_order_acceptance_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]: ...


@dataclass
class WorkingOrder:
    side: str
    price: float
    size: float
    acceptance_id: str
    role: str  # entry | exit
    posted_at: float
    strategy_id: Optional[str] = None


@dataclass
class VenueSnapshot:
    net_btc: float
    avg_entry_px: float
    active_orders: List[Dict[str, Any]]
    ts: float = field(default_factory=time.time)

    @property
    def n_active(self) -> int:
        return len(self.active_orders)

    @property
    def is_flat(self) -> bool:
        return abs(self.net_btc) < FLAT_EPS


def net_from_positions(positions: List[Dict[str, Any]]) -> tuple[float, float]:
    """Return (signed_net_btc, size-weighted avg entry). BUY+, SELL-."""
    if not positions:
        return 0.0, 0.0
    net = 0.0
    notional = 0.0
    abs_sz = 0.0
    for p in positions:
        sz = float(p.get("size") or 0.0)
        px = float(p.get("price") or 0.0)
        side = str(p.get("side") or "").upper()
        signed = sz if side == "BUY" else -sz
        net += signed
        abs_sz += abs(sz)
        notional += px * abs(sz)
    avg = (notional / abs_sz) if abs_sz > 0 else 0.0
    return net, avg


class TfLiveOms:
    """Single-lot LIVE OMS with venue reconcile + exit-only re-peg cancel path."""

    def __init__(
        self,
        client: OrderClient,
        *,
        product: str = PRODUCT,
        size_btc: float = SIZE_BTC,
        wire_armed: bool = False,
        sleep_fn: Callable[[float], None] = time.sleep,
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        if float(size_btc) > SIZE_BTC + 1e-12:
            raise ValueError(f"size_btc {size_btc} exceeds hard cap {SIZE_BTC}")
        self.client = client
        self.product = product
        self.size_btc = float(size_btc)
        self.wire_armed = bool(wire_armed)
        self._sleep = sleep_fn
        self._time = time_fn
        self.working: Optional[WorkingOrder] = None
        self.pending_strategy_id: Optional[str] = None
        self.last_snap: Optional[VenueSnapshot] = None
        self.blocked_posts = 0
        self.n_posts = 0
        self.n_cancels = 0
        self.n_exit_repeg = 0
        self.need_sync = False

    def reconcile(self) -> VenueSnapshot:
        positions = self.client.get_positions(product_code=self.product) or []
        if not isinstance(positions, list):
            positions = []
        orders = self.client.get_child_orders(
            product_code=self.product, child_order_state="ACTIVE"
        ) or []
        if not isinstance(orders, list):
            orders = []
        net, avg = net_from_positions(positions)
        snap = VenueSnapshot(net_btc=net, avg_entry_px=avg, active_orders=list(orders))
        self.last_snap = snap
        # Drop local working if venue no longer lists it
        if self.working is not None:
            ids = {str(o.get("child_order_acceptance_id") or "") for o in orders}
            if self.working.acceptance_id not in ids:
                # filled or canceled externally
                self.working = None
        self.need_sync = False
        return snap

    def post_blocked(self, side: str, *, role: str) -> Optional[str]:
        """1:1 venue guard — refuse anything that risks double order / >1 lot."""
        if not self.wire_armed:
            return "wire_disarmed"
        if self.need_sync:
            return "need_venue_sync"
        snap = self.last_snap or self.reconcile()
        if snap.n_active > 0 or self.working is not None:
            return "active_order_exists"
        side_u = side.upper()
        if role == "entry":
            if not snap.is_flat:
                return "not_flat_for_entry"
            if abs(snap.net_btc) + self.size_btc > self.size_btc + FLAT_EPS:
                return "lot_cap"
        elif role == "exit":
            if snap.is_flat:
                return "flat_no_exit"
            # exit must reduce exposure toward flat
            if side_u == "SELL" and snap.net_btc <= 0:
                return "exit_side_mismatch"
            if side_u == "BUY" and snap.net_btc >= 0:
                return "exit_side_mismatch"
            if abs(snap.net_btc) > self.size_btc + FLAT_EPS:
                return "net_exceeds_lot_cap"
        else:
            return "bad_role"
        if self.size_btc > SIZE_BTC + 1e-12:
            return "size_over_cap"
        return None

    def post_limit(
        self,
        side: str,
        price: float,
        *,
        role: str,
        size: Optional[float] = None,
        strategy_id: Optional[str] = None,
    ) -> Optional[WorkingOrder]:
        side_u = side.upper()
        px = int(round(float(price)))
        sz = float(self.size_btc if size is None else size)
        if sz > SIZE_BTC + 1e-12:
            self.blocked_posts += 1
            return None
        reason = self.post_blocked(side_u, role=role)
        if reason:
            self.blocked_posts += 1
            return None
        if px <= 0:
            self.blocked_posts += 1
            return None
        try:
            res = self.client.send_order(
                product_code=self.product,
                side=side_u,
                size=sz,
                order_type="LIMIT",
                price=px,
            )
        except Exception as exc:
            # Ambiguous or hard fail — mark need_sync; never auto re-POST
            name = type(exc).__name__
            if "OrderSubmitUnknown" in name or "Unknown" in name:
                self.need_sync = True
            self.blocked_posts += 1
            return None
        oid = str((res or {}).get("child_order_acceptance_id") or "")
        if not oid:
            # SIMULATED dry-run path may omit id — synthesize for local tracking when disarmed
            if (res or {}).get("status") == "SIMULATED":
                oid = f"SIM-{side_u}-{int(self._time() * 1000)}"
            else:
                self.need_sync = True
                return None
        # Preserve strategy across exit re-pegs when caller omits it.
        sid = strategy_id
        if sid is None and self.working is not None and self.working.strategy_id:
            sid = self.working.strategy_id
        if sid is None:
            sid = self.pending_strategy_id
        wo = WorkingOrder(
            side=side_u,
            price=float(px),
            size=sz,
            acceptance_id=oid,
            role=role,
            posted_at=self._time(),
            strategy_id=sid,
        )
        self.working = wo
        if role == "entry" and sid:
            self.pending_strategy_id = sid
        self.n_posts += 1
        return wo

    def order_still_active(self, acceptance_id: str) -> bool:
        rows = self.client.get_child_orders(
            product_code=self.product,
            child_order_state="ACTIVE",
            child_order_acceptance_id=acceptance_id,
        ) or []
        if not isinstance(rows, list):
            return False
        for o in rows:
            if str(o.get("child_order_acceptance_id") or "") == acceptance_id:
                return True
        # also scan full ACTIVE list (some mocks ignore filter)
        snap = self.reconcile()
        return any(
            str(o.get("child_order_acceptance_id") or "") == acceptance_id
            for o in snap.active_orders
        )

    def cancel_and_wait_gone(
        self,
        acceptance_id: str,
        *,
        timeout_s: float = CANCEL_WAIT_S,
    ) -> bool:
        """Cancel then poll until order is gone from ACTIVE (or timeout)."""
        if not acceptance_id:
            return True
        try:
            self.client.cancel_child_order(
                product_code=self.product,
                child_order_acceptance_id=acceptance_id,
            )
            self.n_cancels += 1
        except Exception:
            pass
        deadline = self._time() + float(timeout_s)
        while self._time() < deadline:
            if not self.order_still_active(acceptance_id):
                if self.working and self.working.acceptance_id == acceptance_id:
                    self.working = None
                return True
            self._sleep(CANCEL_POLL_S)
        return False

    def cancel_working(self) -> bool:
        if self.working is None:
            return True
        return self.cancel_and_wait_gone(self.working.acceptance_id)

    def repeg_exit_if_price_changed(
        self,
        *,
        exit_side: str,
        new_price: float,
        strategy_id: Optional[str] = None,
    ) -> Optional[WorkingOrder]:
        """exit_only re-peg: cancel → confirm gone → re-send ONLY when price changed."""
        new_px = int(round(float(new_price)))
        wo = self.working
        sid = strategy_id or (wo.strategy_id if wo is not None else None) or self.pending_strategy_id
        if wo is not None and wo.role == "exit" and int(wo.price) == new_px and wo.side == exit_side.upper():
            return wo  # price unchanged — keep resting
        if wo is not None:
            ok = self.cancel_and_wait_gone(wo.acceptance_id)
            if not ok:
                self.need_sync = True
                return None
        posted = self.post_limit(exit_side, new_px, role="exit", strategy_id=sid)
        if posted is not None:
            self.n_exit_repeg += 1
        return posted

    def deep_cross_close(
        self,
        *,
        side: str,
        bb: float,
        ba: float,
        ticks: int = 3,
        size: Optional[float] = None,
        strategy_id: Optional[str] = None,
    ) -> Optional[WorkingOrder]:
        """Emergency flatten via deep-cross LIMIT (never MARKET).

        SELL (close long): price = best_bid - ticks
        BUY  (close short): price = best_ask + ticks
        """
        self.cancel_all()
        snap = self.reconcile()
        if snap.is_flat:
            return None
        side_u = side.upper()
        ticks_i = max(1, int(ticks))
        if side_u == "SELL":
            px = float(bb) - float(ticks_i)
        else:
            px = float(ba) + float(ticks_i)
        if px <= 0:
            return None
        return self.post_limit(
            side_u,
            px,
            role="exit",
            size=size,
            strategy_id=strategy_id,
        )

    def market_close(self, *, side: str, size: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Legacy SL/horizon MARKET flatten (TF_PFILL only).

        TF_BREAKOUT_FLOW_EV LIVE must NEVER call this — use deep_cross_close.
        """
        self.cancel_working()
        snap = self.reconcile()
        if snap.is_flat:
            return {"status": "ALREADY_FLAT"}
        side_u = side.upper()
        sz = float(size if size is not None else min(abs(snap.net_btc), self.size_btc))
        if sz <= 0 or sz > SIZE_BTC + 1e-12:
            return None
        if not self.wire_armed:
            return {"status": "wire_disarmed"}
        try:
            res = self.client.send_order(
                product_code=self.product,
                side=side_u,
                size=sz,
                order_type="MARKET",
                price=None,
            )
            self.n_posts += 1
            return res
        except Exception as exc:
            if "OrderSubmitUnknown" in type(exc).__name__:
                self.need_sync = True
            return None

    def cancel_all(self) -> Dict[str, Any]:
        """SIGTERM/SIGINT path — cancel every child order."""
        try:
            res = self.client.cancel_all_child_orders(product_code=self.product)
        except Exception as exc:
            res = {"status": "ERROR", "error": str(exc)}
        self.working = None
        self.pending_strategy_id = None
        self.n_cancels += 1
        try:
            self.reconcile()
        except Exception:
            pass
        return res if isinstance(res, dict) else {"status": "OK"}
