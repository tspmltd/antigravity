# -*- coding: utf-8 -*-
"""Realtime TF engines: Stage2-parity maker entry/exit on liveparity tape.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import json
import math
import resource
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from antigravity.quant_pipeline.honest_paper_fill import HonestPaperBook, queue_ahead
from antigravity.quant_pipeline.liveparity import ToxicFillBias
from scripts.research.tape_feature_lab.features.breakout_flow import compute_breakout_flow
from scripts.research.tape_feature_lab.features.kansan_asymmetric import (
    compute_kansan_asymmetric,
)
from scripts.research.tape_feature_lab.features.micro_alpha_v6 import compute_micro_alpha_v6
from scripts.research.tape_feature_lab.features.proverb_setups import compute_proverb_setups
from scripts.research.tape_feature_lab.features.regime_flow import compute_regime_flow
from scripts.research.tape_feature_lab.loaders import (
    DEFAULT_TAPE_ROOT,
    TapeChunk,
    wall_ms_cutoff_hours_ago,
)
from scripts.research.tape_feature_lab.pfill import (
    PFILL_THETA,
    REPEG_COOLDOWN_S as PFILL_REPEG_COOLDOWN_S,
    VEL_LOOKBACK_S,
    estimate_p_fill,
    opp_velocity_series,
    should_exit_pfill_repeg,
)
from scripts.research.tape_feature_lab.stage1_ic import FORCE_CROSS_SLIP_BP
from scripts.live.tf_pfill_live.ops_guards import current_code_tag
from scripts.research.tf_dryrun.strategies import FEATURE_NAMES, TfStrategySpec
from scripts.research.entry_ev_observer import (  # noqa: E402
    extract_tf_post_features,
    get_observer as _get_entry_ev_observer,
)
from scripts.research.position_ev_evaluator import (  # noqa: E402
    get_position_ev_evaluator as _get_pos_ev,
    infer_group as _infer_pos_group,
)

PROFILE_EXIT_PFILL_REPEG = "maker_exit_pfill_repeg_wide"

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
SIZE_BTC = 0.001
COOLDOWN_S = 2.0
SIM_MODEL = "liveparity_v1"
SIM_MODEL_VERSION = "tf_liveparity_v1"
DEFAULT_OUT_DIR = (
    Path(__file__).resolve().parents[3] / "data" / "mm_research" / "tf_dryrun"
)
DEFAULT_LEDGER = DEFAULT_OUT_DIR / "tf_dryrun_ledger.jsonl"
DEFAULT_HEARTBEAT = DEFAULT_OUT_DIR / "heartbeat.json"


def peak_rss_mb() -> float:
    return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0


def _pnl_bp(side: str, entry: float, exit_px: float) -> float:
    if side == "BUY":
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


def _adverse_cross_px(side: str, mid: float, slip_bp: float = FORCE_CROSS_SLIP_BP) -> float:
    adv = abs(float(slip_bp))
    if side == "BUY":
        return mid * (1.0 - adv / 1e4)
    return mid * (1.0 + adv / 1e4)


def _mid_mom_1s(mid: np.ndarray, i: int, lag: int = 5) -> float:
    if i < lag or mid[i - lag] <= 0:
        return 0.0
    return float((mid[i] - mid[i - lag]) / mid[i - lag] * 1e4)


def _toxic_decide(toxic: ToxicFillBias, chunk: TapeChunk, i: int, side: str) -> Any:
    mom = _mid_mom_1s(chunk.mid, i)
    tape_adv = float(chunk.print_sell_qty[i] if side == "BUY" else chunk.print_buy_qty[i])
    return toxic.decide(
        side,
        mid_mom_1s_bp=mom,
        adverse_tape=tape_adv,
        queue_depleted=True,
    )


@dataclass
class Pos:
    side: str
    entry_px: float
    entry_t: float
    want_maker_exit: bool = False
    mfe_bp: float = 0.0
    mae_bp: float = 0.0
    stagnation_exit: bool = False


@dataclass
class ClosedTrade:
    strategy_id: str
    feature: str
    horizon_s: int
    profile: str
    side: str
    entry_ts: float
    exit_ts: float
    entry_px: float
    exit_px: float
    pnl_bp: float
    hold_s: float
    exit_kind: str
    mfe_bp: float = 0.0
    mae_bp: float = 0.0


@dataclass
class StrategyEngine:
    spec: TfStrategySpec
    paper: HonestPaperBook = field(default_factory=lambda: HonestPaperBook(strict_own_size=True))
    toxic: ToxicFillBias = field(default_factory=ToxicFillBias)
    pos: Optional[Pos] = None
    cool_until: float = 0.0
    last_sig_side: Optional[str] = None
    last_sig_t: float = -1e18
    last_exit_repeg_t: float = -1e18
    last_wall_ms: int = 0
    n_trades: int = 0
    n_exit_repeg: int = 0
    _entry_ev_quoting: bool = False

    @property
    def exit_pfill_repeg(self) -> bool:
        return self.spec.profile == PROFILE_EXIT_PFILL_REPEG

    def _entry_ev_post(self, chunk: TapeChunk, i: int, side: str, bb: float, ba: float, mid: float, now: float) -> None:
        if self._entry_ev_quoting:
            return
        try:
            feats = extract_tf_post_features(chunk=chunk, i=i, bb=bb, ba=ba, mid=mid)
            _get_entry_ev_observer().on_post(
                source="TF",
                strategy_id=self.spec.strategy_id,
                side=side,
                features=feats,
                posted=True,
                now=now,
            )
            self._entry_ev_quoting = True
        except Exception:
            pass

    def _entry_ev_unfilled(self, now: float, ofi: float = 0.0) -> None:
        if not self._entry_ev_quoting:
            return
        try:
            _get_entry_ev_observer().on_fill_result(
                source="TF",
                strategy_id=self.spec.strategy_id,
                filled=False,
                now=now,
                current_ofi_1s=ofi,
            )
        except Exception:
            pass
        self._entry_ev_quoting = False

    def process_chunk(
        self,
        chunk: TapeChunk,
        feature: np.ndarray,
        *,
        start_i: int,
    ) -> List[ClosedTrade]:
        """Advance from start_i..n-1. Returns newly closed trades."""
        out: List[ClosedTrade] = []
        n = chunk.n
        if n <= 0 or start_i >= n:
            return out
        t_sec = chunk.wall_ms.astype(np.float64) / 1000.0
        tp_bp = float(self.spec.tp_bp)
        sl_bp = float(self.spec.sl_bp)
        quote_hold_s = float(self.spec.quote_hold_s)
        horizon_s = float(self.spec.horizon_s)
        vel_buy = vel_sell = None
        if self.exit_pfill_repeg:
            vel_buy, vel_sell = opp_velocity_series(
                t_sec, chunk.print_buy_qty, chunk.print_sell_qty, lookback_s=VEL_LOOKBACK_S
            )

        for i in range(max(0, start_i), n):
            now = float(t_sec[i])
            mid = float(chunk.mid[i])
            bb = float(chunk.bb[i])
            ba = float(chunk.ba[i])
            self.last_wall_ms = int(chunk.wall_ms[i])
            if mid <= 0 or bb <= 0 or ba <= 0:
                continue

            bids = [{"price": bb, "size": max(float(chunk.bid_depth5[i]), SIZE_BTC)}]
            asks = [{"price": ba, "size": max(float(chunk.ask_depth5[i]), SIZE_BTC)}]
            prints: List[Dict[str, Any]] = []
            bq = float(chunk.print_buy_qty[i])
            sq = float(chunk.print_sell_qty[i])
            if bq > 0:
                prints.append({"side": "BUY", "price": ba, "size": bq})
            if sq > 0:
                prints.append({"side": "SELL", "price": bb, "size": sq})

            if self.pos is not None and (now - self.pos.entry_t) >= horizon_s:
                out.append(self._close_force(now, mid, "HORIZON_FORCE_CROSS"))
                self.last_sig_side = None
                continue

            filled = self.paper.consume(prints, bb, ba, now)
            for order, hit in filled:
                dec = _toxic_decide(self.toxic, chunk, i, order.side)
                if not dec.allow:
                    continue
                fill_px = float(order.price)
                fill_px, _ = self.toxic.apply_px_shift(order.side, fill_px, dec.fill_px_shift_bp)
                if self.pos is None:
                    self.pos = Pos(side=order.side, entry_px=fill_px, entry_t=now)
                    self.paper.kill_side("BUY")
                    self.paper.kill_side("SELL")
                    self.last_sig_side = None
                    try:
                        ofi_now = (bq - sq) / (bq + sq + 1e-6)
                        _get_entry_ev_observer().on_fill_result(
                            source="TF",
                            strategy_id=self.spec.strategy_id,
                            filled=True,
                            now=now,
                            entry_px=fill_px,
                            current_ofi_1s=ofi_now,
                        )
                        _get_pos_ev().on_fill(
                            source="TF",
                            strategy_id=self.spec.strategy_id,
                            side=order.side,
                            entry_px=fill_px,
                            now=now,
                            group=_infer_pos_group("TF", self.spec.strategy_id),
                        )
                        self._entry_ev_quoting = False
                    except Exception:
                        self._entry_ev_quoting = False
                elif order.side != self.pos.side:
                    if getattr(self.pos, "stagnation_exit", False):
                        kind = "EV_STAGNATION_LIMIT"
                    elif self.pos.want_maker_exit:
                        kind = "TP_MAKER_EXIT"
                    else:
                        kind = f"EXIT_{hit}"
                    pnl_bp = _pnl_bp(self.pos.side, self.pos.entry_px, fill_px)
                    out.append(
                        ClosedTrade(
                            strategy_id=self.spec.strategy_id,
                            feature=self.spec.feature,
                            horizon_s=self.spec.horizon_s,
                            profile=self.spec.profile,
                            side=self.pos.side,
                            entry_ts=self.pos.entry_t,
                            exit_ts=now,
                            entry_px=self.pos.entry_px,
                            exit_px=fill_px,
                            pnl_bp=pnl_bp,
                            hold_s=now - self.pos.entry_t,
                            exit_kind=kind,
                            mfe_bp=self.pos.mfe_bp,
                            mae_bp=self.pos.mae_bp,
                        )
                    )
                    try:
                        _get_entry_ev_observer().on_path_outcome(
                            source="TF",
                            strategy_id=self.spec.strategy_id,
                            realized_pnl_bp=pnl_bp,
                            now=now,
                            mid=mid,
                        )
                        _get_pos_ev().on_close(
                            source="TF", strategy_id=self.spec.strategy_id
                        )
                    except Exception:
                        pass
                    self.n_trades += 1
                    self.paper.kill_side("BUY")
                    self.paper.kill_side("SELL")
                    self.pos = None
                    self.cool_until = now + COOLDOWN_S

            if self.pos is not None:
                unreal = _pnl_bp(self.pos.side, self.pos.entry_px, mid)
                self.pos.mfe_bp = max(self.pos.mfe_bp, unreal)
                self.pos.mae_bp = min(self.pos.mae_bp, unreal)
                try:
                    _get_entry_ev_observer().on_mark(
                        source="TF",
                        strategy_id=self.spec.strategy_id,
                        mid=mid,
                        now=now,
                    )
                except Exception:
                    pass
                try:
                    ofi_now = (bq - sq) / (bq + sq + 1e-6)
                    _get_pos_ev().on_tick(
                        source="TF",
                        strategy_id=self.spec.strategy_id,
                        mid=mid,
                        now=now,
                        mfe_bp=float(self.pos.mfe_bp),
                        mae_bp=float(self.pos.mae_bp),
                        group=_infer_pos_group("TF", self.spec.strategy_id),
                        bb=float(bb),
                        ba=float(ba),
                        m={"recent_ofi": ofi_now, "wobi": 0.0},
                        flow={},
                    )
                except Exception:
                    pass

                # ハードSL -90bp
                if unreal <= sl_bp:
                    out.append(self._close_force(now, mid, "SL_FORCE_CROSS"))
                    self.last_sig_side = None
                    continue

                # EV動的制御 (ev_mode=True の戦略のみ適用)
                if getattr(self.spec, "ev_mode", False):
                    elapsed = now - self.pos.entry_t
                    # (2-1) 急悪化 (Adverse Surge / 対向大口フロー・板崩壊) -> 即時クロスLIMIT
                    adv_print = sq if self.pos.side == "BUY" else bq
                    mom_1s = _mid_mom_1s(chunk.mid, i)
                    is_adverse_mom = (mom_1s <= -3.0) if self.pos.side == "BUY" else (mom_1s >= 3.0)
                    if (adv_print >= 0.5 and is_adverse_mom) or unreal <= -45.0:
                        out.append(self._close_force(now, mid, "EV_SURGE_CROSS"))
                        self.last_sig_side = None
                        continue

                    # (2-2) 単なる失速・停滞 (Stagnation / EV消失) -> 対面最良気配への受動LIMIT
                    if elapsed >= 180.0 and self.pos.mfe_bp < 8.0 and unreal < 0.0:
                        self.pos.want_maker_exit = True
                        self.pos.stagnation_exit = True

                if unreal >= tp_bp:
                    self.pos.want_maker_exit = True

            allow_entry = self.pos is None and now >= self.cool_until
            feat = float(feature[i]) if np.isfinite(feature[i]) else 0.0

            if self.pos is not None and self.pos.want_maker_exit:
                if (
                    self.exit_pfill_repeg
                    and vel_buy is not None
                    and vel_sell is not None
                ):
                    exit_side = "SELL" if self.pos.side == "BUY" else "BUY"
                    exit_px = ba if exit_side == "SELL" else bb
                    levels = asks if exit_side == "SELL" else bids
                    live = self.paper.ask if exit_side == "SELL" else self.paper.bid
                    if live is not None and live.cancel_at is None:
                        q_left = float(live.queue_left)
                        o_left = float(live.own_left)
                        qpx = float(live.price)
                    else:
                        q_left = queue_ahead(levels, exit_px, exit_side)
                        o_left = SIZE_BTC
                        qpx = float(exit_px)
                    rem_ttl = max(0.0, horizon_s - (now - self.pos.entry_t))
                    opp = float(vel_sell[i] if exit_side == "SELL" else vel_buy[i])
                    p_f = estimate_p_fill(
                        side=exit_side,
                        quote_px=qpx,
                        bb=bb,
                        ba=ba,
                        queue_left=q_left,
                        own_left=o_left,
                        opp_vel=opp,
                        rem_ttl_s=rem_ttl,
                    )
                    if should_exit_pfill_repeg(
                        p_f,
                        now=now,
                        last_repeg_t=self.last_exit_repeg_t,
                        theta=PFILL_THETA,
                        cooldown_s=PFILL_REPEG_COOLDOWN_S,
                    ):
                        self.paper.kill_side("BUY")
                        self.paper.kill_side("SELL")
                        self.last_exit_repeg_t = now
                        self.n_exit_repeg += 1
                if self.pos.side == "BUY":
                    self.paper.sync_quote(False, 0.0, 0.0, True, ba, SIZE_BTC, bids, asks, now)
                else:
                    self.paper.sync_quote(True, bb, SIZE_BTC, False, 0.0, 0.0, bids, asks, now)
                continue

            if feat > 0:
                self.last_sig_side = "BUY"
                self.last_sig_t = now
            elif feat < 0:
                self.last_sig_side = "SELL"
                self.last_sig_t = now
            hold_alive = (
                self.last_sig_side is not None
                and (now - self.last_sig_t) <= quote_hold_s
            )
            want_buy = allow_entry and hold_alive and self.last_sig_side == "BUY"
            want_sell = allow_entry and hold_alive and self.last_sig_side == "SELL"
            if want_buy:
                self._entry_ev_post(chunk, i, "BUY", bb, ba, mid, now)
                self.paper.sync_quote(True, bb, SIZE_BTC, False, 0.0, 0.0, bids, asks, now)
            elif want_sell:
                self._entry_ev_post(chunk, i, "SELL", bb, ba, mid, now)
                self.paper.sync_quote(False, 0.0, 0.0, True, ba, SIZE_BTC, bids, asks, now)
            elif self.pos is None:
                if self._entry_ev_quoting:
                    ofi_now = (bq - sq) / (bq + sq + 1e-6)
                    self._entry_ev_unfilled(now, ofi_now)
                self.paper.sync_quote(False, 0.0, 0.0, False, 0.0, 0.0, bids, asks, now)
                if not hold_alive:
                    self.last_sig_side = None

        return out

    def _close_force(self, now: float, mid: float, exit_kind: str) -> ClosedTrade:
        assert self.pos is not None
        exit_px = _adverse_cross_px(self.pos.side, mid, FORCE_CROSS_SLIP_BP)
        pnl_bp = _pnl_bp(self.pos.side, self.pos.entry_px, exit_px)
        tr = ClosedTrade(
            strategy_id=self.spec.strategy_id,
            feature=self.spec.feature,
            horizon_s=self.spec.horizon_s,
            profile=self.spec.profile,
            side=self.pos.side,
            entry_ts=self.pos.entry_t,
            exit_ts=now,
            entry_px=self.pos.entry_px,
            exit_px=exit_px,
            pnl_bp=pnl_bp,
            hold_s=now - self.pos.entry_t,
            exit_kind=exit_kind,
            mfe_bp=self.pos.mfe_bp,
            mae_bp=self.pos.mae_bp,
        )
        try:
            _get_entry_ev_observer().on_path_outcome(
                source="TF",
                strategy_id=self.spec.strategy_id,
                realized_pnl_bp=pnl_bp,
                now=now,
                mid=mid,
            )
            _get_pos_ev().on_close(source="TF", strategy_id=self.spec.strategy_id)
        except Exception:
            pass
        self.n_trades += 1
        self.paper.kill_side("BUY")
        self.paper.kill_side("SELL")
        self.pos = None
        self.cool_until = now + COOLDOWN_S
        return tr


def _recent_hour_files(tape_root: Path, *, ring_minutes: float) -> List[Path]:
    """Only open hour files that can intersect the ring window (avoid full-history scan)."""
    now = datetime.now(JST)
    # pad +2h for timezone/rotation edge
    hours_back = int(math.ceil(float(ring_minutes) / 60.0)) + 2
    want = set()
    for h in range(hours_back + 1):
        t = now - timedelta(hours=h)
        want.add((t.strftime("%Y-%m-%d"), t.strftime("%H")))
    out: List[Path] = []
    for date_s, hour_s in sorted(want):
        p = tape_root / f"date={date_s}" / f"hour={hour_s}.jsonl"
        if p.is_file():
            out.append(p)
        # also pick rotated .partN if present
        for part in sorted((tape_root / f"date={date_s}").glob(f"hour={hour_s}.part*.jsonl")):
            out.append(part)
    return out


def load_recent_chunk(
    tape_root: Path = DEFAULT_TAPE_ROOT,
    *,
    ring_minutes: float = 30.0,
) -> Optional[TapeChunk]:
    since = wall_ms_cutoff_hours_ago(float(ring_minutes) / 60.0)
    files = _recent_hour_files(tape_root, ring_minutes=ring_minutes)
    if not files:
        return None
    from scripts.research.tape_feature_lab.schema import validate_tape_row
    from scripts.research.tape_feature_lab.loaders import WHALE_SIZE_BTC, _depth_sum
    import json as _json

    wall: List[int] = []
    mid: List[float] = []
    bb: List[float] = []
    ba: List[float] = []
    bb_sz: List[float] = []
    ba_sz: List[float] = []
    spread: List[float] = []
    skew: List[float] = []
    bid_d: List[float] = []
    ask_d: List[float] = []
    p_bq: List[float] = []
    p_sq: List[float] = []
    p_bn: List[float] = []
    p_sn: List[float] = []
    w_bq: List[float] = []
    w_sq: List[float] = []
    w_bn: List[float] = []
    w_sn: List[float] = []
    p_notional: List[float] = []

    for fp in files:
        try:
            fobj = fp.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fobj as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = _json.loads(line)
                    row = validate_tape_row(raw)
                except Exception:
                    continue
                w = int(row["wall_ms"])
                if w < since:
                    continue
                prints = row["prints"]
                buy_qty = sum(p["size"] for p in prints if p["side"] == "BUY")
                sell_qty = sum(p["size"] for p in prints if p["side"] == "SELL")
                buy_n = sum(1 for p in prints if p["side"] == "BUY")
                sell_n = sum(1 for p in prints if p["side"] == "SELL")
                whale_buy_qty = sum(
                    p["size"]
                    for p in prints
                    if p["side"] == "BUY" and float(p["size"]) >= WHALE_SIZE_BTC
                )
                whale_sell_qty = sum(
                    p["size"]
                    for p in prints
                    if p["side"] == "SELL" and float(p["size"]) >= WHALE_SIZE_BTC
                )
                whale_buy_n = sum(
                    1
                    for p in prints
                    if p["side"] == "BUY" and float(p["size"]) >= WHALE_SIZE_BTC
                )
                whale_sell_n = sum(
                    1
                    for p in prints
                    if p["side"] == "SELL" and float(p["size"]) >= WHALE_SIZE_BTC
                )
                notional = sum(float(p["price"]) * float(p["size"]) for p in prints)
                wall.append(w)
                mid.append(row["mid"])
                bb.append(row["bb"])
                ba.append(row["ba"])
                bb_sz.append(row["bb_sz"])
                ba_sz.append(row["ba_sz"])
                spread.append(row["spread_bp"])
                skew.append(row["micro_skew_bp"])
                bid_d.append(_depth_sum(row["bids_top"]))
                ask_d.append(_depth_sum(row["asks_top"]))
                p_bq.append(float(buy_qty))
                p_sq.append(float(sell_qty))
                p_bn.append(float(buy_n))
                p_sn.append(float(sell_n))
                w_bq.append(float(whale_buy_qty))
                w_sq.append(float(whale_sell_qty))
                w_bn.append(float(whale_buy_n))
                w_sn.append(float(whale_sell_n))
                p_notional.append(float(notional))

    if not wall:
        return None
    return TapeChunk(
        wall_ms=np.asarray(wall, dtype=np.int64),
        mid=np.asarray(mid, dtype=np.float64),
        bb=np.asarray(bb, dtype=np.float64),
        ba=np.asarray(ba, dtype=np.float64),
        bb_sz=np.asarray(bb_sz, dtype=np.float64),
        ba_sz=np.asarray(ba_sz, dtype=np.float64),
        spread_bp=np.asarray(spread, dtype=np.float64),
        micro_skew_bp=np.asarray(skew, dtype=np.float64),
        bid_depth5=np.asarray(bid_d, dtype=np.float64),
        ask_depth5=np.asarray(ask_d, dtype=np.float64),
        print_buy_qty=np.asarray(p_bq, dtype=np.float64),
        print_sell_qty=np.asarray(p_sq, dtype=np.float64),
        print_buy_n=np.asarray(p_bn, dtype=np.float64),
        print_sell_n=np.asarray(p_sn, dtype=np.float64),
        path="tf_dryrun_ring",
        n=len(wall),
        whale_buy_qty=np.asarray(w_bq, dtype=np.float64),
        whale_sell_qty=np.asarray(w_sq, dtype=np.float64),
        whale_buy_n=np.asarray(w_bn, dtype=np.float64),
        whale_sell_n=np.asarray(w_sn, dtype=np.float64),
        print_notional=np.asarray(p_notional, dtype=np.float64),
    )


def compute_tf_features(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    """Only the TF dryrun features (not full compute_all_features)."""
    out: Dict[str, np.ndarray] = {}
    need = set(FEATURE_NAMES)
    if "bollinger_band_reentry" in need or "rsi_extreme_stall" in need:
        v6 = compute_micro_alpha_v6(chunk)
        for k in ("bollinger_band_reentry", "rsi_extreme_stall"):
            if k in need:
                out[k] = v6[k]
    if "overheat_stall_rev" in need:
        prov = compute_proverb_setups(chunk)
        out["overheat_stall_rev"] = prov["overheat_stall_rev"]
    if "regime_flow_1s" in need:
        rf = compute_regime_flow(chunk)
        out["regime_flow_1s"] = rf["regime_flow_1s"]
    if "breakout_flow_900s" in need:
        bf = compute_breakout_flow(chunk)
        out["breakout_flow_900s"] = bf["breakout_flow_900s"]
    if "taker_trend_10s_vr20_imb85_long" in need:
        kn = compute_kansan_asymmetric(chunk)
        out["taker_trend_10s_vr20_imb85_long"] = kn["taker_trend_10s_vr20_imb85_long"]
    missing = need - set(out)
    if missing:
        raise RuntimeError(f"missing features: {sorted(missing)}")
    return out


def trade_to_ledger_row(tr: ClosedTrade) -> Dict[str, Any]:
    ts = datetime.fromtimestamp(tr.exit_ts, tz=JST).isoformat()
    return {
        "ts_jst": ts,
        "strategy_id": tr.strategy_id,
        "feature": tr.feature,
        "horizon_s": tr.horizon_s,
        "profile": tr.profile,
        "side": tr.side,
        "entry_ts": tr.entry_ts,
        "exit_ts": tr.exit_ts,
        "entry_px": tr.entry_px,
        "exit_px": tr.exit_px,
        "pnl_bp": tr.pnl_bp,
        "hold_s": tr.hold_s,
        "exit_kind": tr.exit_kind,
        "mfe_bp": round(float(tr.mfe_bp), 2),
        "mae_bp": round(float(tr.mae_bp), 2),
        "sim_model": SIM_MODEL,
        "sim_model_version": SIM_MODEL_VERSION,
        "force_cross_slip_bp": FORCE_CROSS_SLIP_BP,
        "code_tag": current_code_tag(),
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
    }


def append_trades(ledger: Path, trades: List[ClosedTrade]) -> int:
    if not trades:
        return 0
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.open("a", encoding="utf-8") as f:
        for tr in trades:
            f.write(json.dumps(trade_to_ledger_row(tr), ensure_ascii=False) + "\n")
    return len(trades)


def write_heartbeat(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def find_start_index(chunk: TapeChunk, last_wall_ms: int) -> int:
    """First index with wall_ms > last_wall_ms. 0 on cold start uses warmup skip."""
    if last_wall_ms <= 0:
        # Cold start: skip history except last ~2 minutes so we don't backfill spam.
        if chunk.n <= 0:
            return 0
        cutoff = int(chunk.wall_ms[-1]) - 120_000
        idx = int(np.searchsorted(chunk.wall_ms, cutoff, side="right"))
        return max(0, min(idx, chunk.n - 1))
    idx = int(np.searchsorted(chunk.wall_ms, int(last_wall_ms), side="right"))
    return max(0, min(idx, chunk.n))
