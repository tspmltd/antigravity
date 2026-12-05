"""Honest paper maker fills — queue + cancel RTT. WIRE=NO.

Optimistic DRYRUN fills when last touches the quote or the book crosses.
This module only fills after size ahead of us is consumed, or when we are
at the head and the book crosses. A cancelled quote stays fillable for
CANCEL_RTT_SEC (in-flight cancel), then dies.

Does not place venue orders. Does not change LIVE or the FROZEN benchmark.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

CANCEL_RTT_SEC = 0.12
HEAD_EPS = 1e-8
# SIZE=0.001. Head-cross has been 0 behind any real wall. Join only a thin book.
MAX_QUEUE_AHEAD_BTC = 0.01
# Opposing taker this tick. 0.01 BTC = 10 lots; noise prints sit below.
MICRO_VETO_BTC = 0.01


def queue_ahead(levels: List[Dict[str, float]], price: float, side: str) -> float:
    """Size already at or better than our price. We join the back of that queue."""
    side_u = side.upper()
    total = 0.0
    for lvl in levels or []:
        try:
            px = float(lvl.get("price") or 0.0)
            sz = float(lvl.get("size") or 0.0)
        except (TypeError, ValueError):
            continue
        if px <= 0.0 or sz <= 0.0:
            continue
        if side_u == "BUY" and px + 1e-12 >= price:
            total += sz
        elif side_u == "SELL" and px - 1e-12 <= price:
            total += sz
    return total


def queue_join_ok(
    levels: List[Dict[str, float]],
    price: float,
    side: str,
    max_ahead: float = MAX_QUEUE_AHEAD_BTC,
) -> Tuple[bool, float, str]:
    """Refuse the back of a thick queue. Head-cross needs almost nothing ahead."""
    q = queue_ahead(levels, price, side)
    if q > float(max_ahead) + HEAD_EPS:
        return False, q, f"QUEUE_TOO_DEEP ({q:.3f}>{float(max_ahead):.3f})"
    return True, q, f"QUEUE_THIN ({q:.3f})"


def inside_tick_px(side: str, bid: float, ask: float) -> float:
    """One tick inside the touch when the spread has room. Never cross."""
    side_u = (side or "").upper()
    if side_u == "BUY":
        if bid <= 0.0:
            return 0.0
        if ask > 0.0 and ask - bid > 1.0:
            return min(bid + 1.0, ask - 1.0)
        return bid
    if ask <= 0.0:
        return 0.0
    if bid > 0.0 and ask - bid > 1.0:
        return max(ask - 1.0, bid + 1.0)
    return ask


def honest_enter_px(
    side: str,
    bid: float,
    ask: float,
    levels: List[Dict[str, float]],
    preferred: Optional[float] = None,
) -> Tuple[float, bool, str]:
    """ENTER at the empty inside tick when the touch is a wall.

    Try inside first (head), then preferred. Queue cap still applies.
    """
    inside = inside_tick_px(side, bid, ask)
    seen: List[float] = []
    for px in (inside, preferred):
        if px is None or float(px) <= 0.0:
            continue
        px = float(px)
        if any(abs(px - x) <= 1e-9 for x in seen):
            continue
        seen.append(px)
        ok, _q, why = queue_join_ok(levels, px, side)
        if ok:
            if abs(px - inside) <= 1e-9 and ask - bid > 1.0:
                return px, True, "INSIDE_TICK"
            return px, True, why
    return 0.0, False, (
        f"QUEUE_TOO_DEEP (touch+inside >{MAX_QUEUE_AHEAD_BTC:.3f})"
        if seen
        else "NO_PX"
    )


def taker_volumes(execs: List[Dict[str, Any]]) -> Tuple[float, float, float]:
    """Public print taker buy, taker sell, CVD (buy − sell)."""
    buy = 0.0
    sell = 0.0
    for ex in execs or []:
        try:
            sz = float(ex.get("size") or 0.0)
        except (TypeError, ValueError):
            continue
        if sz <= 0.0:
            continue
        side = str(ex.get("side") or "").upper()
        if side == "BUY":
            buy += sz
        elif side == "SELL":
            sell += sz
    return buy, sell, buy - sell


def micro_veto(
    side: str,
    execs: List[Dict[str, Any]],
    min_opp: float = MICRO_VETO_BTC,
) -> Tuple[bool, float, str]:
    """Refuse ENTER when opposite taker flow is already running this tick."""
    buy, sell, cvd = taker_volumes(execs)
    side_u = (side or "").upper()
    if side_u == "BUY" and sell >= float(min_opp) - HEAD_EPS:
        return True, sell, f"MICRO_VETO (sell_taker={sell:.3f} cvd={cvd:+.3f})"
    if side_u == "SELL" and buy >= float(min_opp) - HEAD_EPS:
        return True, buy, f"MICRO_VETO (buy_taker={buy:.3f} cvd={cvd:+.3f})"
    return False, 0.0, ""


def queue_eat_size(side: str, price: float, execs: List[Dict[str, Any]]) -> float:
    total = 0.0
    for ex in execs or []:
        total += print_hits_quote(side, price, ex)
    return total


def prefill_should_pull(
    side: str,
    price: float,
    queue_left: float,
    execs: List[Dict[str, Any]],
) -> Tuple[bool, float, str]:
    """Pull an ENTRY quote the moment prints start eating size ahead of us."""
    eat = queue_eat_size(side, price, execs)
    if eat <= HEAD_EPS:
        return False, 0.0, ""
    q = float(queue_left or 0.0)
    return True, eat, f"PREFILL_PULL (eat={eat:.3f} queue_left={q:.3f})"


def print_hits_quote(side: str, price: float, ex: Dict[str, Any]) -> float:
    """Opposite-side public print size that trades through our maker quote."""
    try:
        px = float(ex.get("price") or 0.0)
        sz = float(ex.get("size") or 0.0)
        ex_side = str(ex.get("side") or "").upper()
    except (TypeError, ValueError):
        return 0.0
    if px <= 0.0 or sz <= 0.0:
        return 0.0
    side_u = side.upper()
    if side_u == "BUY" and ex_side == "SELL" and px <= price + 1e-12:
        return sz
    if side_u == "SELL" and ex_side == "BUY" and px >= price - 1e-12:
        return sz
    return 0.0


def book_crosses(side: str, price: float, best_bid: float, best_ask: float) -> bool:
    side_u = side.upper()
    if side_u == "BUY" and best_ask > 0 and best_ask <= price:
        return True
    if side_u == "SELL" and best_bid > 0 and best_bid >= price:
        return True
    return False


def optimistic_touch(
    side: str,
    price: float,
    public_execs: List[Dict[str, Any]],
    best_bid: float,
    best_ask: float,
) -> Optional[str]:
    """Current DRYRUN rule: book-cross or last-through = fill. No queue."""
    if book_crosses(side, price, best_bid, best_ask):
        return "BOOK_CROSS"
    for ex in public_execs:
        if print_hits_quote(side, price, ex) > 0:
            return "BOARD_TRADE"
    return None


@dataclass
class PaperOrder:
    side: str
    price: float
    size: float
    queue_left: float
    posted_at: float
    cancel_at: Optional[float] = None
    # Remaining own size to eat after queue_ahead is gone (strict depletion).
    own_left: float = 0.0

    def fillable(self, now: float, rtt_sec: float = CANCEL_RTT_SEC) -> bool:
        if self.cancel_at is None:
            return True
        return now <= self.cancel_at + rtt_sec


@dataclass
class HonestPaperBook:
    """One-sided paper quotes with queue and cancel RTT."""

    rtt_sec: float = CANCEL_RTT_SEC
    # When True: after queue ahead is eaten, opposing volume must also cover
    # our own size before QUEUE_TRADE (no touch-print fictive fill).
    strict_own_size: bool = False
    bid: Optional[PaperOrder] = None
    ask: Optional[PaperOrder] = None
    dying: List[PaperOrder] = field(default_factory=list)
    blocked_cross: int = 0
    queue_fills: int = 0
    head_cross_fills: int = 0
    rtt_fills: int = 0

    def _live(self, side: str) -> Optional[PaperOrder]:
        return self.bid if side == "BUY" else self.ask

    def _set_live(self, side: str, order: Optional[PaperOrder]) -> None:
        if side == "BUY":
            self.bid = order
        else:
            self.ask = order

    def request_cancel(self, side: str, now: float) -> None:
        live = self._live(side)
        if live is None:
            return
        if live.cancel_at is None:
            live.cancel_at = now
            self.dying.append(live)
        self._set_live(side, None)

    def kill_side(self, side: str) -> None:
        """Drop live + dying quotes on this side. No RTT fill. Prefill pull."""
        side_u = (side or "").upper()
        live = self._live(side_u)
        if live is not None:
            self._drop(live)
        self.dying = [o for o in self.dying if o.side != side_u]

    def post(
        self,
        side: str,
        price: float,
        size: float,
        levels: List[Dict[str, float]],
        now: float,
    ) -> PaperOrder:
        live = self._live(side)
        if live is not None and abs(live.price - price) <= 1e-9 and live.cancel_at is None:
            return live
        if live is not None:
            self.request_cancel(side, now)
        sz = float(size)
        order = PaperOrder(
            side=side.upper(),
            price=float(price),
            size=sz,
            queue_left=queue_ahead(levels, float(price), side),
            posted_at=now,
            own_left=sz if self.strict_own_size else 0.0,
        )
        self._set_live(side.upper(), order)
        return order

    def sync_quote(
        self,
        has_bid: bool,
        bid_price: float,
        bid_size: float,
        has_ask: bool,
        ask_price: float,
        ask_size: float,
        bids: List[Dict[str, float]],
        asks: List[Dict[str, float]],
        now: float,
    ) -> None:
        if has_bid and bid_price > 0:
            self.post("BUY", bid_price, bid_size, bids, now)
        else:
            self.request_cancel("BUY", now)
        if has_ask and ask_price > 0:
            self.post("SELL", ask_price, ask_size, asks, now)
        else:
            self.request_cancel("SELL", now)
        self.dying = [o for o in self.dying if o.fillable(now, self.rtt_sec)]

    def _active(self, now: float) -> List[PaperOrder]:
        dying = [o for o in self.dying if o.fillable(now, self.rtt_sec)]
        live = [o for o in (self.bid, self.ask) if o is not None and o.fillable(now, self.rtt_sec)]
        return dying + live

    def consume(
        self,
        public_execs: List[Dict[str, Any]],
        best_bid: float,
        best_ask: float,
        now: float,
    ) -> List[Tuple[PaperOrder, str]]:
        """Return filled orders this tick. At most one fill per side."""
        self.dying = [o for o in self.dying if o.fillable(now, self.rtt_sec)]
        filled: List[Tuple[PaperOrder, str]] = []
        used_side = set()
        for order in self._active(now):
            if order.side in used_side:
                continue
            hit = self._try_fill(order, public_execs, best_bid, best_ask)
            if hit is None:
                continue
            used_side.add(order.side)
            if order.cancel_at is not None:
                self.rtt_fills += 1
            filled.append((order, hit))
            self._drop(order)
        return filled

    def _try_fill(
        self,
        order: PaperOrder,
        public_execs: List[Dict[str, Any]],
        best_bid: float,
        best_ask: float,
    ) -> Optional[str]:
        for ex in public_execs:
            take = print_hits_quote(order.side, order.price, ex)
            if take <= 0:
                continue
            if order.queue_left > HEAD_EPS:
                eat = min(order.queue_left, take)
                order.queue_left -= eat
                take -= eat
            if take <= HEAD_EPS:
                continue
            if self.strict_own_size:
                # Ahead gone: still need opposing volume ≥ our lot through px.
                if order.own_left > HEAD_EPS:
                    eat = min(order.own_left, take)
                    order.own_left -= eat
                if order.queue_left <= HEAD_EPS and order.own_left <= HEAD_EPS:
                    self.queue_fills += 1
                    return "QUEUE_TRADE"
                continue
            if order.queue_left <= HEAD_EPS:
                self.queue_fills += 1
                return "QUEUE_TRADE"
        if book_crosses(order.side, order.price, best_bid, best_ask):
            # Strict: book cross alone is not a fill until own size was eaten.
            if self.strict_own_size:
                if order.queue_left <= HEAD_EPS and order.own_left <= HEAD_EPS:
                    self.head_cross_fills += 1
                    return "HEAD_CROSS"
                self.blocked_cross += 1
                return None
            if order.queue_left <= HEAD_EPS:
                self.head_cross_fills += 1
                return "HEAD_CROSS"
            self.blocked_cross += 1
        return None

    def _drop(self, order: PaperOrder) -> None:
        if self.bid is order:
            self.bid = None
        if self.ask is order:
            self.ask = None
        self.dying = [o for o in self.dying if o is not order]
