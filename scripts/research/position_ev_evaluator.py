#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified Position EV Evaluator — SHADOW-only 3-exit profile adjudicator.

Never alters DRYRUN flatten/entry. Logs trajectories only.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
JST = timezone(timedelta(hours=9))
TRAJ_PATH = ROOT / "data" / "audit" / "position_ev_trajectories.jsonl"
LUT_PATH = ROOT / "data" / "config" / "position_ev_3exits_lut.json"
ROTATE_BYTES = 100 * 1024 * 1024
HARDSTOP_BP = 4.0
PRIOR = 5.0

EXIT_PROF_UNIFIED_MM = "EXIT_PROF_UNIFIED_MM"
EXIT_PROF_TF_TREND = "EXIT_PROF_TF_TREND"
EXIT_PROF_TF_REVERSAL = "EXIT_PROF_TF_REVERSAL"
ACTION_HOLD = "HOLD"
ACTION_FLATTEN_SOFT = "FLATTEN_SOFT"
ACTION_FLATTEN_HARD = "FLATTEN_HARD"

_LOCK = threading.Lock()
_DISABLED = os.environ.get("DISABLE_POSITION_EV", "").strip() == "1"


def _safe(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        if not math.isfinite(x):
            return default
        return x
    except Exception:
        return default


def _ts_jst(ts: Optional[float] = None) -> str:
    t = float(ts if ts is not None else time.time())
    return datetime.fromtimestamp(t, JST).isoformat()


def _rotate_if_needed(path: Path) -> None:
    try:
        if path.exists() and path.stat().st_size >= ROTATE_BYTES:
            bak = path.with_suffix(path.suffix + ".1")
            if bak.exists():
                bak.unlink()
            os.replace(path, bak)
    except Exception:
        pass


def append_traj(row: Dict[str, Any], path: Path = TRAJ_PATH) -> None:
    if _DISABLED:
        return
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate_if_needed(path)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(row, ensure_ascii=False) + "\n")


def side_sign(side: str) -> float:
    return 1.0 if str(side or "BUY").upper() in ("BUY", "LONG", "B") else -1.0


def hold_bin(hold_sec: float) -> int:
    h = float(hold_sec)
    if h < 15:
        return 0
    if h < 30:
        return 1
    if h < 60:
        return 2
    if h < 180:
        return 3
    return 4


def unreal_bin(u: float) -> int:
    # -inf..-4 | -4..-1 | -1..+1 | +1..+4 | +4..
    if u <= -4.0:
        return 0
    if u <= -1.0:
        return 1
    if u < 1.0:
        return 2
    if u < 4.0:
        return 3
    return 4


def dd_bin(dd: float) -> int:
    if dd < 1.0:
        return 0
    if dd < 3.0:
        return 1
    return 2


def align_bin(x: float) -> int:
    if x < -0.1:
        return 0  # against
    if x > 0.1:
        return 2  # with
    return 1


def cell_key(hb: int, ub: int, db: int, ab: int) -> str:
    return f"{hb}:{ub}:{db}:{ab}"


@dataclass
class LiveFeatures:
    ofi_1s: float = 0.0
    wobi_l1: float = 0.0
    cancel_velocity_qty_1s: float = 0.0
    book_replenish_ratio: float = 0.5
    bid_depth_decay_1s: float = 0.0
    ask_depth_decay_1s: float = 0.0
    spread_bp: float = 0.0
    mid: float = 0.0
    bb: float = 0.0
    ba: float = 0.0


def extract_live_features(
    *,
    m: Optional[Dict[str, Any]] = None,
    flow: Optional[Dict[str, Any]] = None,
    bb: float = 0.0,
    ba: float = 0.0,
    mid: float = 0.0,
    extras: Optional[Dict[str, Any]] = None,
) -> LiveFeatures:
    m = m or {}
    flow = flow or {}
    ex = extras or {}
    spread = ((ba - bb) / mid * 1e4) if mid > 0 and ba > bb else _safe(ex.get("spread_bp"))
    ofi = _safe(m.get("recent_ofi") or m.get("ofi") or ex.get("ofi_1s"))
    wobi = _safe(m.get("wobi") or m.get("wobi_l1") or ex.get("wobi_l1"))
    cancel = abs(_safe(flow.get("cancel_spread") or ex.get("cancel_velocity_qty_1s")))
    replen = _safe(flow.get("own_refill_ratio") or ex.get("book_replenish_ratio"), 0.5)
    return LiveFeatures(
        ofi_1s=ofi,
        wobi_l1=wobi,
        cancel_velocity_qty_1s=cancel,
        book_replenish_ratio=replen,
        bid_depth_decay_1s=_safe(ex.get("bid_depth_decay_1s")),
        ask_depth_decay_1s=_safe(ex.get("ask_depth_decay_1s")),
        spread_bp=spread,
        mid=float(mid),
        bb=float(bb),
        ba=float(ba),
    )


def state_vector(
    *,
    side: str,
    hold_sec: float,
    unrealized_pnl_bp: float,
    mfe_bp: float,
    mae_bp: float,
    live: LiveFeatures,
) -> Dict[str, Any]:
    sgn = side_sign(side)
    dd = max(0.0, float(mfe_bp) - float(unrealized_pnl_bp))
    live_ofi_align = sgn * float(live.ofi_1s)
    live_wobi_align = sgn * float(live.wobi_l1)
    # support wall decay: own-side depth decay (BUY→bid, SELL→ask)
    own_decay = live.bid_depth_decay_1s if sgn > 0 else live.ask_depth_decay_1s
    support_wall_decay = max(0.0, -float(own_decay))
    cancel_spike_active = (
        float(live.cancel_velocity_qty_1s) >= 0.05
        and float(live.book_replenish_ratio) <= 0.30
    )
    wall_collapsed = bool(
        (support_wall_decay >= 0.25 and cancel_spike_active)
        or (live_wobi_align <= -0.25 and support_wall_decay >= 0.15)
        or (float(live.book_replenish_ratio) <= 0.20 and float(live.cancel_velocity_qty_1s) >= 0.08)
    )
    return {
        "hold_sec": float(hold_sec),
        "unrealized_pnl_bp": float(unrealized_pnl_bp),
        "mfe_bp": float(mfe_bp),
        "mae_bp": float(mae_bp),
        "drawdown_from_mfe_bp": float(dd),
        "live_ofi_align": float(live_ofi_align),
        "live_wobi_align": float(live_wobi_align),
        "support_wall_decay": float(support_wall_decay),
        "cancel_spike_active": bool(cancel_spike_active),
        "wall_collapsed": bool(wall_collapsed),
        "hold_bin": hold_bin(hold_sec),
        "unreal_bin": unreal_bin(unrealized_pnl_bp),
        "dd_bin": dd_bin(dd),
        "align_bin": align_bin(live_ofi_align),
    }


def load_lut(path: Path = LUT_PATH) -> Dict[str, Any]:
    if not path.exists():
        return {"table": {}, "prior": PRIOR}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"table": {}, "prior": PRIOR}


def lookup_cont_ev_p(
    state: Dict[str, Any], lut: Dict[str, Any]
) -> Tuple[float, float]:
    """Bayes-smoothed cont_ev_bp and p_hardstop from LUT cell."""
    table = lut.get("table") or {}
    ck = cell_key(
        int(state["hold_bin"]),
        int(state["unreal_bin"]),
        int(state["dd_bin"]),
        int(state["align_bin"]),
    )
    cell = table.get(ck) or {}
    prior = float(lut.get("prior") or PRIOR)
    # defaults: mild mean-reversion toward 0, p from unrealized depth
    default_p = _clip01(0.15 + 0.12 * max(0.0, -float(state["unrealized_pnl_bp"])) / HARDSTOP_BP)
    if not cell:
        # heuristic fallback (observe-only)
        cont = -0.15 * float(state["drawdown_from_mfe_bp"]) + 0.10 * float(state["live_ofi_align"]) * 10.0
        if state.get("wall_collapsed"):
            cont -= 1.5
            default_p = min(0.95, default_p + 0.25)
        return float(cont), float(default_p)
    n = float(cell.get("n") or 0.0)
    cont = float(cell.get("cont_ev_bp") or 0.0)
    p = float(cell.get("p_hardstop") or default_p)
    # already smoothed at build; still clamp
    return float(cont), _clip01(p)


def _clip01(x: float) -> float:
    if x < 0.0:
        return 0.0
    if x > 1.0:
        return 1.0
    return float(x)


def adjudicate_unified_mm(state: Dict[str, Any], cont_ev_bp: float, p_hardstop: float) -> str:
    """Exit①: noise-tolerant — HARD only on extreme collapse after 20s."""
    if float(state["hold_sec"]) >= 20.0 and bool(state.get("wall_collapsed")) and cont_ev_bp < -2.0:
        return ACTION_FLATTEN_HARD
    return ACTION_HOLD


def adjudicate_tf_trend(state: Dict[str, Any], cont_ev_bp: float, p_hardstop: float) -> str:
    """Exit②: two-stage EV — SOFT if cont_ev<0 after 15s; HARD on hazard."""
    if bool(state.get("wall_collapsed")) or p_hardstop >= 0.60:
        return ACTION_FLATTEN_HARD
    if float(state["hold_sec"]) >= 15.0 and cont_ev_bp < 0.0:
        return ACTION_FLATTEN_SOFT
    return ACTION_HOLD


def adjudicate_tf_reversal(state: Dict[str, Any], cont_ev_bp: float, p_hardstop: float) -> str:
    """Exit③: wait for bounce — only HARD if p_hardstop extreme after 60s."""
    if float(state["hold_sec"]) >= 60.0 and p_hardstop >= 0.75:
        return ACTION_FLATTEN_HARD
    return ACTION_HOLD


PROFILE_FN = {
    EXIT_PROF_UNIFIED_MM: adjudicate_unified_mm,
    EXIT_PROF_TF_TREND: adjudicate_tf_trend,
    EXIT_PROF_TF_REVERSAL: adjudicate_tf_reversal,
}


def flatten_px(side: str, bb: float, ba: float, mode: str) -> float:
    """never MARKET: SOFT=passive opposite best; HARD=cross unfavorable."""
    exit_side = "SELL" if str(side).upper() == "BUY" else "BUY"
    if mode == ACTION_FLATTEN_SOFT:
        return ba if exit_side == "SELL" else bb
    # HARD
    return bb if exit_side == "SELL" else ba


def pnl_at_px(side: str, entry_px: float, exit_px: float) -> float:
    if entry_px <= 0 or exit_px <= 0:
        return 0.0
    if str(side).upper() == "BUY":
        return (exit_px - entry_px) / entry_px * 1e4
    return (entry_px - exit_px) / entry_px * 1e4


@dataclass
class OpenPosTrack:
    source: str
    strategy_id: str
    group: str  # UNIFIED / TF_TREND / TF_REVERSAL
    side: str
    entry_px: float
    entry_t: float
    mfe_bp: float = 0.0
    mae_bp: float = 0.0
    first_fire: Dict[str, Optional[Dict[str, Any]]] = field(
        default_factory=lambda: {
            EXIT_PROF_UNIFIED_MM: None,
            EXIT_PROF_TF_TREND: None,
            EXIT_PROF_TF_REVERSAL: None,
        }
    )
    tick_n: int = 0


class PositionEV_Evaluator:
    """Process-global SHADOW observer for open positions."""

    def __init__(self, lut_path: Path = LUT_PATH, traj_path: Path = TRAJ_PATH) -> None:
        self.lut_path = Path(lut_path)
        self.traj_path = Path(traj_path)
        self._lut = load_lut(self.lut_path)
        self._open: Dict[str, OpenPosTrack] = {}
        self._lut_mtime: float = 0.0

    def _key(self, source: str, strategy_id: str) -> str:
        return f"{source}|{strategy_id}"

    def reload_lut_if_needed(self) -> None:
        try:
            if self.lut_path.exists():
                mt = self.lut_path.stat().st_mtime
                if mt != self._lut_mtime:
                    self._lut = load_lut(self.lut_path)
                    self._lut_mtime = mt
        except Exception:
            pass

    def on_fill(
        self,
        *,
        source: str,
        strategy_id: str,
        side: str,
        entry_px: float,
        now: Optional[float] = None,
        group: Optional[str] = None,
    ) -> None:
        if _DISABLED:
            return
        g = group or infer_group(source, strategy_id)
        self._open[self._key(source, strategy_id)] = OpenPosTrack(
            source=source,
            strategy_id=strategy_id,
            group=g,
            side=side.upper(),
            entry_px=float(entry_px),
            entry_t=float(now if now is not None else time.time()),
        )

    def on_close(self, *, source: str, strategy_id: str) -> None:
        self._open.pop(self._key(source, strategy_id), None)

    def on_tick(
        self,
        *,
        source: str,
        strategy_id: str,
        mid: float,
        now: Optional[float] = None,
        live: Optional[LiveFeatures] = None,
        mfe_bp: Optional[float] = None,
        mae_bp: Optional[float] = None,
        group: Optional[str] = None,
        bb: float = 0.0,
        ba: float = 0.0,
        m: Optional[Dict[str, Any]] = None,
        flow: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """SHADOW evaluate — never returns orders; logs trajectory only."""
        if _DISABLED:
            return None
        self.reload_lut_if_needed()
        k = self._key(source, strategy_id)
        tr = self._open.get(k)
        ts = float(now if now is not None else time.time())
        if tr is None:
            return None
        if group:
            tr.group = group
        live_f = live or extract_live_features(m=m, flow=flow, bb=bb, ba=ba, mid=mid)
        if live_f.mid <= 0:
            live_f.mid = float(mid)
        if live_f.bb <= 0 and bb > 0:
            live_f.bb = bb
        if live_f.ba <= 0 and ba > 0:
            live_f.ba = ba

        unreal = pnl_at_px(tr.side, tr.entry_px, float(mid))
        if mfe_bp is not None:
            tr.mfe_bp = float(mfe_bp)
        else:
            tr.mfe_bp = max(tr.mfe_bp, unreal)
        if mae_bp is not None:
            # mae stored as adverse magnitude (positive) or signed — normalize signed min
            mae_v = float(mae_bp)
            if mae_v > 0 and unreal >= 0:
                tr.mae_bp = min(tr.mae_bp, -abs(mae_v)) if tr.mae_bp < 0 else -abs(mae_v)
            else:
                tr.mae_bp = min(tr.mae_bp, mae_v if mae_v < 0 else -abs(mae_v))
        else:
            tr.mae_bp = min(tr.mae_bp, unreal)

        hold = max(0.0, ts - tr.entry_t)
        st = state_vector(
            side=tr.side,
            hold_sec=hold,
            unrealized_pnl_bp=unreal,
            mfe_bp=tr.mfe_bp,
            mae_bp=tr.mae_bp,
            live=live_f,
        )
        cont_ev, p_hs = lookup_cont_ev_p(st, self._lut)
        # wall from state
        wall = bool(st["wall_collapsed"])
        decisions = {}
        for prof, fn in PROFILE_FN.items():
            act = fn(st, cont_ev, p_hs)
            decisions[prof] = act
            if act != ACTION_HOLD and tr.first_fire.get(prof) is None:
                px = flatten_px(tr.side, live_f.bb or mid, live_f.ba or mid, act)
                tr.first_fire[prof] = {
                    "ts": ts,
                    "ts_jst": _ts_jst(ts),
                    "action": act,
                    "mid": float(mid),
                    "flatten_px": float(px),
                    "unrealized_pnl_bp": float(unreal),
                    "cont_ev_bp": float(cont_ev),
                    "p_hardstop": float(p_hs),
                    "hold_sec": float(hold),
                }

        tr.tick_n += 1
        row = {
            "event": "POS_EV_TICK",
            "ts_jst": _ts_jst(ts),
            "ts_unix": ts,
            "source": tr.source,
            "strategy_id": tr.strategy_id,
            "group": tr.group,
            "side": tr.side,
            "entry_px": tr.entry_px,
            "mid": float(mid),
            "hold_sec": hold,
            "unrealized_pnl_bp": unreal,
            "mfe_bp": tr.mfe_bp,
            "mae_bp": tr.mae_bp,
            "drawdown_from_mfe_bp": st["drawdown_from_mfe_bp"],
            "live_ofi_align": st["live_ofi_align"],
            "live_wobi_align": st["live_wobi_align"],
            "support_wall_decay": st["support_wall_decay"],
            "cancel_spike_active": st["cancel_spike_active"],
            "cont_ev_bp": round(cont_ev, 6),
            "p_hardstop": round(p_hs, 6),
            "wall_collapsed": wall,
            "decisions": decisions,
            "cell": cell_key(st["hold_bin"], st["unreal_bin"], st["dd_bin"], st["align_bin"]),
            "tick_n": tr.tick_n,
            "governance": {
                "WIRE": WIRE,
                "ENFORCE": ENFORCE,
                "LIVE": LIVE,
                "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            },
        }
        # throttle: log every tick but trajectory file may be large — still required
        append_traj(row, self.traj_path)
        return {
            "cont_ev_bp": cont_ev,
            "p_hardstop": p_hs,
            "wall_collapsed": wall,
            "decisions": decisions,
            "state": st,
            "first_fire": {k: dict(v) if v else None for k, v in tr.first_fire.items()},
        }

    def snapshot_first_fires(self, source: str, strategy_id: str) -> Dict[str, Any]:
        tr = self._open.get(self._key(source, strategy_id))
        if tr is None:
            return {}
        return {k: dict(v) if v else None for k, v in tr.first_fire.items()}


def infer_group(source: str, strategy_id: str) -> str:
    sid = str(strategy_id or "").upper()
    src = str(source or "").upper()
    if "OVERHEAT" in sid or "STALL" in sid or "REVERSAL" in sid or "BB_REENTRY" in sid:
        return "TF_REVERSAL"
    if src.startswith("TF") or "TF_" in sid or "BREAKOUT" in sid or "TAKER_TREND" in sid or "REGIME_FLOW" in sid:
        return "TF_TREND"
    return "UNIFIED"


def default_profile_for_group(group: str) -> str:
    g = str(group or "UNIFIED").upper()
    if g == "TF_REVERSAL":
        return EXIT_PROF_TF_REVERSAL
    if g == "TF_TREND":
        return EXIT_PROF_TF_TREND
    return EXIT_PROF_UNIFIED_MM


_GLOBAL: Optional[PositionEV_Evaluator] = None


def get_position_ev_evaluator() -> PositionEV_Evaluator:
    global _GLOBAL
    if _GLOBAL is None:
        _GLOBAL = PositionEV_Evaluator()
    return _GLOBAL
