#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MS1 EXIT_LEAD V2O3 — shadow crash lead (WIRE=NO · Economic_PASS=NO).

Loads thresholds from exit_leading_features.json (LONG composite_v2o3).
Scores mirror mine_exit_leading_features.py:
  score_cancel_asym = cancel_bid − cancel_ask  (tick-to-tick board flow)
  score_neg_micro   = −micro_skew_bp
  score_t01_skew    = −micro_skew_bp  (identical in mining; kept for gate parity)

Cadence note: mining used ~100ms rolls; dryrun ticks (~1s) use last-interval
cancel flow. Same sign/definition, coarser window.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_FEATURES_PATH = Path(
    "/home/azureuser/antigravity/data/mm_research/ms1_wobi_live/exit_leading_features.json"
)
COOLDOWN_S = 5.0
SLIP_TAKER_BP = 1.0


@dataclass(frozen=True)
class V2O3Spec:
    name: str
    features: Tuple[str, ...]
    thresholds: Tuple[float, ...]
    recall: float
    fpr: float

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "features": list(self.features),
            "thresholds": list(self.thresholds),
            "recall": self.recall,
            "fpr": self.fpr,
        }


def load_long_v2o3(path: Optional[Path] = None) -> V2O3Spec:
    p = Path(path) if path else DEFAULT_FEATURES_PATH
    raw = json.loads(p.read_text(encoding="utf-8"))
    block = (raw.get("long_adverse") or {}).get("composite_v2o3") or {}
    feats = tuple(str(x) for x in (block.get("features") or []))
    thrs = tuple(float(x) for x in (block.get("thresholds") or []))
    if len(feats) != 3 or len(thrs) != 3:
        raise ValueError(f"LONG V2O3 missing/invalid in {p}: {block}")
    return V2O3Spec(
        name=str(block.get("name") or "EXIT_LEAD_LONG_V2O3"),
        features=feats,
        thresholds=thrs,
        recall=float(block.get("recall") or 0.0),
        fpr=float(block.get("fpr") or 0.0),
    )


def micro_skew_bp(bb: float, ba: float, bb_sz: float, ba_sz: float) -> float:
    if bb <= 0 or ba <= bb:
        return 0.0
    mid = 0.5 * (bb + ba)
    if mid <= 0:
        return 0.0
    micro = (bb * ba_sz + ba * bb_sz) / (bb_sz + ba_sz + 1e-12)
    return (micro - mid) / mid * 1e4


def _side_cancel(prev: Dict[float, float], curr: Dict[float, float]) -> float:
    """Size removed at overlapping price levels (cancel proxy)."""
    total = 0.0
    for px, sz in prev.items():
        now = curr.get(px, 0.0)
        if now < sz:
            total += sz - now
    return total


def scores_from_book(
    *,
    bb: float,
    ba: float,
    bb_sz: float,
    ba_sz: float,
    cancel_bid: float,
    cancel_ask: float,
) -> Dict[str, float]:
    skew = micro_skew_bp(bb, ba, bb_sz, ba_sz)
    neg = -skew
    return {
        "score_cancel_asym": float(cancel_bid) - float(cancel_ask),
        "score_neg_micro": neg,
        "score_t01_skew": neg,
        "micro_skew_bp": skew,
    }


def v2o3_fires(scores: Dict[str, float], spec: V2O3Spec) -> Tuple[bool, str]:
    parts: List[str] = []
    for feat, thr in zip(spec.features, spec.thresholds):
        val = float(scores.get(feat) or 0.0)
        ok = val >= thr
        parts.append(f"{feat}={val:.4f}>={thr:.4f}:{int(ok)}")
        if not ok:
            return False, "FAIL " + " ".join(parts)
    return True, "FIRE " + " ".join(parts)


@dataclass
class ExitLeadLongV2O3:
    """Online LONG V2O3 scorer + cooldown."""

    spec: V2O3Spec
    cooldown_s: float = COOLDOWN_S
    _prev_bids: Optional[Dict[float, float]] = None
    _prev_asks: Optional[Dict[float, float]] = None
    _last_fire_t: float = 0.0
    n_updates: int = 0
    n_fires: int = 0
    last_scores: Dict[str, float] = field(default_factory=dict)
    last_reason: str = ""

    @classmethod
    def from_json(cls, path: Optional[Path] = None) -> "ExitLeadLongV2O3":
        return cls(spec=load_long_v2o3(path))

    def update(
        self,
        now: float,
        bids: Dict[float, float],
        asks: Dict[float, float],
    ) -> Dict[str, float]:
        bb = max(bids.keys()) if bids else 0.0
        ba = min(asks.keys()) if asks else 0.0
        bb_sz = float(bids.get(bb, 0.0) or 0.0) if bb > 0 else 0.0
        ba_sz = float(asks.get(ba, 0.0) or 0.0) if ba > 0 else 0.0
        c_bid = c_ask = 0.0
        if self._prev_bids is not None and self._prev_asks is not None:
            c_bid = _side_cancel(self._prev_bids, bids)
            c_ask = _side_cancel(self._prev_asks, asks)
        self._prev_bids = dict(bids)
        self._prev_asks = dict(asks)
        self.n_updates += 1
        self.last_scores = scores_from_book(
            bb=bb, ba=ba, bb_sz=bb_sz, ba_sz=ba_sz, cancel_bid=c_bid, cancel_ask=c_ask
        )
        return self.last_scores

    def update_from_levels(
        self,
        now: float,
        depth_bids: List[Dict[str, float]],
        depth_asks: List[Dict[str, float]],
    ) -> Dict[str, float]:
        bids = {
            float(x["price"]): float(x["size"])
            for x in (depth_bids or [])
            if float(x.get("price") or 0) > 0 and float(x.get("size") or 0) > 0
        }
        asks = {
            float(x["price"]): float(x["size"])
            for x in (depth_asks or [])
            if float(x.get("price") or 0) > 0 and float(x.get("size") or 0) > 0
        }
        return self.update(now, bids, asks)

    def try_fire(self, now: float) -> Tuple[bool, str, Dict[str, float]]:
        scores = dict(self.last_scores)
        ok, why = v2o3_fires(scores, self.spec)
        if not ok:
            self.last_reason = why
            return False, why, scores
        if self._last_fire_t > 0 and (now - self._last_fire_t) < self.cooldown_s:
            why = f"COOLDOWN ({now - self._last_fire_t:.2f}s<{self.cooldown_s:.1f}s) {why}"
            self.last_reason = why
            return False, why, scores
        self._last_fire_t = now
        self.n_fires += 1
        self.last_reason = why
        return True, why, scores

    def snapshot_stats(self) -> Dict[str, Any]:
        return {
            "spec": self.spec.as_dict(),
            "n_updates": self.n_updates,
            "n_fires": self.n_fires,
            "cooldown_s": self.cooldown_s,
            "last_scores": dict(self.last_scores),
            "last_reason": self.last_reason,
        }


def shadow_long_exit_bp(entry_px: float, exit_px: float) -> float:
    if entry_px <= 0 or exit_px <= 0:
        return 0.0
    return (exit_px - entry_px) / entry_px * 1e4


def help_bp(shadow_pnl_bp: float, baseline_pnl_bp: float) -> float:
    return float(shadow_pnl_bp) - float(baseline_pnl_bp)


def help_bp_slip(shadow_pnl_bp: float, baseline_pnl_bp: float, slip_bp: float = SLIP_TAKER_BP) -> float:
    return help_bp(shadow_pnl_bp - float(slip_bp), baseline_pnl_bp)


def summarize_cf(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate closed shadow CF rows (must include help_bp / help_bp_slip)."""
    closed = [r for r in rows if r.get("closed")]
    n = len(closed)
    if n == 0:
        return {
            "n_fire": 0,
            "n_closed": 0,
            "mean_help_bp": None,
            "mean_help_bp_slip": None,
            "false_cut_rate": None,
            "economic_pass": False,
            "note": "no closed CF yet",
        }
    helps = [float(r["help_bp"]) for r in closed]
    slips = [float(r["help_bp_slip"]) for r in closed]
    # false cut: early shadow cut while baseline still finished green and help<0
    false_cuts = sum(
        1
        for r in closed
        if float(r.get("baseline_pnl_bp") or 0.0) > 0.0 and float(r.get("help_bp") or 0.0) < 0.0
    )
    mean_slip = sum(slips) / n
    return {
        "n_fire": int(rows[0].get("n_fire_total") or n) if rows else n,
        "n_closed": n,
        "mean_help_bp": round(sum(helps) / n, 4),
        "mean_help_bp_slip": round(mean_slip, 4),
        "false_cut_rate": round(false_cuts / n, 4),
        "sum_help_bp": round(sum(helps), 4),
        "sum_help_bp_slip": round(sum(slips), 4),
        "economic_pass": False,
        "active_exit_ready": bool(n >= 100 and mean_slip >= 1.0),
        "gate": {"n_fire_min": 100, "mean_help_slip_min_bp": 1.0},
    }
