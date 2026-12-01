# -*- coding: utf-8 -*-
"""TF LIVE cycle engine: tape features → entry / exit_only P_fill re-peg / SL / horizon.

Shares feature + knobs with tf_dryrun paper; venue path goes through TfLiveOms only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from antigravity.quant_pipeline.honest_paper_fill import queue_ahead
from scripts.live.tf_pfill_live import PFILL_THETA, REPEG_COOLDOWN_S, SIZE_BTC
from scripts.live.tf_pfill_live import discord_notify as _discord
from scripts.live.tf_pfill_live.oms import TfLiveOms
from scripts.live.tf_pfill_live.ops_guards import current_code_tag
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.pfill import (
    VEL_LOOKBACK_S,
    estimate_p_fill,
    opp_velocity_series,
    should_exit_pfill_repeg,
)
from scripts.research.tf_dryrun.engine import find_start_index
from scripts.research.tf_dryrun.strategies import TfStrategySpec, specs_by_id

COOLDOWN_S = 2.0
PROFILE_EXIT_PFILL = "maker_exit_pfill_repeg_wide"


def _pnl_bp(side: str, entry: float, mark: float) -> float:
    if side == "BUY":
        return (mark - entry) / entry * 1e4
    return (entry - mark) / entry * 1e4


@dataclass
class LivePos:
    strategy_id: str
    side: str
    entry_px: float
    entry_t: float
    want_maker_exit: bool = False
    n_exit_repeg_at_entry: int = 0


@dataclass
class LiveStrategyState:
    spec: TfStrategySpec
    last_sig_side: Optional[str] = None
    last_sig_t: float = -1e18
    last_exit_repeg_t: float = -1e18
    cool_until: float = 0.0
    n_trades: int = 0
    n_exit_repeg: int = 0
    n_exit_quote: int = 0
    n_signals: int = 0


@dataclass
class TfLiveEngine:
    oms: TfLiveOms
    strategy_ids: List[str]
    states: Dict[str, LiveStrategyState] = field(default_factory=dict)
    pos: Optional[LivePos] = None  # global single-lot position
    events: List[Dict[str, Any]] = field(default_factory=list)
    n_exit_quote_total: int = 0
    n_exit_repeg_total: int = 0
    # Catch-up cursor: avoid missing single-bar impulses between slow cycles.
    last_wall_ms: int = 0
    n_rows: int = 0
    tip_wall_ms: int = 0
    closed_trades: List[Dict[str, Any]] = field(default_factory=list)
    last_mark_px: float = 0.0
    ops_state: str = "OK"  # OK | FEED_STALE | MAINT
    entries_paused: bool = False

    def __post_init__(self) -> None:
        by = specs_by_id()
        for sid in self.strategy_ids:
            if sid not in by:
                raise KeyError(f"unknown strategy {sid}")
            spec = by[sid]
            if spec.profile != PROFILE_EXIT_PFILL:
                raise ValueError(f"{sid} profile={spec.profile} not LIVE-eligible")
            self.states[sid] = LiveStrategyState(spec=spec)

    def _append(self, **kwargs: Any) -> None:
        row = dict(kwargs)
        row.setdefault("code_tag", current_code_tag())
        self.events.append(row)

    def set_ops_pause(self, state: str, *, cancel_entry: bool = True) -> List[Dict[str, Any]]:
        """Pause new ENTRY_QUOTE; on transition into pause, cancel resting entry working."""
        prev = self.ops_state
        new_state = str(state)
        self.ops_state = new_state
        self.entries_paused = new_state != "OK"
        out: List[Dict[str, Any]] = []
        entering_pause = prev == "OK" and self.entries_paused
        if cancel_entry and entering_pause:
            wo = self.oms.working
            if wo is not None and wo.role == "entry":
                try:
                    self.oms.cancel_working()
                except Exception:
                    try:
                        self.oms.cancel_all()
                    except Exception:
                        pass
                self._append(
                    event="ENTRY_CANCEL_OPS",
                    reason=new_state,
                    strategy_id=wo.strategy_id,
                    side=wo.side,
                    px=wo.price,
                )
                out.append(self.events[-1])
        if prev != self.ops_state:
            self._append(event="OPS_STATE", prev=prev, state=self.ops_state)
            out.append(self.events[-1])
        return out

    def _collateral_jpy(self) -> Optional[float]:
        try:
            return _discord.fetch_collateral_jpy(getattr(self.oms, "client", None))
        except Exception:
            return None

    def _record_and_notify_exit(
        self,
        *,
        strategy_id: str,
        side: str,
        entry_px: float,
        exit_px: float,
        exit_kind: str,
        exit_repeg: int,
        now: float,
    ) -> None:
        pnl = _pnl_bp(side, entry_px, exit_px) if entry_px > 0 and exit_px > 0 else 0.0
        rec = {
            "ts": float(now),
            "strategy_id": strategy_id,
            "side": side,
            "entry_px": float(entry_px),
            "exit_px": float(exit_px),
            "pnl_bp": float(pnl),
            "exit_kind": exit_kind,
            "exit_repeg": int(exit_repeg),
            "code_tag": current_code_tag(),
        }
        self.closed_trades.append(rec)
        try:
            _discord.notify_exit(
                strategy_id=strategy_id,
                side=side,
                entry_px=float(entry_px),
                exit_px=float(exit_px),
                pnl_bp=float(pnl),
                exit_kind=exit_kind,
                exit_repeg=int(exit_repeg),
                collateral_jpy=self._collateral_jpy(),
                size_btc=SIZE_BTC,
            )
        except Exception:
            pass

    def _ingest_signal_bars(
        self,
        chunk: TapeChunk,
        feats: Dict[str, np.ndarray],
        indices: Any,
    ) -> None:
        """Update last_sig_* / n_signals from the given bar indices (no OMS posts)."""
        for i in indices:
            ii = int(i)
            if ii < 0 or ii >= chunk.n:
                continue
            now = float(chunk.wall_ms[ii]) / 1000.0
            for sid in self.strategy_ids:
                st = self.states[sid]
                feat_arr = feats.get(st.spec.feature)
                if feat_arr is None or ii >= len(feat_arr):
                    continue
                feat = float(feat_arr[ii]) if np.isfinite(feat_arr[ii]) else 0.0
                if feat > 0:
                    st.last_sig_side = "BUY"
                    st.last_sig_t = now
                    st.n_signals += 1
                elif feat < 0:
                    st.last_sig_side = "SELL"
                    st.last_sig_t = now
                    st.n_signals += 1

    def step_latest(self, chunk: TapeChunk, feats: Dict[str, np.ndarray]) -> List[Dict[str, Any]]:
        """Ingest new bars for signals; act on tip for exit/entry. Returns event log."""
        self.events = []
        if chunk is None or chunk.n < 2:
            return self.events
        i = chunk.n - 1
        self.n_rows = int(chunk.n)
        self.tip_wall_ms = int(chunk.wall_ms[i])
        now = float(chunk.wall_ms[i]) / 1000.0
        mid = float(chunk.mid[i])
        bb = float(chunk.bb[i])
        ba = float(chunk.ba[i])
        if mid <= 0 or bb <= 0 or ba <= 0:
            return self.events
        self.last_mark_px = mid

        # Signal catch-up (DRYRUN parity) with cold-start guard: never backfill ring history.
        if self.last_wall_ms <= 0:
            self._ingest_signal_bars(chunk, feats, [i])
            self.last_wall_ms = self.tip_wall_ms
        else:
            start_i = find_start_index(chunk, self.last_wall_ms)
            if start_i < chunk.n:
                self._ingest_signal_bars(chunk, feats, range(start_i, chunk.n))
            self.last_wall_ms = self.tip_wall_ms

        snap = self.oms.reconcile()
        self._sync_pos_from_venue(snap, now, mid=mid)

        # SL / horizon first
        if self.pos is not None:
            st = self.states[self.pos.strategy_id]
            age = now - self.pos.entry_t
            unreal = _pnl_bp(self.pos.side, self.pos.entry_px, mid)
            if unreal <= float(st.spec.sl_bp):
                self._force_close("SL_FORCE_CROSS", now, mid)
                return self.events
            if age >= float(st.spec.horizon_s):
                self._force_close("HORIZON_FORCE_CROSS", now, mid)
                return self.events
            if unreal >= float(st.spec.tp_bp):
                self.pos.want_maker_exit = True

        if self.pos is not None and self.pos.want_maker_exit:
            self._manage_exit_repeg(chunk, i, now, bb, ba, mid)
            return self.events

        # Entry: at most one global lot; pick first live signal among enabled
        if self.entries_paused:
            # FEED_STALE / MAINT: no new ENTRY_QUOTE; cancel resting entry if any
            if self.pos is None and self.oms.working is not None and self.oms.working.role == "entry":
                try:
                    self.oms.cancel_working()
                except Exception:
                    try:
                        self.oms.cancel_all()
                    except Exception:
                        pass
                self._append(event="ENTRY_CANCEL_OPS", reason=self.ops_state)
        elif self.pos is None and snap.is_flat and self.oms.working is None:
            for sid in self.strategy_ids:
                self._maybe_entry(sid, now, bb, ba)
                if self.oms.working is not None or self.pos is not None:
                    break
        elif self.pos is None and self.oms.working is not None and self.oms.working.role == "entry":
            # still waiting for entry fill — keep or cancel if signal died
            pass

        return self.events

    def _resolve_entry_strategy_id(self) -> str:
        """Prefer working/pending entry strategy; never blindly use list[0]."""
        wo = self.oms.working
        if wo is not None and wo.strategy_id:
            return str(wo.strategy_id)
        if self.oms.pending_strategy_id:
            return str(self.oms.pending_strategy_id)
        # last resort only
        return self.strategy_ids[0]

    def _sync_pos_from_venue(self, snap: Any, now: float, *, mid: float = 0.0) -> None:
        if snap.is_flat:
            if self.pos is not None and (self.oms.working is None or self.oms.working.role != "exit"):
                # venue flat — position closed externally / filled exit
                pos = self.pos
                st = self.states[pos.strategy_id]
                exit_px = float(mid) if mid > 0 else float(self.last_mark_px or pos.entry_px)
                kind = "TP_MAKER" if pos.want_maker_exit else "VENUE_FLAT"
                exit_repeg = max(0, int(st.n_exit_repeg) - int(pos.n_exit_repeg_at_entry))
                self._append(
                    event="VENUE_FLAT",
                    strategy_id=pos.strategy_id,
                    side=pos.side,
                    entry_px=pos.entry_px,
                    exit_px=exit_px,
                    exit_kind=kind,
                )
                self._record_and_notify_exit(
                    strategy_id=pos.strategy_id,
                    side=pos.side,
                    entry_px=pos.entry_px,
                    exit_px=exit_px,
                    exit_kind=kind,
                    exit_repeg=exit_repeg,
                    now=now,
                )
                st.n_trades += 1
                st.cool_until = now + COOLDOWN_S
                self.pos = None
                self.oms.pending_strategy_id = None
                if self.oms.working and self.oms.working.role == "exit":
                    self.oms.working = None
            return
        # adopt venue position if local unknown (entry fill cleared ACTIVE order)
        if self.pos is None and abs(snap.net_btc) >= SIZE_BTC - 1e-6:
            side = "BUY" if snap.net_btc > 0 else "SELL"
            sid = self._resolve_entry_strategy_id()
            st = self.states[sid]
            entry_px = float(snap.avg_entry_px or 0.0)
            self.pos = LivePos(
                strategy_id=sid,
                side=side,
                entry_px=entry_px,
                entry_t=now,
                n_exit_repeg_at_entry=int(st.n_exit_repeg),
            )
            # keep pending for exit re-pegs; clear only on flat
            self.oms.pending_strategy_id = sid
            self._append(event="VENUE_ADOPT", strategy_id=sid, side=side, net=snap.net_btc)
            try:
                _discord.notify_entry(
                    strategy_id=sid,
                    side=side,
                    entry_px=entry_px,
                    collateral_jpy=self._collateral_jpy(),
                )
            except Exception:
                pass

    def _force_close(self, kind: str, now: float, mid: float) -> None:
        assert self.pos is not None
        pos = self.pos
        exit_side = "SELL" if pos.side == "BUY" else "BUY"
        self._append(
            event=kind,
            strategy_id=pos.strategy_id,
            side=pos.side,
            mid=mid,
        )
        self.oms.market_close(side=exit_side)
        st = self.states[pos.strategy_id]
        exit_repeg = max(0, int(st.n_exit_repeg) - int(pos.n_exit_repeg_at_entry))
        self._record_and_notify_exit(
            strategy_id=pos.strategy_id,
            side=pos.side,
            entry_px=pos.entry_px,
            exit_px=float(mid),
            exit_kind=kind,
            exit_repeg=exit_repeg,
            now=now,
        )
        st.n_trades += 1
        st.cool_until = now + COOLDOWN_S
        self.pos = None
        self.oms.pending_strategy_id = None

    def _manage_exit_repeg(
        self,
        chunk: TapeChunk,
        i: int,
        now: float,
        bb: float,
        ba: float,
        mid: float,
    ) -> None:
        assert self.pos is not None
        st = self.states[self.pos.strategy_id]
        exit_side = "SELL" if self.pos.side == "BUY" else "BUY"
        bbo_px = ba if exit_side == "SELL" else bb
        wo = self.oms.working
        # Prefer resting working price so ticks_off reflects stale quote (dryrun-parity).
        if wo is not None and wo.role == "exit" and wo.side == exit_side and wo.price > 0:
            quote_px = float(wo.price)
        else:
            quote_px = float(bbo_px)
        levels = (
            [{"price": ba, "size": max(float(chunk.ask_depth5[i]), SIZE_BTC)}]
            if exit_side == "SELL"
            else [{"price": bb, "size": max(float(chunk.bid_depth5[i]), SIZE_BTC)}]
        )
        # BBO-join queue (not full depth5 sum) — matches dryrun queue_ahead at quote
        q_left = float(queue_ahead(levels, quote_px, exit_side))
        t_sec = chunk.wall_ms.astype(np.float64) / 1000.0
        vel_buy, vel_sell = opp_velocity_series(
            t_sec, chunk.print_buy_qty, chunk.print_sell_qty, lookback_s=VEL_LOOKBACK_S
        )
        rem_ttl = max(0.0, float(st.spec.horizon_s) - (now - self.pos.entry_t))
        opp = float(vel_sell[i] if exit_side == "SELL" else vel_buy[i])
        p_f = estimate_p_fill(
            side=exit_side,
            quote_px=quote_px,
            bb=bb,
            ba=ba,
            queue_left=q_left,
            own_left=SIZE_BTC,
            opp_vel=opp,
            rem_ttl_s=rem_ttl,
        )
        do_repeg = should_exit_pfill_repeg(
            p_f,
            now=now,
            last_repeg_t=st.last_exit_repeg_t,
            theta=PFILL_THETA,
            cooldown_s=REPEG_COOLDOWN_S,
        )
        if wo is None:
            # First exit quote — never counted as re-peg
            posted = self.oms.post_limit(
                exit_side,
                bbo_px,
                role="exit",
                strategy_id=self.pos.strategy_id,
            )
            st.n_exit_quote += 1
            self.n_exit_quote_total += 1
            self._append(
                event="EXIT_QUOTE",
                strategy_id=self.pos.strategy_id,
                p_fill=p_f,
                quote_px=quote_px,
                exit_px=bbo_px,
                queue_left=q_left,
                posted=posted.acceptance_id if posted else None,
            )
        else:
            price_changed = int(wo.price) != int(round(bbo_px)) or wo.side != exit_side
            if do_repeg and price_changed:
                posted = self.oms.repeg_exit_if_price_changed(
                    exit_side=exit_side,
                    new_price=bbo_px,
                    strategy_id=self.pos.strategy_id,
                )
                st.last_exit_repeg_t = now
                st.n_exit_repeg += 1
                self.n_exit_repeg_total += 1
                self._append(
                    event="EXIT_PFILL_REPEG",
                    strategy_id=self.pos.strategy_id,
                    p_fill=p_f,
                    quote_px=quote_px,
                    exit_px=bbo_px,
                    queue_left=q_left,
                    posted=posted.acceptance_id if posted else None,
                )

    def _maybe_entry(
        self,
        sid: str,
        now: float,
        bb: float,
        ba: float,
    ) -> None:
        """Post once when a previously ingested signal is still within quote_hold."""
        st = self.states[sid]
        if now < st.cool_until:
            return
        hold_alive = (
            st.last_sig_side is not None
            and (now - st.last_sig_t) <= float(st.spec.quote_hold_s)
        )
        if not hold_alive:
            st.last_sig_side = None
            return
        side = st.last_sig_side
        assert side is not None
        px = bb if side == "BUY" else ba
        posted = self.oms.post_limit(side, px, role="entry", strategy_id=sid)
        self._append(
            event="ENTRY_QUOTE",
            strategy_id=sid,
            side=side,
            px=px,
            posted=posted.acceptance_id if posted else None,
            blocked=posted is None,
        )

    def heartbeat_blob(self) -> Dict[str, Any]:
        return {
            "wire_armed": self.oms.wire_armed,
            "ops_state": self.ops_state,
            "entries_paused": self.entries_paused,
            "code_tag": current_code_tag(),
            "n_rows": self.n_rows,
            "tip_wall_ms": self.tip_wall_ms,
            "last_wall_ms": self.last_wall_ms,
            "pos": None
            if self.pos is None
            else {
                "strategy_id": self.pos.strategy_id,
                "side": self.pos.side,
                "entry_px": self.pos.entry_px,
                "want_maker_exit": self.pos.want_maker_exit,
            },
            "oms": {
                "n_posts": self.oms.n_posts,
                "n_cancels": self.oms.n_cancels,
                "n_exit_repeg": self.oms.n_exit_repeg,
                "n_exit_quote": self.n_exit_quote_total,
                "n_exit_pfill_repeg": self.n_exit_repeg_total,
                "pending_strategy_id": self.oms.pending_strategy_id,
                "blocked_posts": self.oms.blocked_posts,
                "working": None
                if self.oms.working is None
                else {
                    "side": self.oms.working.side,
                    "price": self.oms.working.price,
                    "role": self.oms.working.role,
                    "id": self.oms.working.acceptance_id,
                    "strategy_id": self.oms.working.strategy_id,
                },
                "last_net": None if self.oms.last_snap is None else self.oms.last_snap.net_btc,
                "last_active": None if self.oms.last_snap is None else self.oms.last_snap.n_active,
            },
            "strategies": {
                sid: {
                    "n_trades": st.n_trades,
                    "n_exit_quote": st.n_exit_quote,
                    "n_exit_repeg": st.n_exit_repeg,
                    "n_signals": st.n_signals,
                    "profile": st.spec.profile,
                    "feature": st.spec.feature,
                    "horizon_s": st.spec.horizon_s,
                }
                for sid, st in self.states.items()
            },
        }
