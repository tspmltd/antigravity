# -*- coding: utf-8 -*-
"""BitFlyerAdapter — TF taker delta only; InFlightOrderLedger + anti-chatter."""
from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Sequence

from .inflight_ledger import (
    MIN_ORDER_INTERVAL_SEC,
    InFlightOrderLedger,
)
from .live_risk import LiveRiskShell, MAX_GROSS_BTC, UNIT_BTC
from .live_venue import AsyncVenueWorker

# MM sleeves must never reach market/delta execution here
BLOCKED_DELTA_SLEEVES = frozenset({"MM_D", "MM", "MAKER"})
BLOCKED_DELTA_STRATEGIES = frozenset({"MS1x2_PROT_MODEL_D", "VR1_PROT"})


@dataclass
class OrderJob:
    side: str
    size: float
    reason: str
    enqueued_ts: float
    expected_net: float
    client_oid: str


class BitFlyerAdapter:
    """Execute TF net-delta only via background queue.

    ``effective_net_btc = venue_actual + inflight_pending_delta`` so the 100ms
    loop never duplicates while AsyncVenueWorker (2s) lags.
    Anti-chatter: min 5s between orders; max 1 round-trip / 15s.
    """

    def __init__(
        self,
        client: Any,
        venue: AsyncVenueWorker,
        risk: LiveRiskShell,
        *,
        product_code: str = "FX_BTC_JPY",
        on_trade: Optional[Callable[[Dict[str, Any]], None]] = None,
        ledger: Optional[InFlightOrderLedger] = None,
    ) -> None:
        self.client = client
        self.venue = venue
        self.risk = risk
        self.product_code = product_code
        self.on_trade = on_trade
        self.ledger = ledger or InFlightOrderLedger(
            min_order_interval_sec=MIN_ORDER_INTERVAL_SEC
        )
        self._q: queue.Queue = queue.Queue(maxsize=2)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._worker, name="BitFlyerOrderWorker", daemon=True
        )
        self._thread.start()
        self.last_reject: str = ""
        self.orders_sent = 0
        self.orders_rejected = 0
        self.mm_blocked = 0

    def stop(self) -> None:
        self._stop.set()
        try:
            self._q.put_nowait(None)
        except Exception:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def cancel_all(self) -> None:
        try:
            self.client.cancel_all_child_orders(self.product_code)
            self.venue.trigger()
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            self.risk.note_api_error(
                is_429=("429" in msg or "Rate Limit" in msg)
            )

    def effective_net_btc(self) -> float:
        snap = self.venue.snapshot()
        self.ledger.reconcile_venue(snap.actual_net_btc)
        self.risk.refresh_in_flight(
            ledger_pending_count=self.ledger.pending_count()
        )
        return self.ledger.effective_net(snap.actual_net_btc)

    def _sync_actual(self) -> float:
        """Public alias used by runtime100 — returns effective net."""
        return self.effective_net_btc()

    @staticmethod
    def reject_mm_delta(
        *,
        sleeve: str = "",
        strategy_id: str = "",
        intents: Optional[Sequence[Any]] = None,
    ) -> Optional[str]:
        if sleeve in BLOCKED_DELTA_SLEEVES or strategy_id in BLOCKED_DELTA_STRATEGIES:
            return "mm_delta_blocked"
        if intents:
            for it in intents:
                sid = getattr(it, "strategy_id", "") or ""
                sl = getattr(it, "sleeve", "") or ""
                if sl in BLOCKED_DELTA_SLEEVES or sid in BLOCKED_DELTA_STRATEGIES:
                    return "mm_delta_blocked"
        return None

    def reconcile(
        self,
        target_net_btc: float,
        *,
        intents: Optional[Sequence[Any]] = None,
    ) -> Dict[str, Any]:
        """Non-blocking: enqueue at most one unit delta if ledger/risk allow."""
        mm_reason = self.reject_mm_delta(intents=intents)
        if mm_reason:
            self.mm_blocked += 1
            self.orders_rejected += 1
            self.last_reject = mm_reason
            return {
                "target_net_btc": float(target_net_btc),
                "queued": False,
                "reject": mm_reason,
                "effective_net_btc": self.effective_net_btc(),
            }

        snap = self.venue.snapshot()
        self.ledger.reconcile_venue(snap.actual_net_btc)
        # Primary sticky-lock fix: ledger idle ⇒ risk.in_flight must be False.
        self.risk.refresh_in_flight(
            ledger_pending_count=self.ledger.pending_count()
        )
        venue_net = float(snap.actual_net_btc)
        effective = self.ledger.effective_net(venue_net)
        clamped = self.risk.clamp_target_net(target_net_btc, effective)
        delta = clamped - effective
        out: Dict[str, Any] = {
            "target_net_btc": float(target_net_btc),
            "clamped_net_btc": clamped,
            "venue_net_btc": venue_net,
            "effective_net_btc": effective,
            "inflight_pending_delta_btc": self.ledger.snapshot(venue_net).inflight_pending_delta_btc,
            "delta_btc": delta,
            "queued": False,
            "reject": "",
        }
        if abs(delta) < UNIT_BTC * 0.5:
            out["reject"] = "no_delta"
            self.last_reject = out["reject"]
            return out

        side = "BUY" if delta > 0 else "SELL"
        size = UNIT_BTC
        ok_c, reason_c = self.ledger.allow_dispatch(side=side)
        if not ok_c:
            out["reject"] = reason_c
            self.last_reject = reason_c
            self.orders_rejected += 1
            return out

        expected = effective + (size if side == "BUY" else -size)
        projected = abs(expected)
        ok, reason = self.risk.allow_new_order(
            projected_gross=projected,
            ledger_empty=(self.ledger.pending_count() == 0),
        )
        if not ok:
            # risk shell may still use short soft interval — chatter already gated
            out["reject"] = reason
            self.last_reject = reason
            self.orders_rejected += 1
            return out
        if projected > MAX_GROSS_BTC + 1e-12:
            out["reject"] = f"max_gross:{projected}"
            self.last_reject = out["reject"]
            self.orders_rejected += 1
            return out

        rec = self.ledger.record_dispatch(
            side=side, size=size, venue_net_btc=venue_net
        )
        self.risk.set_in_flight(True)
        job = OrderJob(
            side=side,
            size=size,
            reason="tf_net_delta",
            enqueued_ts=time.time(),
            expected_net=rec.expected_net,
            client_oid=rec.client_oid,
        )
        try:
            self._q.put_nowait(job)
            out["queued"] = True
            out["side"] = side
            out["size"] = size
            out["expected_net"] = rec.expected_net
            out["client_oid"] = rec.client_oid
            out["effective_net_btc"] = self.ledger.effective_net(venue_net)
        except queue.Full:
            self.ledger.rollback_last()
            self.risk.set_in_flight(False)
            out["reject"] = "queue_full"
            self.last_reject = out["reject"]
            self.orders_rejected += 1
        return out

    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            if job is None:
                break
            assert isinstance(job, OrderJob)
            try:
                res = self.client.send_order(
                    product_code=self.product_code,
                    side=job.side,
                    size=job.size,
                    order_type="MARKET",
                )
                self.risk.clear_api_errors_on_success()
                self.orders_sent += 1
                trade = {
                    "ts": time.time(),
                    "side": job.side,
                    "size": job.size,
                    "reason": job.reason,
                    "expected_net": job.expected_net,
                    "client_oid": job.client_oid,
                    "result": res,
                }
                if self.on_trade:
                    self.on_trade(trade)
            except Exception as exc:  # noqa: BLE001
                msg = str(exc)
                is_429 = "429" in msg or "Rate Limit" in msg or "Ban" in msg
                self.risk.note_api_error(is_429=is_429)
                self.last_reject = f"send_err:{type(exc).__name__}:{msg}"
                self.ledger.rollback_last()
                self.risk.set_in_flight(False)
            finally:
                self.venue.trigger()
                # Refresh ledger vs venue when poll completes (async)
                snap = self.venue.snapshot()
                self.ledger.reconcile_venue(snap.actual_net_btc)
                # Clear sticky risk.in_flight whenever ledger has no pending.
                self.risk.refresh_in_flight(
                    ledger_pending_count=self.ledger.pending_count()
                )
