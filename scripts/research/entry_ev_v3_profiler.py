#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Entry_EV_Path_Profiler_V3 — AGENT factors × path (zero_mfe / hit_order).

POST-frozen features only. Observe-only SHADOW.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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
PARAMS_PATH = ROOT / "data" / "config" / "entry_ev_v3_params.json"

# Classification thresholds (defaults; may be overridden by params)
PRIME_EV_BP = 1.5
PRIME_ZERO_MFE = 0.35
TOXIC_EV_BP = -1.0
TOXIC_ZERO_MFE_GATE = 0.75
TOXIC_SCORE_QUANTILE = 0.90  # top 10%
SKIP_RATE_MAX = 0.15
SKIP_RATE_MIN = 0.05

DEFAULT_WEIGHTS = {
    "entry_ofi_align": 0.30,
    "book_decay_pressure": 0.25,
    "toxic_cancel_exhaustion": 0.25,
    "regime_trend_vr_imb": 0.20,
}

# Factor keys used as predictors (POST-only)
FACTOR_KEYS = (
    "entry_ofi_align",
    "book_decay_pressure",
    "toxic_cancel_exhaustion",
    "regime_trend_vr_imb",
)

CLASS_PRIME = "PRIME_INLET"
CLASS_NORMAL = "NORMAL_INLET"
CLASS_TOXIC = "TOXIC_TAIL_VETO"


def _safe(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        if not math.isfinite(x):
            return default
        return x
    except Exception:
        return default


def _clip01(x: float) -> float:
    if x < 0.0:
        return 0.0
    if x > 1.0:
        return 1.0
    return float(x)


def side_sign(side: str) -> float:
    s = str(side or "BUY").upper()
    return 1.0 if s in ("BUY", "LONG", "B") else -1.0


def factor_entry_ofi_align(feats: Dict[str, Any], side: str) -> float:
    """Factor 1: signed ofi alignment with entry direction. Negative = adverse flow."""
    sgn = side_sign(side)
    ofi1 = _safe(feats.get("ofi_1s"))
    ofi5 = _safe(feats.get("ofi_5s"))
    # inner product of direction with (ofi_1s, ofi_5s)
    align = sgn * (0.6 * ofi1 + 0.4 * ofi5)
    return float(align)


def factor_book_decay_pressure(feats: Dict[str, Any], side: str) -> float:
    """Factor 2: adverse book decay / wobi velocity (higher = more toxic)."""
    sgn = side_sign(side)
    wobi_v = _safe(feats.get("wobi_velocity_1s"))
    # for BUY, adverse if bid depth decays (negative decay) or wobi falls
    bid_decay = _safe(feats.get("bid_depth_decay_1s"))
    ask_decay = _safe(feats.get("ask_depth_decay_1s"), bid_decay)
    own_decay = bid_decay if sgn > 0 else ask_decay
    # adverse pressure: -sgn*wobi_v (wobi falling against long) + (-own_decay)
    pressure = (-sgn * wobi_v) * 5.0 + max(0.0, -own_decay) * 3.0
    # also fold queue depletion as depth-evaporation proxy when decay missing
    qdep = _safe(feats.get("queue_depletion_rate"))
    pressure += min(2.0, abs(qdep) * 10.0) * 0.15
    return float(pressure)


def factor_toxic_cancel_exhaustion(feats: Dict[str, Any]) -> float:
    """Factor 3: cancel spike × replenish collapse (physical hollow book)."""
    cancel = max(0.0, _safe(feats.get("cancel_velocity_qty_1s")))
    replen = _safe(feats.get("book_replenish_ratio"), 0.5)
    # high cancel + low replenish → toxic
    cancel_term = min(3.0, cancel * 40.0)
    exhaust = cancel_term * max(0.0, 1.0 - replen)
    return float(exhaust)


def factor_regime_trend_vr_imb(feats: Dict[str, Any], side: str) -> float:
    """Factor 4: taker_trend × vr20 × imb85 regime score (higher = aligned favorable)."""
    sgn = side_sign(side)
    # proxies when raw tape features absent
    trend = _safe(feats.get("taker_trend_10s"))
    if abs(trend) < 1e-12:
        # ofi persistence proxy
        ofi1 = _safe(feats.get("ofi_1s"))
        ofi5 = _safe(feats.get("ofi_5s"))
        trend = 0.5 * (ofi1 + ofi5)
    vr20 = _safe(feats.get("vol_ratio_20"), _safe(feats.get("vr20")))
    if abs(vr20) < 1e-12:
        # volume surge proxy from |ofi| + cancel
        vr20 = 1.0 + min(4.0, abs(_safe(feats.get("ofi_1s"))) * 8.0 + max(0.0, _safe(feats.get("cancel_velocity_qty_1s"))) * 20.0)
    imb = _safe(feats.get("wobi_l1"))
    # signed regime: favorable when trend & imb align with side and vr elevated
    signed = sgn * trend
    imb_signed = sgn * imb
    # score in roughly [-2, +2]; positive = favorable regime
    score = (
        math.tanh(signed * 3.0)
        * min(3.0, max(0.0, vr20) / 2.0)
        * (0.5 + 0.5 * max(0.0, imb_signed))
    )
    return float(score)


def compute_raw_factors(feats: Dict[str, Any], side: str) -> Dict[str, float]:
    """POST-only raw factors (no FILL/path labels)."""
    return {
        "entry_ofi_align": factor_entry_ofi_align(feats, side),
        "book_decay_pressure": factor_book_decay_pressure(feats, side),
        "toxic_cancel_exhaustion": factor_toxic_cancel_exhaustion(feats),
        "regime_trend_vr_imb": factor_regime_trend_vr_imb(feats, side),
    }


@dataclass
class V3Params:
    weights: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    # linear zero_mfe logit: P = sigmoid(b0 + sum bi*fi_norm)
    zero_mfe_intercept: float = -0.5
    zero_mfe_coefs: Dict[str, float] = field(
        default_factory=lambda: {
            "entry_ofi_align": -0.8,  # adverse ofi → higher zero_mfe
            "book_decay_pressure": 0.9,
            "toxic_cancel_exhaustion": 1.0,
            "regime_trend_vr_imb": -0.7,
        }
    )
    # EV linear: ev = a0 + sum ai*fi
    ev_intercept: float = 0.0
    ev_coefs: Dict[str, float] = field(
        default_factory=lambda: {
            "entry_ofi_align": 4.0,
            "book_decay_pressure": -3.0,
            "toxic_cancel_exhaustion": -4.0,
            "regime_trend_vr_imb": 3.5,
        }
    )
    # train factor means/stds for optional z-score
    factor_mean: Dict[str, float] = field(default_factory=dict)
    factor_std: Dict[str, float] = field(default_factory=dict)
    toxic_score_threshold: float = 0.90  # absolute score cutoff after train quantile
    prime_ev_bp: float = PRIME_EV_BP
    prime_zero_mfe: float = PRIME_ZERO_MFE
    toxic_ev_bp: float = TOXIC_EV_BP
    toxic_zero_mfe_gate: float = TOXIC_ZERO_MFE_GATE
    toxic_score_quantile: float = TOXIC_SCORE_QUANTILE
    skip_rate_max: float = SKIP_RATE_MAX
    skip_rate_min: float = SKIP_RATE_MIN
    train_n: int = 0
    built_jst: str = ""
    governance: Dict[str, Any] = field(
        default_factory=lambda: {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        }
    )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "V3Params":
        p = cls()
        for k, v in (d or {}).items():
            if hasattr(p, k) and k != "governance":
                setattr(p, k, v)
        return p


def _sigmoid(x: float) -> float:
    if x >= 30:
        return 1.0
    if x <= -30:
        return 0.0
    return 1.0 / (1.0 + math.exp(-x))


def _z(val: float, mean: float, std: float) -> float:
    if std is None or abs(std) < 1e-12:
        return 0.0
    return (val - mean) / std


def toxic_inlet_score(factors: Dict[str, float], params: V3Params) -> float:
    """0..1 continuous toxic risk from 4 factors (higher = worse inlet)."""
    w = params.weights or DEFAULT_WEIGHTS
    # normalize adverse directions:
    # low entry_ofi_align → toxic; high book_decay → toxic;
    # high cancel_exhaustion → toxic; low regime → toxic
    ofi = factors.get("entry_ofi_align", 0.0)
    decay = factors.get("book_decay_pressure", 0.0)
    cancel = factors.get("toxic_cancel_exhaustion", 0.0)
    regime = factors.get("regime_trend_vr_imb", 0.0)
    # map each to [0,1] toxic contribution via tanh
    t_ofi = _clip01(0.5 - 0.5 * math.tanh(ofi * 2.0))
    t_decay = _clip01(0.5 + 0.5 * math.tanh(decay * 1.5))
    t_cancel = _clip01(0.5 + 0.5 * math.tanh(cancel * 1.5))
    t_regime = _clip01(0.5 - 0.5 * math.tanh(regime * 1.5))
    score = (
        float(w.get("entry_ofi_align", 0.3)) * t_ofi
        + float(w.get("book_decay_pressure", 0.25)) * t_decay
        + float(w.get("toxic_cancel_exhaustion", 0.25)) * t_cancel
        + float(w.get("regime_trend_vr_imb", 0.2)) * t_regime
    )
    # weights may not sum to 1
    wsum = sum(float(w.get(k, 0.0)) for k in FACTOR_KEYS) or 1.0
    return _clip01(score / wsum)


def predict_zero_mfe(factors: Dict[str, float], params: V3Params) -> float:
    """Path-joined zero_mfe probability from toxic score (+ residual linear terms)."""
    score = toxic_inlet_score(factors, params)
    # Primary: map toxic score → zero_mfe via calibrated logit slope
    slope = float(params.zero_mfe_coefs.get("_score_slope", 6.0))
    center = float(params.zero_mfe_coefs.get("_score_center", 0.5))
    x = float(params.zero_mfe_intercept) + slope * (score - center)
    means = params.factor_mean or {}
    stds = params.factor_std or {}
    for k in FACTOR_KEYS:
        zi = _z(float(factors.get(k, 0.0)), float(means.get(k, 0.0)), float(stds.get(k, 1.0)))
        x += float(params.zero_mfe_coefs.get(k, 0.0)) * zi * 0.25
    return _clip01(_sigmoid(x))


def predict_entry_ev_bp(factors: Dict[str, float], params: V3Params) -> float:
    """Conditional entry EV (bp) — score-calibrated so toxic tail < -1bp."""
    score = toxic_inlet_score(factors, params)
    mu = float(params.ev_intercept)
    # α chosen in fit so score≈1 → strongly negative EV
    alpha = float(params.ev_coefs.get("_score_alpha", 8.0))
    x = mu - alpha * (score - 0.5)
    means = params.factor_mean or {}
    stds = params.factor_std or {}
    for k in FACTOR_KEYS:
        zi = _z(float(factors.get(k, 0.0)), float(means.get(k, 0.0)), float(stds.get(k, 1.0)))
        x += float(params.ev_coefs.get(k, 0.0)) * zi * 0.5
    return float(x)


def classify_inlet(
    *,
    toxic_score: float,
    predicted_ev_bp: float,
    zero_mfe_pred: float,
    params: V3Params,
) -> str:
    if (
        predicted_ev_bp >= float(params.prime_ev_bp)
        and zero_mfe_pred < float(params.prime_zero_mfe)
    ):
        return CLASS_PRIME
    if (
        toxic_score >= float(params.toxic_score_threshold)
        and predicted_ev_bp < float(params.toxic_ev_bp)
    ):
        return CLASS_TOXIC
    return CLASS_NORMAL


def profile_post(
    feats: Dict[str, Any],
    side: str,
    params: Optional[V3Params] = None,
) -> Dict[str, Any]:
    """Full V3 profile from POST-frozen features only."""
    p = params or load_params()
    factors = compute_raw_factors(feats, side)
    tscore = toxic_inlet_score(factors, p)
    zpred = predict_zero_mfe(factors, p)
    ev = predict_entry_ev_bp(factors, p)
    cls = classify_inlet(
        toxic_score=tscore, predicted_ev_bp=ev, zero_mfe_pred=zpred, params=p
    )
    gate = (
        cls == CLASS_TOXIC
        and zpred >= float(p.toxic_zero_mfe_gate)
        and ev < float(p.toxic_ev_bp)
    )
    return {
        "factors": factors,
        "entry_ofi_align": factors["entry_ofi_align"],
        "book_decay_pressure": factors["book_decay_pressure"],
        "toxic_cancel_exhaustion": factors["toxic_cancel_exhaustion"],
        "regime_trend_vr_imb": factors["regime_trend_vr_imb"],
        "toxic_inlet_score": round(tscore, 6),
        "zero_mfe_pred": round(zpred, 6),
        "predicted_entry_ev_bp": round(ev, 6),
        "inlet_class": cls,
        "v3_toxic_gate": bool(gate),
        "lut_version": "v3",
    }


def load_params(path: Path = PARAMS_PATH) -> V3Params:
    if path.exists():
        try:
            return V3Params.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            pass
    return V3Params()


def save_params(params: V3Params, path: Path = PARAMS_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = params.to_dict()
    payload["built_jst"] = params.built_jst or datetime.now(JST).isoformat()
    payload["governance"] = {
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _pearson(xs: List[float], ys: List[float]) -> float:
    n = len(xs)
    if n < 3:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx < 1e-12 or dy < 1e-12:
        return 0.0
    return num / (dx * dy)


def fit_params(train_rows: Sequence[Dict[str, Any]]) -> V3Params:
    """Fit means/stds, linear EV and zero_mfe models, toxic quantile threshold."""
    params = V3Params()
    if not train_rows:
        params.built_jst = datetime.now(JST).isoformat()
        return params

    factor_lists: Dict[str, List[float]] = {k: [] for k in FACTOR_KEYS}
    pnls: List[float] = []
    zeros: List[float] = []
    scores: List[float] = []

    for r in train_rows:
        side = str(r.get("side") or "BUY")
        feats = r.get("post_features") or r
        fac = compute_raw_factors(feats, side)
        for k in FACTOR_KEYS:
            factor_lists[k].append(float(fac[k]))
        pnls.append(_safe(r.get("realized_pnl_bp")))
        zm = r.get("zero_mfe")
        if zm is None:
            zm = _safe(r.get("mfe_bp")) < 0.5
        zeros.append(1.0 if zm else 0.0)

    means = {k: (sum(v) / len(v) if v else 0.0) for k, v in factor_lists.items()}
    stds = {}
    for k, v in factor_lists.items():
        if len(v) < 2:
            stds[k] = 1.0
            continue
        m = means[k]
        var = sum((x - m) ** 2 for x in v) / max(1, len(v) - 1)
        stds[k] = math.sqrt(var) if var > 1e-12 else 1.0
    params.factor_mean = means
    params.factor_std = stds

    # univariate correlations → residual coefs
    ev_coefs: Dict[str, float] = {}
    zm_coefs: Dict[str, float] = {}
    for k in FACTOR_KEYS:
        zs = [_z(x, means[k], stds[k]) for x in factor_lists[k]]
        corr_pnl = _pearson(zs, pnls)
        corr_zm = _pearson(zs, zeros)
        ev_coefs[k] = float(corr_pnl) * 3.0
        zm_coefs[k] = float(corr_zm) * 1.0

    params.ev_intercept = sum(pnls) / len(pnls) if pnls else 0.0
    # pnl std for score→EV calibration
    mu = params.ev_intercept
    var = sum((p - mu) ** 2 for p in pnls) / max(1, len(pnls) - 1) if len(pnls) > 1 else 4.0
    pnl_std = math.sqrt(var) if var > 1e-8 else 4.0

    base_zm = sum(zeros) / len(zeros) if zeros else 0.5
    eps = 1e-4
    p0 = min(1 - eps, max(eps, base_zm))
    params.zero_mfe_intercept = math.log(p0 / (1 - p0))

    # toxic scores (weights-only; no circular EV)
    tmp_params = V3Params(
        weights=dict(DEFAULT_WEIGHTS),
        factor_mean=means,
        factor_std=stds,
        ev_coefs=dict(ev_coefs),
        zero_mfe_coefs=dict(zm_coefs),
        ev_intercept=params.ev_intercept,
        zero_mfe_intercept=params.zero_mfe_intercept,
    )
    for r in train_rows:
        side = str(r.get("side") or "BUY")
        feats = r.get("post_features") or r
        fac = compute_raw_factors(feats, side)
        scores.append(toxic_inlet_score(fac, tmp_params))
    scores_sorted = sorted(scores)
    q = float(params.toxic_score_quantile)
    idx = min(len(scores_sorted) - 1, max(0, int(math.floor(q * len(scores_sorted)))))
    thr = float(scores_sorted[idx]) if scores_sorted else 0.9
    params.toxic_score_threshold = thr

    # Calibrate α so EV(thr) ≈ toxic_ev_bp - 0.5  (ensures top-decile can veto)
    # EV = mu - alpha*(score-0.5)  → alpha = (mu - target) / (thr - 0.5)
    target_ev_at_thr = float(params.toxic_ev_bp) - 0.5  # e.g. -1.5
    denom = max(0.05, thr - 0.5)
    alpha = (mu - target_ev_at_thr) / denom
    # also ensure score=1 is at least ~ -2*pnl_std below mean
    alpha = max(alpha, (2.0 * pnl_std) / 0.5)
    ev_coefs["_score_alpha"] = float(alpha)

    # zero_mfe: at thr, want pred ≈ toxic_zero_mfe_gate (0.75)
    # sigmoid(b0 + slope*(thr-center)) = gate → slope = (logit(gate)-b0)/(thr-center)
    gate = float(params.toxic_zero_mfe_gate)
    g = min(1 - eps, max(eps, gate))
    logit_g = math.log(g / (1 - g))
    center = sum(scores) / len(scores) if scores else 0.5
    slope = (logit_g - params.zero_mfe_intercept) / max(0.05, thr - center)
    slope = max(4.0, abs(slope))
    zm_coefs["_score_slope"] = float(slope)
    zm_coefs["_score_center"] = float(center)

    params.ev_coefs = ev_coefs
    params.zero_mfe_coefs = zm_coefs
    params.train_n = len(train_rows)
    params.built_jst = datetime.now(JST).isoformat()
    return params


def apply_skip_rate_cap(
    rows: List[Dict[str, Any]],
    *,
    gate_key: str = "v3_toxic_gate",
    score_key: str = "toxic_inlet_score",
    max_rate: float = SKIP_RATE_MAX,
) -> List[Dict[str, Any]]:
    """Fail-safe: keep at most max_rate skips (worst toxic scores). Mutates copies."""
    n = len(rows)
    if n == 0:
        return []
    budget = int(math.floor(n * float(max_rate)))
    gated = [r for r in rows if r.get(gate_key)]
    gated_sorted = sorted(gated, key=lambda r: float(r.get(score_key) or 0.0), reverse=True)
    keep_ids = {id(r) for r in gated_sorted[:budget]}
    out = []
    for r in rows:
        rr = dict(r)
        if rr.get(gate_key) and id(r) not in keep_ids:
            rr[gate_key] = False
            rr["gate_demoted"] = True
            rr["gate_demote_reason"] = "SKIP_RATE_CAP"
            if rr.get("inlet_class") == CLASS_TOXIC:
                rr["inlet_class"] = CLASS_NORMAL
        out.append(rr)
    return out


def params_nan_inf_count(params: V3Params) -> int:
    bad = 0
    def walk(o: Any) -> None:
        nonlocal bad
        if isinstance(o, dict):
            for v in o.values():
                walk(v)
        elif isinstance(o, (list, tuple)):
            for v in o:
                walk(v)
        elif isinstance(o, float):
            if not math.isfinite(o):
                bad += 1
    walk(params.to_dict())
    return bad
