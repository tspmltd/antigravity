# -*- coding: utf-8 -*-
"""EV decision engine for TF_BREAKOUT_FLOW_EV_900 LIVE (never MARKET)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from scripts.live.tf_breakout_ev_live import (
    COOLDOWN_S,
    CROSS_TICKS,
    FLAT_EPS,
    HORIZON_S,
    P_HARDSTOP,
    QUOTE_HOLD_S,
    SIZE_BTC,
    SL_BP,
    STAG_HOLD_S,
    STAG_MFE_BP,
    STRATEGY_ID,
    SURGE_BTC,
    SURGE_MOM_BP,
    SURGE_UNREAL_BP,
    TP_BP,
)
from scripts.live.tf_breakout_ev_live.oid_ledger import ClaimedOidLedger
from scripts.live.tf_pfill_live.oms import TfLiveOms, WorkingOrder
from scripts.research.tape_feature_lab.loaders import TapeChunk


def pnl_bp(side: str, entry: float, mark: float) -> float:
    if entry <= 0:
        return 0.0
    if side == "BUY":
        return (mark - entry) / entry * 1e4
    return (entry - mark) / entry * 1e4


def mid_mom_1s(mids: np.ndarray, i: int) -> float:
    if i <= 0 or i >= len(mids):
        return 0.0
    a = float(mids[i - 1])
    b = float(mids[i])
    if a <= 0 or b <= 0:
        return 0.0
    return (b - a) / a * 1e4


def deep_cross_px(side_exit: str, bb: float, ba: float, ticks: int = CROSS_TICKS) -> float:
    t = max(1, int(ticks))
    if side_exit.upper() == "SELL":
        return float(bb) - float(t)
    return float(ba) + float(t)


def passive_exit_px(side_pos: str, bb: float, ba: float) -> Tuple[str, float]:
    """Close long → SELL at best_ask; close short → BUY at best_bid."""
    if side_pos.upper() == "BUY":
        return "SELL", float(ba)
    return "BUY", float(bb)


@dataclass
class EvPos:
    side: str
    entry_px: float
    entry_t: float
    entry_oid: str = ""
    mfe_bp: float = 0.0
    mae_bp: float = 0.0
    want_passive_exit: bool = False
    stagnation_exit: bool = False
    exit_reason: str = ""


@dataclass
class EvDecision:
    action: str  # HOLD | ENTRY | CANCEL_ENTRY | PASSIVE_EXIT | DEEP_CROSS | NONE
    side: str = ""
    price: float = 0.0
    reason: str = ""
    role: str = ""


@dataclass
class TfBreakoutEvEngine:
    oms: TfLiveOms
    oid_ledger: ClaimedOidLedger
    strategy_id: str = STRATEGY_ID
    pos: Optional[EvPos] = None
    last_sig_side: Optional[str] = None
    last_sig_t: float = -1e18
    cool_until: float = 0.0
    events: List[Dict[str, Any]] = field(default_factory=list)
    closed_trades: List[Dict[str, Any]] = field(default_factory=list)
    market_orders: int = 0  # must stay 0
    n_api_errors: int = 0
    last_p_hardstop: float = 0.0
    last_contev: float = 0.0

    def _ev(self, **kwargs: Any) -> None:
        self.events.append(dict(kwargs))

    def sync_venue_truth(self) -> Dict[str, Any]:
        """Venue positions overwrite local state on divergence."""
        snap = self.oms.reconcile()
        net = float(snap.net_btc)
        avg = float(snap.avg_entry_px)
        flat = abs(net) < FLAT_EPS
        if flat:
            if self.pos is not None:
                self._ev(kind="VENUE_FLAT_SYNC", prev_side=self.pos.side)
                self.pos = None
            return {"net": net, "avg": avg, "flat": True, "n_active": snap.n_active}
        # adopt / overwrite from venue
        side = "BUY" if net > 0 else "SELL"
        if self.pos is None:
            self.pos = EvPos(side=side, entry_px=avg or 0.0, entry_t=self.oms._time())
            self._ev(kind="VENUE_ADOPT", side=side, entry_px=avg, net=net)
        else:
            if self.pos.side != side or abs(self.pos.entry_px - avg) > 1.0:
                self.pos.side = side
                if avg > 0:
                    self.pos.entry_px = avg
                self._ev(kind="VENUE_OVERWRITE", side=side, entry_px=avg, net=net)
        return {"net": net, "avg": avg, "flat": False, "n_active": snap.n_active}

    def claim_fill_oid(self, oid: str) -> bool:
        """True if new fill accepted; False if duplicate late-fill blocked."""
        if not oid:
            return False
        ok = self.oid_ledger.claim(oid)
        if not ok:
            self._ev(kind="OID_DUP_BLOCKED", oid=oid)
        return ok

    def observe_working_fill(self) -> Optional[str]:
        """Detect working order fill via venue; claim OID; update pos."""
        wo = self.oms.working
        if wo is None:
            return None
        oid = wo.acceptance_id
        if self.oms.order_still_active(oid):
            return None
        # gone from ACTIVE — treat as fill or cancel; reconcile decides
        self.oms.working = None
        snap = self.oms.reconcile()
        if abs(snap.net_btc) < FLAT_EPS:
            # canceled empty
            return "canceled"
        if not self.claim_fill_oid(oid):
            return "dup_blocked"
        # get VWAP if available
        entry_px = snap.avg_entry_px
        try:
            vwap = self.oms.client.get_execution_price_by_acceptance_id(  # type: ignore[attr-defined]
                product_code=self.oms.product,
                acceptance_id=oid,
            )
            if vwap and float(vwap) > 0:
                entry_px = float(vwap)
        except Exception:
            pass
        if wo.role == "entry" and self.pos is None:
            self.pos = EvPos(
                side=wo.side,
                entry_px=entry_px,
                entry_t=self.oms._time(),
                entry_oid=oid,
            )
            self._ev(kind="ENTRY_FILL", oid=oid, side=wo.side, px=entry_px)
            try:
                from scripts.live.tf_pfill_live import discord_notify as _discord

                _discord.notify_entry(
                    strategy_id=self.strategy_id,
                    side=wo.side,
                    entry_px=float(entry_px),
                    collateral_jpy=None,
                )
            except Exception:
                pass
            return "entry_fill"
        if wo.role == "exit" and self.pos is not None:
            return self._close_local(
                exit_px=entry_px if entry_px > 0 else snap.avg_entry_px,
                exit_kind=self.pos.exit_reason or "EXIT_FILL",
                oid=oid,
            )
        return "synced"

    def _close_local(self, *, exit_px: float, exit_kind: str, oid: str = "") -> str:
        assert self.pos is not None
        bp = pnl_bp(self.pos.side, self.pos.entry_px, exit_px)
        tr = {
            "strategy_id": self.strategy_id,
            "side": self.pos.side,
            "entry_px": self.pos.entry_px,
            "exit_px": exit_px,
            "pnl_bp": bp,
            "exit_kind": exit_kind,
            "entry_t": self.pos.entry_t,
            "exit_t": self.oms._time(),
            "oid": oid,
            "mfe_bp": self.pos.mfe_bp,
            "mae_bp": self.pos.mae_bp,
        }
        self.closed_trades.append(tr)
        self._ev(kind="CLOSE", **tr)
        try:
            from scripts.live.tf_pfill_live import discord_notify as _discord

            _discord.notify_exit(
                strategy_id=self.strategy_id,
                side=str(tr["side"]),
                entry_px=float(tr["entry_px"]),
                exit_px=float(tr["exit_px"]),
                pnl_bp=float(tr["pnl_bp"]),
                exit_kind=str(tr.get("exit_kind") or exit_kind),
                exit_repeg=0,
                collateral_jpy=None,
            )
        except Exception:
            pass
        self.pos = None
        self.cool_until = self.oms._time() + COOLDOWN_S
        self.last_sig_side = None
        return "exit_fill"

    def decide(
        self,
        *,
        now: float,
        bb: float,
        ba: float,
        mid: float,
        feat: float,
        buy_print: float,
        sell_print: float,
        mom_1s: float,
        p_hardstop: float = 0.0,
        contev: float = 0.0,
    ) -> EvDecision:
        self.last_p_hardstop = float(p_hardstop)
        self.last_contev = float(contev)

        if self.pos is not None:
            unreal = pnl_bp(self.pos.side, self.pos.entry_px, mid)
            self.pos.mfe_bp = max(self.pos.mfe_bp, unreal)
            self.pos.mae_bp = min(self.pos.mae_bp, unreal)
            elapsed = now - self.pos.entry_t
            exit_side, pass_px = passive_exit_px(self.pos.side, bb, ba)
            cross_px = deep_cross_px(exit_side, bb, ba, CROSS_TICKS)

            # ① hard SL or surge / p_hardstop
            adv_print = sell_print if self.pos.side == "BUY" else buy_print
            is_adverse_mom = (
                (mom_1s <= -SURGE_MOM_BP)
                if self.pos.side == "BUY"
                else (mom_1s >= SURGE_MOM_BP)
            )
            surge = (adv_print >= SURGE_BTC and is_adverse_mom) or unreal <= SURGE_UNREAL_BP
            if unreal <= SL_BP:
                self.pos.exit_reason = "SL_DEEP_CROSS"
                return EvDecision("DEEP_CROSS", exit_side, cross_px, "SL_DEEP_CROSS", "exit")
            if surge or p_hardstop >= P_HARDSTOP:
                reason = "P_HARDSTOP_CROSS" if p_hardstop >= P_HARDSTOP else "EV_SURGE_CROSS"
                self.pos.exit_reason = reason
                return EvDecision("DEEP_CROSS", exit_side, cross_px, reason, "exit")

            # ② stagnation → passive LIMIT; ContEV<0 only after hold>=10s (IH-aligned)
            stag = (
                elapsed >= STAG_HOLD_S
                and self.pos.mfe_bp < STAG_MFE_BP
                and unreal < 0.0
            )
            contev_soft = elapsed >= 10.0 and contev < 0.0
            if stag or contev_soft:
                self.pos.want_passive_exit = True
                self.pos.stagnation_exit = bool(stag)
                self.pos.exit_reason = "STAG_PASSIVE" if stag else "CONTEV_PASSIVE"
                return EvDecision(
                    "PASSIVE_EXIT", exit_side, pass_px, self.pos.exit_reason, "exit"
                )

            # ③ TP / horizon
            if unreal >= TP_BP:
                self.pos.want_passive_exit = True
                self.pos.exit_reason = "TP_PASSIVE"
                return EvDecision("PASSIVE_EXIT", exit_side, pass_px, "TP_PASSIVE", "exit")
            if elapsed >= HORIZON_S:
                self.pos.exit_reason = "HORIZON_DEEP_CROSS"
                return EvDecision(
                    "DEEP_CROSS", exit_side, cross_px, "HORIZON_DEEP_CROSS", "exit"
                )

            if self.pos.want_passive_exit:
                return EvDecision(
                    "PASSIVE_EXIT",
                    exit_side,
                    pass_px,
                    self.pos.exit_reason or "PASSIVE",
                    "exit",
                )
            return EvDecision("HOLD", reason="in_position")

        # flat — entry path: 60s fixed quote hold; no mid-hold flow-reverse cancel
        allow = now >= self.cool_until
        if feat > 0:
            self.last_sig_side = "BUY"
            self.last_sig_t = now
        elif feat < 0:
            self.last_sig_side = "SELL"
            self.last_sig_t = now

        hold_alive = (
            self.last_sig_side is not None
            and (now - self.last_sig_t) <= QUOTE_HOLD_S
        )
        if not allow or not hold_alive or self.last_sig_side is None:
            if self.oms.working is not None and self.oms.working.role == "entry":
                # pull only after 60s expiry (priority cancel frame)
                if not hold_alive:
                    return EvDecision(
                        "CANCEL_ENTRY",
                        reason="QUOTE_HOLD_EXPIRED",
                        role="entry",
                    )
            return EvDecision("NONE", reason="no_signal" if allow else "cooldown")

        side = self.last_sig_side
        px = float(bb) if side == "BUY" else float(ba)
        return EvDecision("ENTRY", side, px, "BREAKOUT_FLOW", "entry")

    def apply_decision(self, dec: EvDecision) -> Optional[WorkingOrder]:
        if dec.action == "NONE" or dec.action == "HOLD":
            return None
        if dec.action == "CANCEL_ENTRY":
            self.oms.cancel_working()
            self.last_sig_side = None
            self._ev(kind="CANCEL_ENTRY", reason=dec.reason)
            return None
        if dec.action == "ENTRY":
            if self.oms.working is not None and self.oms.working.role == "entry":
                # keep resting — no mid-hold cancel / pull
                return self.oms.working
            return self.oms.post_limit(
                dec.side, dec.price, role="entry", strategy_id=self.strategy_id
            )
        if dec.action == "PASSIVE_EXIT":
            return self.oms.repeg_exit_if_price_changed(
                exit_side=dec.side,
                new_price=dec.price,
                strategy_id=self.strategy_id,
            )
        if dec.action == "DEEP_CROSS":
            # cancel any TP first then deep-cross LIMIT
            bb = dec.price if dec.side == "SELL" else dec.price  # placeholder
            # prefer oms.deep_cross_close with book; caller should pass via reason path
            # Here we cancel + post deep cross at dec.price directly
            self.oms.cancel_all()
            return self.oms.post_limit(
                dec.side, dec.price, role="exit", strategy_id=self.strategy_id
            )
        return None

    def apply_decision_with_book(
        self, dec: EvDecision, *, bb: float, ba: float
    ) -> Optional[WorkingOrder]:
        if dec.action == "DEEP_CROSS":
            self._ev(kind="DEEP_CROSS", side=dec.side, reason=dec.reason, px=dec.price)
            return self.oms.deep_cross_close(
                side=dec.side,
                bb=bb,
                ba=ba,
                ticks=CROSS_TICKS,
                strategy_id=self.strategy_id,
            )
        return self.apply_decision(dec)

    def step_from_chunk(
        self,
        chunk: TapeChunk,
        feature: np.ndarray,
        *,
        p_hardstop: float = 0.0,
        contev: float = 0.0,
    ) -> List[Dict[str, Any]]:
        self.events = []
        self.sync_venue_truth()
        self.observe_working_fill()

        n = int(chunk.n)
        if n < 2:
            return self.events
        i = n - 1
        bb = float(chunk.bb[i]) if float(chunk.bb[i]) > 0 else float(chunk.mid[i])
        ba = float(chunk.ba[i]) if float(chunk.ba[i]) > 0 else float(chunk.mid[i])
        mid = float(chunk.mid[i])
        # wall clock for live quote-hold / horizon
        now = self.oms._time()
        feat = float(feature[i]) if np.isfinite(feature[i]) else 0.0
        buy_print = float(chunk.print_buy_qty[i])
        sell_print = float(chunk.print_sell_qty[i])
        mom = mid_mom_1s(np.asarray(chunk.mid, dtype=float), i)
        dec = self.decide(
            now=now,
            bb=bb,
            ba=ba,
            mid=mid,
            feat=feat,
            buy_print=buy_print,
            sell_print=sell_print,
            mom_1s=mom,
            p_hardstop=p_hardstop,
            contev=contev,
        )
        self._ev(kind="DECIDE", action=dec.action, reason=dec.reason, side=dec.side)
        self.apply_decision_with_book(dec, bb=bb, ba=ba)
        return list(self.events)

    def heartbeat_blob(self) -> Dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "has_pos": self.pos is not None,
            "pos_side": None if self.pos is None else self.pos.side,
            "last_sig_side": self.last_sig_side,
            "market_orders": self.market_orders,
            "n_closed": len(self.closed_trades),
            "claimed_oids": len(self.oid_ledger),
            "p_hardstop": self.last_p_hardstop,
            "contev": self.last_contev,
            "working": None
            if self.oms.working is None
            else {
                "side": self.oms.working.side,
                "role": self.oms.working.role,
                "px": self.oms.working.price,
                "oid": self.oms.working.acceptance_id,
            },
        }
