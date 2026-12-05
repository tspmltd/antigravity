#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Entry EV & Path Observer — POST-frozen features + fill/path outcomes.

Observe-only. Never alters DRYRUN entry/exit/cancel logic.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import uuid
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
DEFAULT_OBS_PATH = ROOT / "data" / "audit" / "entry_ev_observations.jsonl"
ROTATE_BYTES = 100 * 1024 * 1024  # 100MB
MFE_HIT_BP = 5.0
MAE_HIT_BP = -4.0
ZERO_MFE_BP = 0.5
AE_MARKS_S = (1.0, 5.0, 15.0, 30.0)

_LOCK = threading.Lock()
_OBS_PATH = DEFAULT_OBS_PATH
_DISABLED = os.environ.get("DISABLE_ENTRY_EV_OBSERVER", "").strip() == "1"


def set_obs_path(path: Path) -> None:
    global _OBS_PATH
    _OBS_PATH = Path(path)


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


def append_event(row: Dict[str, Any], path: Optional[Path] = None) -> None:
    if _DISABLED:
        return
    p = Path(path) if path is not None else _OBS_PATH
    with _LOCK:
        p.parent.mkdir(parents=True, exist_ok=True)
        _rotate_if_needed(p)
        with p.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(row, ensure_ascii=False) + "\n")


def new_trace_id() -> str:
    return uuid.uuid4().hex


def freeze_post_features(feats: Dict[str, Any]) -> Dict[str, float]:
    """Immutable POST-time feature blob (never mutated after freeze)."""
    keys = (
        "spread_bp",
        "wobi_l1",
        "ofi_1s",
        "ofi_5s",
        "cancel_velocity_qty_1s",
        "book_replenish_ratio",
        "queue_depletion_rate",
        "ret15_bp",
        "ret60_bp",
        "micro_dev_bp",
        # V2 aliases kept explicit for LUT join
        "book_health_score",
        "flow_regime_score",
        "micro_env_score",
        # V3 path-profiler inputs (POST-only)
        "wobi_velocity_1s",
        "bid_depth_decay_1s",
        "ask_depth_decay_1s",
        "taker_trend_10s",
        "vol_ratio_20",
    )
    out: Dict[str, float] = {}
    for k in keys:
        try:
            v = float(feats.get(k, 0.0) or 0.0)
            if not math.isfinite(v):
                v = 0.0
        except Exception:
            v = 0.0
        out[k] = v
    return out


def extract_unified_post_features(
    *,
    m: Dict[str, Any],
    flow: Dict[str, Any],
    bb: float,
    ba: float,
    mid: float,
    mid_hist: Optional[List[Tuple[float, float]]] = None,
    now: Optional[float] = None,
    micro_skew_bp: float = 0.0,
) -> Dict[str, float]:
    """Map UNIFIED live features → EntryEV schema (evaluated at POST)."""
    now_t = float(now if now is not None else time.time())
    spread = ((ba - bb) / mid * 1e4) if mid > 0 else 0.0
    wobi = float(m.get("wobi") or m.get("wobi_l1") or 0.0)
    ofi1 = float(m.get("recent_ofi") or m.get("ofi") or 0.0)
    td5 = float(flow.get("td_5s") or 0.0)
    tot5 = abs(float(flow.get("tb_5s") or 0.0)) + abs(float(flow.get("ta_5s") or 0.0)) + abs(td5)
    ofi5 = td5 / (tot5 + 1e-6) if tot5 > 0 else 0.0
    cancel_v = abs(float(flow.get("cancel_spread") or 0.0))
    replenish = float(flow.get("own_refill_ratio") or 0.5)
    # queue depletion proxy: opposing 200ms taker vs L1 imbalance pressure
    qdep = abs(float(flow.get("tb_200ms") or 0.0) + float(flow.get("ta_200ms") or 0.0))
    micro = float(m.get("micro_dev_bp") or m.get("norm_disloc") or micro_skew_bp or 0.0)
    ret15 = ret60 = 0.0
    if mid_hist:
        ret15 = _ret_from_hist(mid_hist, now_t, 15.0, mid)
        ret60 = _ret_from_hist(mid_hist, now_t, 60.0, mid)
    return freeze_post_features(
        {
            "spread_bp": spread,
            "wobi_l1": wobi,
            "ofi_1s": ofi1,
            "ofi_5s": ofi5,
            "cancel_velocity_qty_1s": cancel_v,
            "book_replenish_ratio": replenish,
            "queue_depletion_rate": qdep,
            "ret15_bp": ret15,
            "ret60_bp": ret60,
            "micro_dev_bp": micro,
        }
    )


def extract_tf_post_features(
    *,
    chunk: Any,
    i: int,
    bb: float,
    ba: float,
    mid: float,
) -> Dict[str, float]:
    """TF tape → EntryEV schema at POST bar i."""
    spread = ((ba - bb) / mid * 1e4) if mid > 0 else 0.0
    bq = float(getattr(chunk, "print_buy_qty", [0])[i] or 0.0)
    sq = float(getattr(chunk, "print_sell_qty", [0])[i] or 0.0)
    ofi1 = (bq - sq) / (bq + sq + 1e-6)
    # 5-bar window
    lo = max(0, i - 4)
    b5 = float(sum(float(getattr(chunk, "print_buy_qty")[j] or 0.0) for j in range(lo, i + 1)))
    s5 = float(sum(float(getattr(chunk, "print_sell_qty")[j] or 0.0) for j in range(lo, i + 1)))
    ofi5 = (b5 - s5) / (b5 + s5 + 1e-6)
    bd = float(getattr(chunk, "bid_depth5", [0])[i] or 0.0)
    ad = float(getattr(chunk, "ask_depth5", [0])[i] or 0.0)
    wobi = (bd - ad) / (bd + ad + 1e-6)
    ret15 = _ret_from_mid_arr(chunk.mid, i, 15)
    ret60 = _ret_from_mid_arr(chunk.mid, i, 60)
    micro = 0.0
    try:
        # micro proxy from depth imbalance * half-spread
        micro = wobi * (spread * 0.5)
    except Exception:
        micro = 0.0
    return freeze_post_features(
        {
            "spread_bp": spread,
            "wobi_l1": wobi,
            "ofi_1s": ofi1,
            "ofi_5s": ofi5,
            "cancel_velocity_qty_1s": 0.0,
            "book_replenish_ratio": 0.5,
            "queue_depletion_rate": bq + sq,
            "ret15_bp": ret15,
            "ret60_bp": ret60,
            "micro_dev_bp": micro,
        }
    )


def _ret_from_hist(
    hist: List[Tuple[float, float]], now: float, lookback_s: float, mid: float
) -> float:
    target = now - lookback_s
    px = None
    for t, m in reversed(hist):
        if t <= target:
            px = m
            break
    if px is None or px <= 0 or mid <= 0:
        return 0.0
    return (mid - px) / px * 1e4


def _ret_from_mid_arr(mid_arr: Any, i: int, lag: int) -> float:
    if i < lag:
        return 0.0
    a = float(mid_arr[i - lag])
    b = float(mid_arr[i])
    if a <= 0 or b <= 0:
        return 0.0
    return (b - a) / a * 1e4


@dataclass
class PathTracker:
    side: str
    entry_px: float
    entry_t: float
    mfe_bp: float = 0.0
    mae_bp: float = 0.0
    hit_mfe5_t: Optional[float] = None
    hit_mae4_t: Optional[float] = None
    ae_marks: Dict[str, Optional[float]] = field(
        default_factory=lambda: {f"ae_{int(s)}s": None for s in AE_MARKS_S}
    )
    _ae_done: Dict[float, bool] = field(default_factory=dict)

    def update(self, now: float, mid: float) -> None:
        if self.entry_px <= 0 or mid <= 0:
            return
        if self.side == "BUY":
            unreal = (mid - self.entry_px) / self.entry_px * 1e4
        else:
            unreal = (self.entry_px - mid) / self.entry_px * 1e4
        self.mfe_bp = max(self.mfe_bp, unreal)
        self.mae_bp = min(self.mae_bp, unreal)
        if self.hit_mfe5_t is None and unreal >= MFE_HIT_BP:
            self.hit_mfe5_t = now
        if self.hit_mae4_t is None and unreal <= MAE_HIT_BP:
            self.hit_mae4_t = now
        age = now - self.entry_t
        for mark in AE_MARKS_S:
            if age >= mark and not self._ae_done.get(mark):
                self.ae_marks[f"ae_{int(mark)}s"] = unreal
                self._ae_done[mark] = True

    def hit_order(self) -> str:
        if self.hit_mfe5_t is not None and (
            self.hit_mae4_t is None or self.hit_mfe5_t <= self.hit_mae4_t
        ):
            return "HIT_MFE_5_FIRST"
        if self.hit_mae4_t is not None and (
            self.hit_mfe5_t is None or self.hit_mae4_t < self.hit_mfe5_t
        ):
            return "HIT_MAE_4_FIRST"
        return "OTHER"

    def zero_mfe(self) -> bool:
        return self.mfe_bp < ZERO_MFE_BP


@dataclass
class OpenTrace:
    trace_id: str
    source: str
    strategy_id: str
    side: str
    post_ts: float
    post_features: Dict[str, float]
    posted: bool
    post_ofi_1s: float
    filled: Optional[bool] = None
    fill_ts: Optional[float] = None
    path: Optional[PathTracker] = None
    # frozen copy — never overwritten after POST
    _frozen: Dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._frozen = dict(self.post_features)


class EntryEvObserver:
    """Per-process observer registry keyed by (source, strategy_id)."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path is not None else DEFAULT_OBS_PATH
        self._open: Dict[str, OpenTrace] = {}  # key = source|strategy
        self._by_trace: Dict[str, OpenTrace] = {}

    def _key(self, source: str, strategy_id: str) -> str:
        return f"{source}|{strategy_id}"

    def on_post(
        self,
        *,
        source: str,
        strategy_id: str,
        side: str,
        features: Dict[str, float],
        posted: bool = True,
        now: Optional[float] = None,
    ) -> str:
        """Record POST_SNAPSHOT with frozen features. Returns trace_id."""
        ts = float(now if now is not None else time.time())
        frozen = freeze_post_features(features)
        # If prior resting post exists without fill, close as unfilled first
        prev = self._open.get(self._key(source, strategy_id))
        if prev is not None and prev.filled is None:
            self.on_fill_result(
                source=source,
                strategy_id=strategy_id,
                filled=False,
                now=ts,
                current_ofi_1s=float(frozen.get("ofi_1s") or 0.0),
            )
        tid = new_trace_id()
        tr = OpenTrace(
            trace_id=tid,
            source=source,
            strategy_id=strategy_id,
            side=side.upper(),
            post_ts=ts,
            post_features=frozen,
            posted=bool(posted),
            post_ofi_1s=float(frozen.get("ofi_1s") or 0.0),
        )
        self._open[self._key(source, strategy_id)] = tr
        self._by_trace[tid] = tr
        v2 = assign_v2_cell(frozen, side)
        # scores for freeze audit (bins only; no future labels)
        frozen["book_health_score"] = float(v2["book_health_bin"])
        frozen["flow_regime_score"] = float(v2["flow_regime_bin"])
        frozen["micro_env_score"] = float(v2["micro_env_bin"])
        # V3 profiler (POST-only factors; SHADOW observe)
        v3: Dict[str, Any] = {}
        try:
            from scripts.research.entry_ev_v3_profiler import profile_post as _v3_profile

            v3 = _v3_profile(frozen, side)
            # flatten scalar factors into freeze for audit (still POST-only)
            for k in (
                "entry_ofi_align",
                "book_decay_pressure",
                "toxic_cancel_exhaustion",
                "regime_trend_vr_imb",
                "toxic_inlet_score",
                "zero_mfe_pred",
                "predicted_entry_ev_bp",
            ):
                if k in v3:
                    try:
                        frozen[k] = float(v3[k])
                    except Exception:
                        pass
        except Exception:
            v3 = {"inlet_class": "NORMAL_INLET", "v3_toxic_gate": False, "lut_version": "v3"}
        tr._frozen = dict(frozen)
        tr.post_features = dict(frozen)
        row = {
            "event": "POST_SNAPSHOT",
            "trace_id": tid,
            "ts_jst": _ts_jst(ts),
            "ts_unix": ts,
            "source": source,
            "strategy_id": strategy_id,
            "side": side.upper(),
            "posted": bool(posted),
            "lut_version": "v3",
            "cell_v2": v2["cell"],
            "inlet_class": v3.get("inlet_class"),
            "v3_toxic_gate": bool(v3.get("v3_toxic_gate")),
            **v2,
            **{k: v3[k] for k in (
                "entry_ofi_align",
                "book_decay_pressure",
                "toxic_cancel_exhaustion",
                "regime_trend_vr_imb",
                "toxic_inlet_score",
                "zero_mfe_pred",
                "predicted_entry_ev_bp",
            ) if k in v3},
            **frozen,
        }
        append_event(row, self.path)
        return tid

    def on_fill_result(
        self,
        *,
        source: str,
        strategy_id: str,
        filled: bool,
        now: Optional[float] = None,
        entry_px: float = 0.0,
        current_ofi_1s: float = 0.0,
        trace_id: Optional[str] = None,
    ) -> Optional[str]:
        ts = float(now if now is not None else time.time())
        tr = None
        if trace_id and trace_id in self._by_trace:
            tr = self._by_trace[trace_id]
        else:
            tr = self._open.get(self._key(source, strategy_id))
        if tr is None:
            return None
        if tr.filled is not None:
            return tr.trace_id
        tr.filled = bool(filled)
        tr.fill_ts = ts
        delay_ms = max(0.0, (ts - tr.post_ts) * 1000.0)
        ofi_delta = float(current_ofi_1s) - float(tr.post_ofi_1s)
        row = {
            "event": "FILL_RESULT",
            "trace_id": tr.trace_id,
            "ts_jst": _ts_jst(ts),
            "ts_unix": ts,
            "source": tr.source,
            "strategy_id": tr.strategy_id,
            "side": tr.side,
            "filled": bool(filled),
            "fill_delay_ms": delay_ms,
            "post_to_fill_ofi_delta": ofi_delta,
            # POST features echoed frozen (anti-contamination audit aid)
            "post_features_frozen": dict(tr._frozen),
        }
        append_event(row, self.path)
        if filled:
            tr.path = PathTracker(side=tr.side, entry_px=float(entry_px), entry_t=ts)
        else:
            # clear open slot
            self._open.pop(self._key(source, strategy_id), None)
        return tr.trace_id

    def on_mark(
        self,
        *,
        source: str,
        strategy_id: str,
        mid: float,
        now: Optional[float] = None,
    ) -> None:
        tr = self._open.get(self._key(source, strategy_id))
        if tr is None or tr.path is None:
            return
        tr.path.update(float(now if now is not None else time.time()), float(mid))

    def on_path_outcome(
        self,
        *,
        source: str,
        strategy_id: str,
        realized_pnl_bp: float,
        now: Optional[float] = None,
        mid: Optional[float] = None,
    ) -> Optional[str]:
        ts = float(now if now is not None else time.time())
        tr = self._open.get(self._key(source, strategy_id))
        if tr is None or tr.path is None:
            return None
        if mid is not None:
            tr.path.update(ts, float(mid))
        hold = max(0.0, ts - tr.path.entry_t)
        ae = tr.path.ae_marks
        row = {
            "event": "PATH_OUTCOME",
            "trace_id": tr.trace_id,
            "ts_jst": _ts_jst(ts),
            "ts_unix": ts,
            "source": tr.source,
            "strategy_id": tr.strategy_id,
            "side": tr.side,
            "mfe_bp": float(tr.path.mfe_bp),
            "mae_bp": float(tr.path.mae_bp),
            "hit_order": tr.path.hit_order(),
            "zero_mfe": bool(tr.path.zero_mfe()),
            "ae_1s": ae.get("ae_1s"),
            "ae_5s": ae.get("ae_5s"),
            "ae_15s": ae.get("ae_15s"),
            "ae_30s": ae.get("ae_30s"),
            "hold_sec": hold,
            "realized_pnl_bp": float(realized_pnl_bp),
            "post_features_frozen": dict(tr._frozen),
        }
        append_event(row, self.path)
        self._open.pop(self._key(source, strategy_id), None)
        return tr.trace_id

    def frozen_features(self, source: str, strategy_id: str) -> Optional[Dict[str, float]]:
        tr = self._open.get(self._key(source, strategy_id))
        if tr is None:
            return None
        return dict(tr._frozen)


# Process-global singleton used by DRYRUN hooks
_GLOBAL: Optional[EntryEvObserver] = None


def get_observer(path: Optional[Path] = None) -> EntryEvObserver:
    global _GLOBAL
    if _GLOBAL is None:
        _GLOBAL = EntryEvObserver(path=path)
    return _GLOBAL


# --- bin helpers for LUT ---
def spread_bin(v: float) -> int:
    if v < 1.0:
        return 0
    if v < 2.0:
        return 1
    return 2


def flow_stability_bin(ofi_1s: float, ofi_5s: float) -> int:
    """0=unstable/flip, 1=weak, 2=aligned stable."""
    if ofi_1s * ofi_5s < 0:
        return 0
    mag = abs(ofi_1s) + abs(ofi_5s)
    if mag < 0.15:
        return 1
    return 2


def book_support_bin(wobi: float, replenish: float, side: str) -> int:
    """0=against, 1=neutral, 2=supportive for entry side."""
    signed = wobi if side.upper() == "BUY" else -wobi
    if signed >= 0.15 and replenish >= 0.4:
        return 2
    if signed <= -0.15:
        return 0
    return 1


def cell_key(spread_b: int, flow_b: int, book_b: int) -> str:
    return f"{spread_b}:{flow_b}:{book_b}"


# --- V2 AGENT-integrated bins (book_health × flow_regime × micro_env) ---
def book_health_bin(
    cancel_velocity_qty_1s: float,
    book_replenish_ratio: float,
    queue_depletion_rate: float,
) -> int:
    """0=collapsed, 1=mixed, 2=healthy (Axis A)."""
    cancel = float(cancel_velocity_qty_1s or 0.0)
    replen = float(book_replenish_ratio if book_replenish_ratio is not None else 0.5)
    qdep = float(queue_depletion_rate or 0.0)
    collapsed = (cancel >= 0.05 and replen <= 0.25) or (qdep >= 0.05 and replen <= 0.3)
    healthy = cancel < 0.02 and replen >= 0.45 and qdep < 0.02
    if collapsed:
        return 0
    if healthy:
        return 2
    return 1


def flow_regime_bin(ofi_1s: float, ofi_5s: float, wobi_l1: float, side: str) -> int:
    """0=opposing/weak, 1=mild, 2=strong aligned (Axis B; taker_trend/vr/imb proxy)."""
    o1 = float(ofi_1s or 0.0)
    o5 = float(ofi_5s or 0.0)
    w = float(wobi_l1 or 0.0)
    signed_w = w if side.upper() == "BUY" else -w
    signed_o = o1 if side.upper() == "BUY" else -o1
    if o1 * o5 < 0 and abs(o1) > 0.05:
        return 0
    # strong: aligned ofi + supportive wobi (imb85-like)
    if signed_o >= 0.15 and signed_w >= 0.20 and o1 * o5 >= 0:
        return 2
    if abs(o1) + abs(o5) < 0.10:
        return 1
    if signed_o > 0 and signed_w >= 0:
        return 1
    return 0


def micro_env_bin(spread_bp: float, micro_dev_bp: float) -> int:
    """0=stressed wide, 1=mid, 2=tight/clean (Axis C)."""
    sp = float(spread_bp or 0.0)
    md = abs(float(micro_dev_bp or 0.0))
    if sp >= 2.5 or md >= 1.0:
        return 0
    if sp < 1.2 and md < 0.35:
        return 2
    return 1


def cell_key_v2(book_h: int, flow_r: int, micro_e: int) -> str:
    return f"v2:{book_h}:{flow_r}:{micro_e}"


def assign_v2_cell(feats: Dict[str, Any], side: str) -> Dict[str, Any]:
    bh = book_health_bin(
        float(feats.get("cancel_velocity_qty_1s") or 0.0),
        float(feats.get("book_replenish_ratio") if feats.get("book_replenish_ratio") is not None else 0.5),
        float(feats.get("queue_depletion_rate") or 0.0),
    )
    fr = flow_regime_bin(
        float(feats.get("ofi_1s") or 0.0),
        float(feats.get("ofi_5s") or 0.0),
        float(feats.get("wobi_l1") or 0.0),
        side,
    )
    me = micro_env_bin(
        float(feats.get("spread_bp") or 0.0),
        float(feats.get("micro_dev_bp") or 0.0),
    )
    return {
        "book_health_bin": bh,
        "flow_regime_bin": fr,
        "micro_env_bin": me,
        "cell": cell_key_v2(bh, fr, me),
    }
