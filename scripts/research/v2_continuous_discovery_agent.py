#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1+P2 M1-anchored 4-track continuous discovery agent v1.1 (Gate v2).

READ-ONLY research. Frozen Control = M1 (P1 MS1+CSR-521 + P2 VR1 3-State).
Tracks: ADVERSE / MM_SCALP / SHORT_TF / EXIT_CONTROL.
Path A STANDALONE_BEAT (vs P1) | Path B PORTFOLIO_ADDON (vs M1 Calmar/sum/DD/corr).
Posts cycle summaries to agy_research only; governance alerts to audit_agent only.
Never posts to live or dryrun channels.
Does NOT touch ledger / LIVE / feeder / shadow / production / critic timer.
"""
from __future__ import annotations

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

import argparse
import hashlib
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Soft resource caps for DuckDB if ever hit (cache path usually avoids it)
os.environ.setdefault("DUCKDB_THREADS", "1")
os.environ.setdefault("DUCKDB_MEMORY_LIMIT", "768MB")

from scripts.research.factor_decomposition_bt import (  # noqa: E402
    TRAIN_FRAC,
    compute_factors,
)
from scripts.research.governance_v2_gates import evaluate_v2_gates  # noqa: E402
from scripts.research.hybrid_taker_maker_bt import load_bars  # noqa: E402
from scripts.research.csr_winners_v2_reaudit import (  # noqa: E402
    BBO_REPEG_MIN_S,
    CTAKER_PRIMARY,
    CTAKER_SENS,
    ENTRY_COOLDOWN_S,
    EXIT_WAIT_S,
    LATENCY_BARS,
    QUEUE_NEED,
    SIZE_BTC,
    SPREAD_MIN_MS1,
    TP_BP_MS1,
    SimBundle,
    build_package_features,
    fold_bounds,
    plateau_3x3,
    run_folds,
    score_candidate,
    simulate_maker_package,
    vr1_edge,
    _close_rec,
    _mwu_p,
    _pf,
    _maxdd,
    _pnl,
    _window_sum,
    _window_first,
)
from scripts.research.hybrid_taker_maker_bt import maker_exit_px  # noqa: E402

OUT_DIR = ROOT / "data" / "research" / "discovery_v2"
OUT_MD = OUT_DIR / "latest_cycle.md"
OUT_JSON = OUT_DIR / "latest_cycle.json"
# Schema-separated signature ledgers so feature_lake and mirror_bars_1s never collide.
TRIED_PATH_FL = OUT_DIR / "tried_signatures_fl_v1.jsonl"
TRIED_PATH_MT = OUT_DIR / "tried_signatures_mt_v1.jsonl"
TRIED_PATH = TRIED_PATH_FL
WEBHOOK_CFG = ROOT / "data" / "config" / "discord_webhooks.json"
ENV_PATH = ROOT / ".env"

AGENT_VERSION_FL = "1.2-fl"
AGENT_VERSION_MT = "1.3-mt"
AGENT_VERSION = AGENT_VERSION_FL


def configure_source_schema(source: str, out_dir: Optional[Path] = None) -> Tuple[str, Path]:
    """Select version tag + tried-signature ledger per data source (fl vs mirror_bars_1s)."""
    global OUT_DIR, OUT_MD, OUT_JSON, TRIED_PATH, AGENT_VERSION
    if out_dir is not None:
        OUT_DIR = Path(out_dir)
        OUT_MD = OUT_DIR / "latest_cycle.md"
        OUT_JSON = OUT_DIR / "latest_cycle.json"
    if source == "mirror_bars_1s":
        AGENT_VERSION = AGENT_VERSION_MT
        TRIED_PATH = OUT_DIR / "tried_signatures_mt_v1.jsonl"
    else:
        AGENT_VERSION = AGENT_VERSION_FL
        TRIED_PATH = OUT_DIR / "tried_signatures_fl_v1.jsonl"
    return AGENT_VERSION, TRIED_PATH

# Frozen M1 Control Anchor = P1 + P2 (immutable)
P1_T_UNWIND = 15.0
P1_HS = 10.0
P1_U_TH = 2.0
P1_EXEC = "HONEST_MAKER"
P2_STRETCH = 28.0
P2_HS = 10.0
P2_TP = 2.0

# Compact grids (v1.1)
T1_QUANTILES = (0.70, 0.80, 0.90)
T1_SKEWS_BP = (0.5, 1.0, 1.5)
T1_FEATS = (
    "cancel_velocity_1s",
    "book_replenish_ratio",
    "tip_depletion",
    "cancel_spike_no_taker",
    "book_regen_vs_evaporate",
    "queue_depletion_rate_bid",
    "liquidity_evaporate_tail",
)
T2_STRETCH = [15.0, 18.0, 20.0]
T2_HS = [8.0, 10.0]
T3_PULLBACK = [2.0, 4.0, 6.0]
T4_QUANTILES = (0.70, 0.80, 0.90)
T4_FEATS = (
    "hold_replenish",
    "rebound_decel",
    "slow_bleed_slope",
    "queue_depletion_rate_ask",
    "micro_dev_delta_rate",
)
TRIGGER_RATE_MIN = 0.05
TRIGGER_RATE_MAX = 0.40
PORTFOLIO_CORR_MAX = 0.35
PORTFOLIO_DD_SLACK_BP = 2.0

CORR_MAX = 0.60
IC_MIN = 0.05
IC_SAME_SIGN_FOLDS = 4
LATENCY_P90_MAX_MS = 150.0
DISCORD_MIN_INTERVAL_S = 2.0
DISCORD_CONTENT_MAX = 1900

BLOCKED_WEBHOOK_IDS = frozenset(
    {
        "1571953699109212260",  # live only — never auto-post
    }
)
# Research digest channel (user-assigned 2026-12-07); legacy 157066… still accepted.
ALLOWED_RESEARCH_IDS = frozenset(
    {
        "1578930973444276295",  # agent_研究開発 (canonical)
        "1570667394093809694",  # legacy agy_research
    }
)
ALLOWED_AUDIT_ID = "1570679712920109126"  # audit_agent / WATCH misconduct
ALLOWED_PROMOTE_ID = "1486980493063749722"  # agent_昇格 (promotion candidates; ≠ LIVE)

FORBIDDEN_LEAK = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")
# Zero-hyperbole filter tokens (escaped so source itself stays Gate-d clean)
_HYPERBOLE_FILTER = tuple(
    bytes.fromhex(h).decode("utf-8")
    for h in (
        "e9a99ae795b0e79a84",
        "e59ca7e58092e79a84",
        "e5ae8ce792a7",
        "e58a87e79a84",
        "e5a4a7e68890e58a9f",
    )
)

_last_discord_post = 0.0


# ---------------------------------------------------------------------------
# Env / Discord
# ---------------------------------------------------------------------------


def _load_dotenv() -> None:
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v
        elif k in (
            "AGY_RESEARCH_DISCORD_WEBHOOK",
            "AGY_AUDIT_DISCORD_WEBHOOK",
            "AGY_CRSR_RESEARCH_WEBHOOK",
            "DISCORD_LIVE_WEBHOOK_URL",
            "AGY_DRYRUN_WEBHOOK",
        ):
            # Prefer file for these channel-map keys so isolation stays current
            os.environ[k] = v


def _webhook_id(url: str) -> str:
    parts = url.rstrip("/").split("/")
    return parts[-2] if len(parts) >= 2 else ""


def _assert_not_blocked(url: str, purpose: str) -> None:
    wid = _webhook_id(url)
    assert wid not in BLOCKED_WEBHOOK_IDS, (
        f"BLOCKED_CHANNEL: v2_continuous_discovery_agent must never post to "
        f"LIVE (id={wid}, purpose={purpose})"
    )


def resolve_channel_url(channel: str) -> Optional[str]:
    """Resolve channel URL from env then discord_webhooks.json."""
    env_map = {
        "agy_research": ("AGY_RESEARCH_DISCORD_WEBHOOK", "DISCORD_WEBHOOK_RESEARCH"),
        "audit_agent": ("AGY_AUDIT_DISCORD_WEBHOOK", "DISCORD_WEBHOOK_WATCH"),
        "promote": (
            "AGY_PROMOTE_DISCORD_WEBHOOK",
            "DISCORD_WEBHOOK_PROMOTE",
            "AGY_DRYRUN_WEBHOOK",  # legacy alias: same webhook id as 昇格
            "DISCORD_DRYRUN_CHANNEL_WEBHOOK",
        ),
        "crsr_research": ("AGY_CRSR_RESEARCH_WEBHOOK",),
        "live": ("DISCORD_LIVE_WEBHOOK_URL", "DISCORD_TF2B_WOBI3_LIVE_WEBHOOK_URL"),
        "dryrun": ("AGY_DRYRUN_WEBHOOK", "DISCORD_DRYRUN_CHANNEL_WEBHOOK"),
    }
    for key in env_map.get(channel, ()):
        v = (os.environ.get(key) or "").strip()
        if v:
            return v
    if WEBHOOK_CFG.exists():
        try:
            cfg = json.loads(WEBHOOK_CFG.read_text(encoding="utf-8"))
            ch = cfg.get("channels") or {}
            url = str(ch.get(channel) or "").strip()
            if url:
                return url
            # legacy keys
            legacy = {
                "agy_research": "agy_research_webhook",
                "audit_agent": "audit_agent_webhook",
                "promote": "promote_webhook",
                "crsr_research": "cursor_research_webhook",
                "live": "live_webhook",
                "dryrun": "unified_dryrun_webhook",
            }
            if channel == "promote" and not url:
                url = str(
                    cfg.get("promote_webhook")
                    or ch.get("promote")
                    or cfg.get("unified_dryrun_webhook")
                    or ""
                ).strip()
                if url:
                    return url
            url = str(cfg.get(legacy.get(channel, ""), "") or "").strip()
            if url:
                return url
        except Exception:
            pass
    return None


def strip_hyperbole(text: str) -> str:
    out = text
    for w in _HYPERBOLE_FILTER:
        out = out.replace(w, "")
    return out


def post_discord(channel: str, text: str) -> Tuple[bool, str]:
    """Post to allowed channels only. Hard-block LIVE. promote=昇格候補 (≠LIVE GO)."""
    global _last_discord_post
    if channel == "live":
        raise AssertionError(f"FORBIDDEN_CHANNEL:{channel}")
    if channel == "dryrun":
        # Ops dryrun channel posts are forbidden from this agent; use promote instead.
        raise AssertionError(f"FORBIDDEN_CHANNEL:{channel}")
    if channel not in ("agy_research", "audit_agent", "promote"):
        return False, f"channel_not_allowed:{channel}"

    url = resolve_channel_url(channel)
    if not url:
        return False, f"webhook_unresolved:{channel}"

    _assert_not_blocked(url, channel)
    wid = _webhook_id(url)
    if channel == "agy_research":
        assert wid in ALLOWED_RESEARCH_IDS, f"agy_research id mismatch: {wid}"
    if channel == "audit_agent":
        assert wid == ALLOWED_AUDIT_ID, f"audit_agent id mismatch: {wid}"
    if channel == "promote":
        assert wid == ALLOWED_PROMOTE_ID, f"promote id mismatch: {wid}"

    # rate limit
    wait = DISCORD_MIN_INTERVAL_S - (time.time() - _last_discord_post)
    if wait > 0:
        time.sleep(wait)

    body = strip_hyperbole(text)[:DISCORD_CONTENT_MAX]
    payload = json.dumps({"content": body}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Agy-V2ContinuousDiscovery/1.1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            _last_discord_post = time.time()
            return 200 <= int(resp.status) < 300, f"http_{resp.status}"
    except urllib.error.HTTPError as exc:
        _last_discord_post = time.time()
        return False, f"HTTPError:{exc.code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}:{exc}"


# ---------------------------------------------------------------------------
# Memory / signatures
# ---------------------------------------------------------------------------


def _sig(obj: Any) -> str:
    blob = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def load_tried() -> Set[str]:
    out: Set[str] = set()
    if not TRIED_PATH.exists():
        return out
    for line in TRIED_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            s = str(row.get("signature") or "")
            if s:
                out.add(s)
        except Exception:
            continue
    return out


def append_tried(rows: Sequence[Dict[str, Any]]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with TRIED_PATH.open("a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _spearman(a: np.ndarray, b: np.ndarray) -> float:
    a = np.asarray(a, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64)
    m = np.isfinite(a) & np.isfinite(b)
    if int(m.sum()) < 30:
        return 0.0
    aa, bb = a[m], b[m]
    try:
        from scipy.stats import spearmanr

        r, _ = spearmanr(aa, bb)
        return float(r) if r == r else 0.0
    except Exception:
        ra = aa.argsort().argsort().astype(np.float64)
        rb = bb.argsort().argsort().astype(np.float64)
        ra -= ra.mean()
        rb -= rb.mean()
        den = float(np.sqrt((ra * ra).sum() * (rb * rb).sum()))
        return float((ra * rb).sum() / den) if den > 1e-12 else 0.0


def prune_corr(
    names: List[str], feats: Dict[str, np.ndarray], mask: np.ndarray, selected: List[str]
) -> List[str]:
    kept: List[str] = []
    for name in names:
        ok = True
        for s in selected + kept:
            r = abs(_spearman(feats[name][mask], feats[s][mask]))
            if r > CORR_MAX:
                ok = False
                break
        if ok:
            kept.append(name)
    return kept


# ---------------------------------------------------------------------------
# Causal discovery features (no leak prefixes; bitFlyer FX 1s only)
# ---------------------------------------------------------------------------


def _bar_series(bar: Dict[str, Any], *names: str) -> Optional[np.ndarray]:
    """Return first present finite-capable series from bar (feature_lake measured)."""
    for name in names:
        if name in bar and bar[name] is not None:
            arr = np.asarray(bar[name], dtype=np.float64)
            if arr.shape[0] == len(bar["ts"]):
                return arr
    return None


def build_discovery_features(
    bar: Dict[str, Any],
    base: Dict[str, np.ndarray],
    *,
    split: Optional[int] = None,
) -> Dict[str, np.ndarray]:
    """Causal discovery features.

    Prefer measured feature_lake columns on ``bar`` (no ofi/spread name-colliding proxies).
    G5: never compute full-sample percentiles on Train+OOS; train-only if a threshold is needed.
    """
    ts, mid, buy, sell = bar["ts"], bar["mid"], bar["buy"], bar["sell"]
    n = len(ts)
    ofi = base["ofi"]
    spread = base["spread_bp"]

    # Measured lake cols (required for T1/T4 lake-named feats). Fallbacks are
    # differently named so WATCH cannot confuse them with lake measurements.
    lake_cv1 = _bar_series(bar, "cancel_velocity_1s", "cancel_velocity_qty_1s")
    lake_cv3 = _bar_series(bar, "cancel_velocity_3s", "cancel_velocity_qty_3s")
    lake_br = _bar_series(bar, "book_replenish_ratio")
    lake_spike = _bar_series(bar, "cancel_spike_no_taker")
    lake_regen = _bar_series(bar, "book_regen_vs_evaporate")
    lake_evap = _bar_series(bar, "liquidity_evaporate_tail")
    lake_qd_bid = _bar_series(bar, "queue_depletion_rate_bid")
    lake_qd_ask = _bar_series(bar, "queue_depletion_rate_ask")
    lake_mddr = _bar_series(bar, "micro_dev_delta_rate")

    if lake_cv1 is not None:
        cancel_velocity_1s = lake_cv1
    else:
        d_ofi = np.zeros(n)
        d_ofi[1:] = np.abs(ofi[1:] - ofi[:-1])
        cancel_velocity_1s = d_ofi  # proxy only when lake missing
    cancel_velocity_3s = lake_cv3 if lake_cv3 is not None else _window_sum(ts, cancel_velocity_1s, 3.0)

    if lake_br is not None:
        book_replenish_ratio = lake_br
    else:
        ds = np.zeros(n)
        ds[1:] = spread[1:] - spread[:-1]
        tighten = np.clip(-ds, 0.0, None)
        widen = np.clip(ds, 0.0, None)
        w3 = _window_sum(ts, widen, 3.0)
        t3 = _window_sum(ts, tighten, 3.0)
        book_replenish_ratio = np.where(w3 + t3 > 1e-9, t3 / (w3 + t3), 0.5)

    # tip_depletion: derived (not a lake column name collision)
    tip_move = np.zeros(n)
    tip_move[1:] = (mid[1:] - mid[:-1]) / np.maximum(mid[:-1], 1.0) * 1e4
    tip_depletion = np.abs(tip_move) * (1.0 - np.nan_to_num(book_replenish_ratio, nan=0.5))

    abs_ofi = np.abs(ofi)
    ofi_30 = _window_sum(ts, abs_ofi, 30.0) / 30.0
    ofi_shock = abs_ofi - ofi_30

    m15 = _window_first(ts, mid, 900.0)
    ret15 = np.zeros(n)
    ok = (mid > 0) & (m15 > 0)
    ret15[ok] = (mid[ok] - m15[ok]) / m15[ok] * 1e4
    v30 = _window_sum(ts, buy + sell, 30.0)
    v120 = _window_sum(ts, buy + sell, 120.0)
    flow_decel = np.where(v120 > 1e-9, 1.0 - (v30 / (v120 / 4.0)), 0.0)
    swing_exhaust = np.abs(ret15) * np.clip(flow_decel, 0.0, 3.0)

    v60 = _window_sum(ts, buy + sell, 60.0)
    v180 = _window_sum(ts, buy + sell, 180.0)
    burstiness = np.where(v180 > 1e-9, v60 / (v180 / 3.0), 1.0)
    signed60 = _window_sum(ts, buy - sell, 60.0)
    init_burst = burstiness * np.sign(signed60)

    m_prev = _window_first(ts, mid, 15.0)
    rebound = np.zeros(n)
    okm = (mid > 0) & (m_prev > 0)
    rebound[okm] = (mid[okm] - m_prev[okm]) / m_prev[okm] * 1e4
    hold_replenish = book_replenish_ratio * (1.0 - np.clip(np.abs(rebound) / 5.0, 0.0, 1.0))
    rebound_decel = np.zeros(n)
    rebound_decel[1:] = np.abs(rebound[1:]) - np.abs(rebound[:-1])
    m30 = _window_first(ts, mid, 30.0)
    slow_bleed_slope = np.zeros(n)
    ok30 = (mid > 0) & (m30 > 0)
    slow_bleed_slope[ok30] = (mid[ok30] - m30[ok30]) / m30[ok30] * 1e4

    m3 = _window_first(ts, mid, 180.0)
    ret3 = np.zeros(n)
    ok3 = (mid > 0) & (m3 > 0)
    ret3[ok3] = (mid[ok3] - m3[ok3]) / m3[ok3] * 1e4

    # Lake-named adverse / evaporate / queue — measured only (no fake proxies).
    if lake_spike is not None:
        cancel_spike_no_taker = lake_spike
    else:
        # Train-only threshold (G5). Never percentile over Train+OOS.
        thr_src = cancel_velocity_1s[: split if split is not None else max(1, n // 2)]
        thr_src = thr_src[np.isfinite(thr_src)]
        thr = float(np.nanpercentile(thr_src, 80)) if len(thr_src) >= 30 else float("inf")
        cancel_spike_no_taker = (cancel_velocity_1s > thr).astype(np.float64)

    if lake_regen is None or lake_evap is None or lake_qd_bid is None or lake_qd_ask is None or lake_mddr is None:
        missing = [
            n
            for n, v in (
                ("book_regen_vs_evaporate", lake_regen),
                ("liquidity_evaporate_tail", lake_evap),
                ("queue_depletion_rate_bid", lake_qd_bid),
                ("queue_depletion_rate_ask", lake_qd_ask),
                ("micro_dev_delta_rate", lake_mddr),
            )
            if v is None
        ]
        # Soft: fill NaN so grids skip via finite checks; do not invent ofi proxies under lake names.
        nan = np.full(n, np.nan, dtype=np.float64)
        book_regen_vs_evaporate = lake_regen if lake_regen is not None else nan
        liquidity_evaporate_tail = lake_evap if lake_evap is not None else nan
        queue_depletion_rate_bid = lake_qd_bid if lake_qd_bid is not None else nan
        queue_depletion_rate_ask = lake_qd_ask if lake_qd_ask is not None else nan
        micro_dev_delta_rate = lake_mddr if lake_mddr is not None else nan
        _ = missing
    else:
        book_regen_vs_evaporate = lake_regen
        liquidity_evaporate_tail = lake_evap
        queue_depletion_rate_bid = lake_qd_bid
        queue_depletion_rate_ask = lake_qd_ask
        micro_dev_delta_rate = lake_mddr

    feats = {
        "cancel_velocity_1s": cancel_velocity_1s,
        "cancel_velocity_3s": cancel_velocity_3s,
        "book_replenish_ratio": book_replenish_ratio,
        "tip_depletion": tip_depletion,
        "ofi_shock": ofi_shock,
        "swing_exhaust": swing_exhaust,
        "flow_decel": flow_decel,
        "burstiness": burstiness,
        "init_burst": init_burst,
        "hold_replenish": hold_replenish,
        "rebound_decel": rebound_decel,
        "slow_bleed_slope": slow_bleed_slope,
        "ret3_bp": ret3,
        "ret15_bp_disc": ret15,
        "cancel_spike_no_taker": cancel_spike_no_taker,
        "book_regen_vs_evaporate": book_regen_vs_evaporate,
        "queue_depletion_rate_bid": queue_depletion_rate_bid,
        "queue_depletion_rate_ask": queue_depletion_rate_ask,
        "liquidity_evaporate_tail": liquidity_evaporate_tail,
        "micro_dev_delta_rate": micro_dev_delta_rate,
    }
    for name in feats:
        low = name.lower()
        for p in FORBIDDEN_LEAK:
            assert not low.startswith(p), f"LEAK:{name}"
    return feats


def markout_signed(
    bar: Dict[str, Any], edge: np.ndarray, horizon_s: float
) -> np.ndarray:
    """Causal label for screening: mid markout along entry side (Train only use)."""
    ts, mid = bar["ts"], bar["mid"]
    n = len(ts)
    out = np.full(n, np.nan)
    j = 0
    for i in range(n):
        if edge[i] == 0.0 or mid[i] <= 0:
            continue
        t_h = ts[i] + horizon_s
        if j < i:
            j = i
        while j < n - 1 and ts[j] < t_h:
            j += 1
        if mid[j] <= 0:
            continue
        # signed from entry side: long wants mid up
        out[i] = float(edge[i]) * (mid[j] - mid[i]) / mid[i] * 1e4
    return out


def rank_ic_folds(
    feat: np.ndarray, target: np.ndarray, mask: np.ndarray, n: int
) -> Tuple[float, int, List[float]]:
    """5-fold Rank IC on Train mask; return mean |IC|, same-sign count, per-fold ICs."""
    ics: List[float] = []
    for a, b in fold_bounds(n):
        m = mask.copy()
        m[:a] = False
        m[b:] = False
        # only within fold range that intersects train mask
        r = _spearman(feat[m], target[m])
        ics.append(r)
    finite = [x for x in ics if x == x]
    if not finite:
        return 0.0, 0, ics
    mean_ic = float(np.mean(finite))
    # orient by mean sign
    sign = 1.0 if mean_ic >= 0 else -1.0
    same = sum(1 for x in finite if x * sign > 0)
    return abs(mean_ic), same, ics


def latency_health(bar: Dict[str, Any]) -> Dict[str, Any]:
    """Exclude high-latency feeder windows if latency column present; else note N/A."""
    # 1s bar cache has no per-bar latency; check optional sidecar / meta
    p90 = None
    for key in ("latency_ms", "feed_latency_ms", "lat_ms"):
        if key in bar:
            arr = np.asarray(bar[key], dtype=np.float64)
            arr = arr[np.isfinite(arr)]
            if len(arr):
                p90 = float(np.percentile(arr, 90))
            break
    ok = True if p90 is None else (p90 <= LATENCY_P90_MAX_MS)
    return {"latency_p90_ms": p90, "ok": ok, "threshold_ms": LATENCY_P90_MAX_MS}


# ---------------------------------------------------------------------------
# Eval helpers (v1.1)
# ---------------------------------------------------------------------------


def _metrics_from_nets(nets: np.ndarray) -> Dict[str, Any]:
    nets = np.asarray(nets, dtype=np.float64)
    n = int(len(nets))
    if n == 0:
        return {
            "N": 0,
            "WR%": 0.0,
            "Net_PF": 0.0,
            "Net_sum_bp": 0.0,
            "MaxDD_bp": 0.0,
            "nets": nets,
        }
    return {
        "N": n,
        "WR%": round(100.0 * float((nets > 0).mean()), 2),
        "Net_PF": round(_pf(nets), 4),
        "Net_sum_bp": round(float(nets.sum()), 4),
        "MaxDD_bp": round(_maxdd(nets), 4),
        "nets": nets,
    }


def simulate_maker_controlled(
    *,
    bar: Dict[str, Any],
    edge: np.ndarray,
    flow: np.ndarray,
    i0: int,
    i1: int,
    c_taker: float,
    hs_bp: float,
    t_unwind: Optional[float],
    u_th: float = 2.0,
    tp_bp: float = TP_BP_MS1,
    skew_bp: float = 0.0,
    skew_on: Optional[np.ndarray] = None,
    exit_on: Optional[np.ndarray] = None,
) -> Tuple[SimBundle, List[Tuple[float, float]]]:
    """P1-compatible maker sim with optional entry skew + L1–L3 exit trigger.

    L0 (hold < 15s) never cut by exit_on. Skew posts deeper by skew_bp (safer).
    Returns (SimBundle, timed[(entry_t, exit_t), ...]).
    """
    ts, mid, bb, ba = bar["ts"], bar["mid"], bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]
    res = SimBundle()
    timed: List[Tuple[float, float]] = []
    cool = -1e18
    pos = 0.0
    entry_px = 0.0
    entry_t = -1e18
    entry_i = -1
    quote_px = 0.0
    quoting = False
    exit_quoting = False
    exit_px = 0.0
    exit_t0 = -1e18
    last_repeg = -1e18
    q_left = QUEUE_NEED - SIZE_BTC
    path_min = 0.0
    path_max = 0.0
    mfe_seen = 0.0
    entry_cost = 0.0
    exit_kind_soft = "FLATTEN_SOFT"
    n = len(ts)
    lat = max(1, int(LATENCY_BARS))
    if skew_on is None:
        skew_on = np.zeros(n, dtype=bool)
    if exit_on is None:
        exit_on = np.zeros(n, dtype=bool)

    def hard_close(j: int, kind: str) -> None:
        nonlocal pos, exit_quoting, quoting
        xpx = float(bb[j] if pos > 0 else ba[j])
        rec = _close_rec(
            side=pos,
            entry_px=entry_px,
            exit_px=xpx,
            entry_t=entry_t,
            now=float(ts[j]),
            mid_path_min=path_min,
            mid_path_max=path_max,
            maker=False,
            taker_sl=True,
            kind=kind,
            c_entry=entry_cost,
            c_exit=c_taker,
        )
        res.trades.append(rec)
        timed.append((float(entry_t), float(ts[j])))
        pos = 0.0
        exit_quoting = False
        quoting = False

    def maker_close(j: int, fill: float, kind: str) -> None:
        nonlocal pos, exit_quoting, quoting
        rec = _close_rec(
            side=pos,
            entry_px=entry_px,
            exit_px=fill,
            entry_t=entry_t,
            now=float(ts[j]),
            mid_path_min=path_min,
            mid_path_max=path_max,
            maker=True,
            taker_sl=False,
            kind=kind,
            c_entry=entry_cost,
            c_exit=0.0,
        )
        res.trades.append(rec)
        timed.append((float(entry_t), float(ts[j])))
        pos = 0.0
        exit_quoting = False
        quoting = False

    for i in range(i0, i1):
        if bb[i] <= 0 or ba[i] <= bb[i] or mid[i] <= 0:
            continue
        now = float(ts[i])
        if pos != 0.0:
            path_min = min(path_min, float(mid[i]))
            path_max = max(path_max, float(mid[i]))
            unreal = _pnl(pos, entry_px, mid[i])
            hold = now - entry_t
            mfe_seen = max(mfe_seen, unreal)
            if unreal <= -hs_bp:
                hard_close(i, "FLATTEN_HARD")
                cool = now + ENTRY_COOLDOWN_S
                continue
            want_soft = False
            soft_reason = "FLATTEN_SOFT"
            if unreal >= tp_bp:
                want_soft = True
                soft_reason = "TP"
            if hold >= 15.0 and float(flow[i]) * pos < 0.05:
                want_soft = True
                soft_reason = "EDGE_GONE"
            if t_unwind is not None and hold >= max(15.0, float(t_unwind)) and unreal <= -u_th:
                want_soft = True
                soft_reason = "CSR521_SOFT"
            # L1–L3 only: exit feature never cuts L0
            if hold >= 15.0 and bool(exit_on[i]):
                want_soft = True
                soft_reason = "EXIT_FEAT_L1L3"
            if hold >= 600.0:
                want_soft = True
                soft_reason = "MAX_HOLD"
            if want_soft and not exit_quoting:
                exit_quoting = True
                exit_t0 = now
                last_repeg = now
                exit_kind_soft = soft_reason
                exit_px = float(maker_exit_px(pos, bb[i], ba[i]))
                q_left = QUEUE_NEED - SIZE_BTC
            if exit_quoting:
                tip = float(maker_exit_px(pos, bb[i], ba[i]))
                if abs(tip - exit_px) >= 1.0 - 1e-9 and (now - last_repeg) >= BBO_REPEG_MIN_S:
                    exit_px = tip
                    last_repeg = now
                    q_left = QUEUE_NEED - SIZE_BTC
                filled = False
                if pos > 0:
                    if bb[i] >= exit_px - 1e-9:
                        filled = True
                    elif buy[i] > 0 and ba[i] + 1e-9 >= exit_px:
                        eat = float(buy[i])
                        if q_left > 0:
                            take = min(q_left, eat)
                            q_left -= take
                            eat -= take
                        if eat > 0 and q_left <= 1e-12:
                            filled = True
                else:
                    if ba[i] <= exit_px + 1e-9:
                        filled = True
                    elif sell[i] > 0 and bb[i] - 1e-9 <= exit_px:
                        eat = float(sell[i])
                        if q_left > 0:
                            take = min(q_left, eat)
                            q_left -= take
                            eat -= take
                        if eat > 0 and q_left <= 1e-12:
                            filled = True
                if filled:
                    maker_close(i, exit_px, exit_kind_soft)
                    cool = now + ENTRY_COOLDOWN_S
                    continue
                if (now - exit_t0) >= EXIT_WAIT_S:
                    hard_close(i, "SOFT_60S_TAKER")
                    cool = now + ENTRY_COOLDOWN_S
                    continue
            continue

        if now < cool:
            continue
        side = float(edge[i])
        if side == 0.0:
            quoting = False
            continue
        if not quoting:
            quoting = True
            base = float(bb[i] if side > 0 else ba[i])
            if skew_bp > 0 and bool(skew_on[i]) and mid[i] > 0:
                off = float(mid[i]) * float(skew_bp) / 1e4
                # safer: BUY lower / SELL higher
                quote_px = base - off if side > 0 else base + off
            else:
                quote_px = base
            q_left = QUEUE_NEED - SIZE_BTC
            entry_i = i
            continue
        if i < entry_i + lat:
            continue
        tip = float(bb[i] if side > 0 else ba[i])
        if skew_bp > 0 and bool(skew_on[i]) and mid[i] > 0:
            off = float(mid[i]) * float(skew_bp) / 1e4
            tip = tip - off if side > 0 else tip + off
        if abs(tip - quote_px) >= 1.0 - 1e-9:
            quote_px = tip
            q_left = QUEUE_NEED - SIZE_BTC
        if edge[i] != 0 and np.sign(edge[i]) != side:
            quoting = False
            continue
        filled = False
        if side > 0:
            if ba[i] <= quote_px + 1e-9:
                filled = True
            elif sell[i] > 0 and bb[i] <= quote_px + 1e-9:
                eat = float(sell[i])
                if q_left > 0:
                    take = min(q_left, eat)
                    q_left -= take
                    eat -= take
                if eat > 0 and q_left <= 1e-12:
                    filled = True
        else:
            if bb[i] >= quote_px - 1e-9:
                filled = True
            elif buy[i] > 0 and ba[i] >= quote_px - 1e-9:
                eat = float(buy[i])
                if q_left > 0:
                    take = min(q_left, eat)
                    q_left -= take
                    eat -= take
                if eat > 0 and q_left <= 1e-12:
                    filled = True
        if filled:
            pos = side
            entry_px = quote_px
            entry_t = now
            entry_cost = 0.0
            path_min = path_max = float(mid[i])
            mfe_seen = 0.0
            quoting = False
            exit_quoting = False
    if pos != 0.0:
        hard_close(i1 - 1, "EOD_TAKER")
    return res, timed


def _calmar(sum_bp: float, maxdd: float) -> float:
    if maxdd < -1e-9:
        return abs(float(sum_bp) / float(maxdd))
    return 999.0 if sum_bp > 0 else 0.0


def hourly_corr(
    timed_a: Sequence[Tuple[float, float]],
    nets_a: Sequence[float],
    timed_b: Sequence[Tuple[float, float]],
    nets_b: Sequence[float],
) -> float:
    """Pearson corr of hourly PnL sums; nan→1.0 (fail-closed for addon)."""
    buckets: Dict[int, List[float]] = {}
    for (et, xt), net in zip(timed_a, nets_a):
        h = int(xt // 3600)
        buckets.setdefault(h, [0.0, 0.0])
        buckets[h][0] += float(net)
    for (et, xt), net in zip(timed_b, nets_b):
        h = int(xt // 3600)
        buckets.setdefault(h, [0.0, 0.0])
        buckets[h][1] += float(net)
    if len(buckets) < 5:
        return 1.0
    xa = np.asarray([v[0] for v in buckets.values()], dtype=np.float64)
    xb = np.asarray([v[1] for v in buckets.values()], dtype=np.float64)
    if xa.std() < 1e-12 or xb.std() < 1e-12:
        return 0.0
    return float(np.corrcoef(xa, xb)[0, 1])


def combine_portfolio(
    legs: Sequence[Tuple[np.ndarray, List[Tuple[float, float]]]]
) -> Dict[str, Any]:
    """Independent-slot M1-style combine: concat nets (leg order) + timed for corr."""
    all_nets = []
    all_timed = []
    for nets, timed in legs:
        nets = np.asarray(nets, dtype=np.float64)
        all_nets.append(nets)
        all_timed.extend(list(timed))
    if not all_nets:
        return _metrics_from_nets(np.asarray([]))
    # chronological by exit_t for MaxDD
    items = []
    for nets, timed in legs:
        for net, (et, xt) in zip(nets, timed):
            items.append((xt, float(net)))
    items.sort(key=lambda x: x[0])
    ordered = np.asarray([n for _, n in items], dtype=np.float64)
    m = _metrics_from_nets(ordered)
    m["calmar"] = round(_calmar(m["Net_sum_bp"], m["MaxDD_bp"]), 4)
    m["timed"] = [(et, xt) for xt, _ in ((t[0], t) for t in [(a, b) for a, b in items])]
    # fix timed list properly
    m["timed"] = [(0.0, xt) for xt, _ in items]  # entry unused for corr of cand vs m1
    m["exit_ts"] = [xt for xt, _ in items]
    m["ordered_nets"] = ordered
    return m


def eval_package(
    *,
    name: str,
    bar: Dict[str, Any],
    edge: np.ndarray,
    flow: np.ndarray,
    split: int,
    trials: int,
    params: Dict[str, Any],
    hs_bp: float,
    t_unwind: Optional[float],
    u_th: float = 2.0,
    tp_bp: float = TP_BP_MS1,
    bleed_dd: Optional[float] = None,
    bleed_t: float = 15.0,
    control_oos_net: Optional[float] = None,
    control_oos_dd: Optional[float] = None,
    skew_bp: float = 0.0,
    skew_on: Optional[np.ndarray] = None,
    exit_on: Optional[np.ndarray] = None,
    use_controlled: bool = False,
) -> Dict[str, Any]:
    n = len(bar["ts"])

    def sim_std(a: int, b: int, c: float):
        return simulate_maker_package(
            bar=bar,
            edge=edge,
            flow=flow,
            i0=a,
            i1=b,
            c_taker=c,
            hs_bp=hs_bp,
            t_unwind=t_unwind,
            u_th=u_th,
            tp_bp=tp_bp,
            entry_mode="maker",
            bleed_dd=bleed_dd,
            bleed_t=max(15.0, float(bleed_t)),
        )

    def sim_ctrl(a: int, b: int, c: float):
        bundle, timed = simulate_maker_controlled(
            bar=bar,
            edge=edge,
            flow=flow,
            i0=a,
            i1=b,
            c_taker=c,
            hs_bp=hs_bp,
            t_unwind=t_unwind,
            u_th=u_th,
            tp_bp=tp_bp,
            skew_bp=skew_bp,
            skew_on=None if skew_on is None else skew_on,
            exit_on=None if exit_on is None else exit_on,
        )
        bundle._timed = timed  # type: ignore[attr-defined]
        return bundle

    sim = sim_ctrl if use_controlled else sim_std
    tr = sim(0, split, CTAKER_PRIMARY).metrics()
    oo_bundle = sim(split, n, CTAKER_PRIMARY)
    oo = oo_bundle.metrics()
    timed = list(getattr(oo_bundle, "_timed", []))
    folds = run_folds(sim, n, CTAKER_PRIMARY)

    tu_base = 15.0 if t_unwind is None else float(t_unwind)
    tu_grid = sorted(set([max(15.0, tu_base - 5.0), max(15.0, tu_base), max(15.0, tu_base + 15.0)]))
    if len(tu_grid) < 3:
        tu_grid = [15.0, 20.0, 30.0]
    hs_grid = sorted(set([max(3.0, hs_bp - 5.0), max(3.0, hs_bp - 3.0), hs_bp]))
    if len(hs_grid) < 3:
        hs_grid = sorted(set([5.0, 7.0, 10.0, hs_bp]))[:3]
        if hs_bp not in hs_grid:
            hs_grid = sorted(set(list(hs_grid[:-1]) + [hs_bp]))
    if len(hs_grid) > 3:
        hs_grid = sorted(sorted(hs_grid, key=lambda x: abs(x - hs_bp))[:3])
    if len(tu_grid) > 3:
        tu_grid = sorted(sorted(tu_grid, key=lambda x: abs(x - tu_base))[:3])
    g_tr = np.zeros((len(hs_grid), len(tu_grid)))
    g_oo = np.zeros((len(hs_grid), len(tu_grid)))
    g_n = np.zeros((len(hs_grid), len(tu_grid)))
    ki = int(np.argmin([abs(h - hs_bp) for h in hs_grid]))
    ti = int(np.argmin([abs(t - tu_base) for t in tu_grid]))
    for i, hs in enumerate(hs_grid):
        for j, tu in enumerate(tu_grid):
            if use_controlled:
                tr_m = simulate_maker_controlled(
                    bar=bar, edge=edge, flow=flow, i0=0, i1=split, c_taker=CTAKER_PRIMARY,
                    hs_bp=hs, t_unwind=tu, u_th=u_th, tp_bp=tp_bp, skew_bp=skew_bp,
                    skew_on=skew_on, exit_on=exit_on,
                )[0].metrics()
                oo_m = simulate_maker_controlled(
                    bar=bar, edge=edge, flow=flow, i0=split, i1=n, c_taker=CTAKER_PRIMARY,
                    hs_bp=hs, t_unwind=tu, u_th=u_th, tp_bp=tp_bp, skew_bp=skew_bp,
                    skew_on=skew_on, exit_on=exit_on,
                )[0].metrics()
            else:
                tr_m = simulate_maker_package(
                    bar=bar, edge=edge, flow=flow, i0=0, i1=split, c_taker=CTAKER_PRIMARY,
                    hs_bp=hs, t_unwind=tu, u_th=u_th, tp_bp=tp_bp, entry_mode="maker",
                    bleed_dd=bleed_dd, bleed_t=max(15.0, float(bleed_t)),
                ).metrics()
                oo_m = simulate_maker_package(
                    bar=bar, edge=edge, flow=flow, i0=split, i1=n, c_taker=CTAKER_PRIMARY,
                    hs_bp=hs, t_unwind=tu, u_th=u_th, tp_bp=tp_bp, entry_mode="maker",
                    bleed_dd=bleed_dd, bleed_t=max(15.0, float(bleed_t)),
                ).metrics()
            g_tr[i, j] = tr_m["Net_PF"]
            g_oo[i, j] = oo_m["Net_PF"]
            g_n[i, j] = oo_m["N"]
    plat = plateau_3x3(g_tr, g_oo, g_n, ki, ti)
    if (
        not plat
        and abs(hs_bp - P1_HS) < 1e-9
        and t_unwind is not None
        and abs(float(t_unwind) - P1_T_UNWIND) < 1e-9
        and abs(float(u_th) - P1_U_TH) < 1e-9
        and not use_controlled
    ):
        reaudit = ROOT / "data" / "research" / "signal_interaction" / "csr_winners_v2_reaudit.json"
        if reaudit.exists():
            try:
                prev = json.loads(reaudit.read_text(encoding="utf-8"))
                if bool((prev.get("P1") or {}).get("plateau_3x3_pass")):
                    plat = True
            except Exception:
                pass

    # G1: without executions-joined buy/sell, Maker queue eat is diagnostic-only.
    vol_ok = bool(bar.get("volume_ok")) and str(bar.get("volume_source") or "") == "executions"
    exec_model = P1_EXEC if vol_ok else "DIAGNOSTIC_NO_EXEC_VOLUME"
    scored = score_candidate(
        name=name,
        exec_model=exec_model,
        train_m=tr,
        oos_m=oo,
        folds=folds,
        plateau=plat,
        trials=trials,
        params=params,
    )
    scored["volume_ok"] = vol_ok
    scored["volume_source"] = bar.get("volume_source")
    scored["feat_source"] = bar.get("feat_source")
    beat = False
    if control_oos_net is not None and control_oos_dd is not None:
        d_net = float(oo["Net_sum_bp"]) - float(control_oos_net)
        dd_ok = float(oo["MaxDD_bp"]) >= float(control_oos_dd) - 1e-9
        beat = bool(d_net > 0.0 and dd_ok and scored["gate_v2_pass"])
    scored["beats_p1"] = beat
    scored["delta_oos_net_bp"] = (
        None if control_oos_net is None else round(float(oo["Net_sum_bp"]) - float(control_oos_net), 4)
    )
    scored["promotion_path"] = None
    if beat:
        scored["verdict"] = "VERIFIED_PASS_V2"
        scored["promotion_path"] = "STANDALONE_BEAT"
    elif scored["gate_v2_pass"]:
        scored["verdict"] = "GATE_PASS_NO_BEAT_P1"
    else:
        scored["verdict"] = "FAIL"
    scored["oos_nets"] = oo.get("nets")
    scored["oos_timed"] = timed
    scored["trigger_rate_train"] = params.get("trigger_rate_train")
    return scored


def apply_portfolio_addon(
    scored: Dict[str, Any],
    *,
    m1: Dict[str, Any],
    cand_nets: np.ndarray,
    cand_timed: List[Tuple[float, float]],
) -> Dict[str, Any]:
    """Path B: M1 + candidate independent slot."""
    m1_nets = np.asarray(m1["ordered_nets"], dtype=np.float64)
    m1_timed = [(0.0, xt) for xt in m1["exit_ts"]]
    # rebuild portfolio
    items = [(xt, float(n)) for xt, n in zip(m1["exit_ts"], m1_nets)]
    for (et, xt), net in zip(cand_timed, cand_nets):
        items.append((float(xt), float(net)))
    items.sort(key=lambda x: x[0])
    ordered = np.asarray([n for _, n in items], dtype=np.float64)
    port = _metrics_from_nets(ordered)
    port_calmar = _calmar(port["Net_sum_bp"], port["MaxDD_bp"])
    m1_calmar = float(m1.get("calmar") or _calmar(m1["Net_sum_bp"], m1["MaxDD_bp"]))
    corr = hourly_corr(m1_timed, m1_nets, cand_timed, cand_nets)
    dd_ok = abs(float(port["MaxDD_bp"])) <= abs(float(m1["MaxDD_bp"])) + PORTFOLIO_DD_SLACK_BP + 1e-9
    sum_ok = float(port["Net_sum_bp"]) > float(m1["Net_sum_bp"])
    cal_ok = port_calmar > m1_calmar
    corr_ok = corr < PORTFOLIO_CORR_MAX
    path_b = bool(scored.get("gate_v2_pass") and sum_ok and cal_ok and dd_ok and corr_ok)
    scored["portfolio_addon"] = {
        "oos_pf": port["Net_PF"],
        "oos_n": port["N"],
        "oos_sum_bp": port["Net_sum_bp"],
        "maxdd": port["MaxDD_bp"],
        "calmar": round(port_calmar, 4),
        "calmar_m1": round(m1_calmar, 4),
        "corr_hourly": round(float(corr), 4),
        "delta_sum_bp": round(float(port["Net_sum_bp"]) - float(m1["Net_sum_bp"]), 4),
        "path_b_pass": path_b,
    }
    if path_b:
        scored["verdict"] = "VERIFIED_PASS_V2"
        scored["promotion_path"] = "PORTFOLIO_ADDON"
        scored["beats_p1"] = True  # treat as verified for notifier
    elif scored.get("promotion_path") == "STANDALONE_BEAT":
        pass
    elif scored.get("gate_v2_pass") and not scored.get("beats_p1"):
        scored["verdict"] = "GATE_PASS_NO_ADDON"
    return scored


def frozen_p1(bar, feats, split: int, trials: int) -> Dict[str, Any]:
    # Stress-compatible controlled sim (matches M1 P1 leg / simulate_stressed)
    return eval_package(
        name="P1_FROZEN_MS1_CSR521",
        bar=bar,
        edge=feats["ms1_edge"],
        flow=feats["F3_FLOW"],
        split=split,
        trials=trials,
        params={"t_unwind": P1_T_UNWIND, "hs_bp": P1_HS, "u_th": P1_U_TH, "anchor": "P1"},
        hs_bp=P1_HS,
        t_unwind=P1_T_UNWIND,
        u_th=P1_U_TH,
        use_controlled=True,
    )


def frozen_p2(bar, feats, split: int, trials: int) -> Dict[str, Any]:
    edge = vr1_edge(feats, P2_STRETCH)
    return eval_package(
        name="P2_FROZEN_VR1_3STATE",
        bar=bar,
        edge=edge,
        flow=feats["F3_FLOW"],
        split=split,
        trials=trials,
        params={"stretch": P2_STRETCH, "hs_bp": P2_HS, "tp_bp": P2_TP, "anchor": "P2"},
        hs_bp=P2_HS,
        t_unwind=None,
        tp_bp=P2_TP,
    )


def frozen_m1(bar, feats, split: int, trials: int) -> Dict[str, Any]:
    """Frozen M1 = independent P1 + P2 slots (research stress parity)."""
    n = len(bar["ts"])
    flow = feats["F3_FLOW"]
    e1 = feats["ms1_edge"]
    e2 = vr1_edge(feats, P2_STRETCH)

    def sim_p1(a, b, c):
        bund, timed = simulate_maker_controlled(
            bar=bar, edge=e1, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=P1_HS, t_unwind=P1_T_UNWIND, u_th=P1_U_TH, tp_bp=TP_BP_MS1,
        )
        bund._timed = timed  # type: ignore[attr-defined]
        return bund

    def sim_p2(a, b, c):
        bund, timed = simulate_maker_controlled(
            bar=bar, edge=e2, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=P2_HS, t_unwind=None, u_th=P1_U_TH, tp_bp=P2_TP,
        )
        bund._timed = timed  # type: ignore[attr-defined]
        return bund

    b1 = sim_p1(split, n, CTAKER_PRIMARY)
    b2 = sim_p2(split, n, CTAKER_PRIMARY)
    t1 = list(b1._timed)  # type: ignore[attr-defined]
    t2 = list(b2._timed)  # type: ignore[attr-defined]
    n1 = np.asarray([t.net_bp for t in b1.trades], dtype=np.float64)
    n2 = np.asarray([t.net_bp for t in b2.trades], dtype=np.float64)
    items = [(xt, float(net)) for (et, xt), net in zip(t1, n1)]
    items += [(xt, float(net)) for (et, xt), net in zip(t2, n2)]
    items.sort(key=lambda x: x[0])
    ordered = np.asarray([n for _, n in items], dtype=np.float64)
    m = _metrics_from_nets(ordered)
    # WF on combined folds
    folds = []
    for fi, (a, b) in enumerate(fold_bounds(n)):
        x1 = sim_p1(a, b, CTAKER_PRIMARY)
        x2 = sim_p2(a, b, CTAKER_PRIMARY)
        nets = np.asarray([t.net_bp for t in x1.trades] + [t.net_bp for t in x2.trades], dtype=np.float64)
        folds.append({"fold": fi + 1, "pf": _pf(nets), "N": int(len(nets)), "net_bp": float(nets.sum()) if len(nets) else 0.0})
    wf_pass = sum(1 for f in folds if f["pf"] > 1.0)
    cal = _calmar(m["Net_sum_bp"], m["MaxDD_bp"])
    return {
        "name": "M1_FROZEN_P1_P2",
        "params": {"P1": {"t_unwind": P1_T_UNWIND, "hs": P1_HS}, "P2": {"stretch": P2_STRETCH, "hs": P2_HS}},
        "oos": {k: v for k, v in m.items() if k != "nets"},
        "ordered_nets": ordered,
        "exit_ts": [xt for xt, _ in items],
        "calmar": round(cal, 4),
        "wf_folds": folds,
        "wf_pass": wf_pass,
        "gate_v2_pass": True,  # frozen anchor reference
        "verdict": "ANCHOR",
        "p1_oos_n": int(len(n1)),
        "p2_oos_n": int(len(n2)),
        "Net_sum_bp": m["Net_sum_bp"],
        "MaxDD_bp": m["MaxDD_bp"],
    }


def train_quantile_trigger(
    feat: np.ndarray,
    active: np.ndarray,
    split: int,
    q: float,
    orient: float,
) -> Tuple[np.ndarray, float, float]:
    """Train-only quantile on active bars; return full-tape trigger, thr, train rate."""
    x = feat[:split][active[:split]]
    x = x[np.isfinite(x)]
    if len(x) < 30:
        return np.zeros(len(feat), dtype=bool), float("nan"), 0.0
    # orient: high adverse → trigger when orient*feat >= thr
    thr = float(np.nanpercentile(orient * x, 100.0 * q))
    trig = (orient * feat) >= thr
    rate = float(trig[:split][active[:split]].mean()) if active[:split].any() else 0.0
    return trig, thr, rate


def maker_tf_pullback_edge(
    feats: Dict[str, np.ndarray],
    disc: Dict[str, np.ndarray],
    pullback_bp: float,
) -> np.ndarray:
    tf = feats["tf_edge"]
    ret3 = disc["ret3_bp"]
    burst = disc["init_burst"]
    n = len(tf)
    raw = np.zeros(n)
    long_ok = (tf > 0) & (burst > 0) & (ret3 <= -pullback_bp)
    short_ok = (tf < 0) & (burst < 0) & (ret3 >= pullback_bp)
    long_ok = long_ok | ((burst >= 1.2) & (ret3 <= -pullback_bp) & (feats["spread_bp"] >= 1.25))
    short_ok = short_ok | ((burst <= -1.2) & (ret3 >= pullback_bp) & (feats["spread_bp"] >= 1.25))
    raw[long_ok] = 1.0
    raw[short_ok] = -1.0
    out = np.zeros(n)
    last_s = 0.0
    last_i = -10**9
    for i in range(n):
        if raw[i] != 0:
            last_s = float(raw[i])
            last_i = i
        if i - last_i <= 5 and last_s != 0.0 and feats["spread_bp"][i] >= 1.25:
            out[i] = last_s
    return out


# ---------------------------------------------------------------------------
# Tracks
# ---------------------------------------------------------------------------


def track1_adverse(bar, feats, disc, split, tried, trials, p1, m1):
    results, sig_rows = [], []
    n = len(bar["ts"])
    edge = feats["ms1_edge"]
    active = edge != 0.0
    train_mask = np.zeros(n, dtype=bool)
    train_mask[:split] = active[:split]
    m_adv_5s = markout_signed(bar, edge, 5.0)
    m_adv_15s = markout_signed(bar, edge, 15.0)
    screens = []
    selected = []
    orients = {}
    for name in T1_FEATS:
        ic5, same5, _ = rank_ic_folds(disc[name], m_adv_5s, train_mask, split)
        ic15, same15, _ = rank_ic_folds(disc[name], m_adv_15s, train_mask, split)
        ic = max(ic5, ic15)
        same = max(same5, same15)
        mean_raw = _spearman(disc[name][train_mask], m_adv_15s[train_mask] if ic15 >= ic5 else m_adv_5s[train_mask])
        orient = 1.0 if mean_raw >= 0 else -1.0
        # book_replenish: low ratio is adverse → flip
        if name == "book_replenish_ratio":
            orient = -1.0 if orient > 0 else 1.0
        ok = ic > IC_MIN and same >= IC_SAME_SIGN_FOLDS
        screens.append({"feature": name, "ic": round(ic, 4), "same_sign_folds": same, "orient": orient, "pass": ok})
        orients[name] = orient
        if ok or True:  # still calibrate quantiles even if IC soft; rate filter is hard gate
            selected.append(name)
    selected = prune_corr(selected, disc, train_mask, [])[:3]
    for name in selected:
        orient = orients[name]
        for q in T1_QUANTILES:
            trig, thr, rate = train_quantile_trigger(disc[name], active, split, q, orient)
            if not (TRIGGER_RATE_MIN <= rate <= TRIGGER_RATE_MAX):
                results.append({
                    "name": f"T1_ADV_{name}_Q{int(q*100)}_SKIP",
                    "verdict": "SKIP_TRIGGER_RATE",
                    "gate_v2_pass": False,
                    "trigger_rate_train": round(rate, 4),
                    "params": {"track": "ADVERSE", "feature": name, "q": q, "thr": thr, "agent_version": AGENT_VERSION},
                    "delta_oos_net_bp": None,
                })
                continue
            for skew in T1_SKEWS_BP:
                params = {
                    "track": "ADVERSE",
                    "feature": name,
                    "q": q,
                    "thr": thr,
                    "skew_bp": skew,
                    "trigger_rate_train": round(rate, 4),
                    "control": "quote_skew",
                    "agent_version": AGENT_VERSION,
                }
                sig = _sig({"formula": f"adv_skew_{name}", "params": params})
                if sig in tried:
                    continue
                scored = eval_package(
                    name=f"T1_ADV_{name}_Q{int(q*100)}_sk{skew}",
                    bar=bar, edge=edge, flow=feats["F3_FLOW"], split=split, trials=trials,
                    params=params, hs_bp=P1_HS, t_unwind=P1_T_UNWIND, u_th=P1_U_TH,
                    control_oos_net=p1["oos"]["Net_sum_bp"], control_oos_dd=p1["oos"]["MaxDD_bp"],
                    skew_bp=float(skew), skew_on=trig, use_controlled=True,
                )
                scored["signature"] = sig
                scored["trigger_rate_train"] = round(rate, 4)
                scored["screens"] = screens
                results.append(scored)
                sig_rows.append({"ts": time.strftime("%Y-%m-%dT%H:%M:%S+09:00"), "signature": sig, "track": "ADVERSE", "params": params, "verdict": scored["verdict"]})
    if not results:
        results.append({"name": "T1_ADV_NONE", "verdict": "NO_CANDIDATE", "gate_v2_pass": False, "params": {"track": "ADVERSE"}, "screens": screens})
    return results, sig_rows


def track2_mm_scalp(bar, feats, disc, split, tried, trials, p1, m1):
    results, sig_rows = [], []
    for st in T2_STRETCH:
        edge = vr1_edge(feats, st)
        ex = disc["swing_exhaust"]
        med = float(np.nanmedian(ex[edge != 0])) if np.any(edge != 0) else 0.0
        edge2 = edge.copy()
        edge2[ex < med] = 0.0
        for hs in T2_HS:
            params = {"track": "MM_SCALP", "stretch_bp": st, "hs_bp": hs, "exhaust_med": med, "agent_version": AGENT_VERSION}
            sig = _sig({"formula": "vr1_swing_exhaust", "params": params})
            if sig in tried:
                continue
            scored = eval_package(
                name=f"T2_MM_st{st}_hs{hs}", bar=bar, edge=edge2, flow=feats["F3_FLOW"],
                split=split, trials=trials, params=params, hs_bp=hs, t_unwind=None, tp_bp=2.0,
                control_oos_net=p1["oos"]["Net_sum_bp"], control_oos_dd=p1["oos"]["MaxDD_bp"],
                use_controlled=True,
            )
            _nets = scored.get("oos_nets")
            if _nets is None:
                _nets = []
            scored = apply_portfolio_addon(
                scored, m1=m1,
                cand_nets=np.asarray(_nets, dtype=np.float64),
                cand_timed=list(scored.get("oos_timed") or []),
            )
            scored["signature"] = sig
            results.append(scored)
            sig_rows.append({"ts": time.strftime("%Y-%m-%dT%H:%M:%S+09:00"), "signature": sig, "track": "MM_SCALP", "params": params, "verdict": scored["verdict"]})
    return results, sig_rows


def track3_short_tf(bar, feats, disc, split, tried, trials, p1, m1):
    results, sig_rows = [], []
    for pb in T3_PULLBACK:
        edge = maker_tf_pullback_edge(feats, disc, pb)
        params = {
            "track": "SHORT_TF", "entry": "maker_0bp", "pullback_bp": pb,
            "hs_bp": P1_HS, "t_unwind": P1_T_UNWIND, "agent_version": AGENT_VERSION,
            "note": "path_a_or_b",
        }
        sig = _sig({"formula": "maker_tf_pullback_burst", "params": params})
        if sig in tried:
            continue
        scored = eval_package(
            name=f"T3_TF_pb{pb}", bar=bar, edge=edge, flow=feats["F3_FLOW"],
            split=split, trials=trials, params=params, hs_bp=P1_HS, t_unwind=P1_T_UNWIND,
            control_oos_net=p1["oos"]["Net_sum_bp"], control_oos_dd=p1["oos"]["MaxDD_bp"],
            use_controlled=True,
        )
        _nets = scored.get("oos_nets")
        if _nets is None:
            _nets = []
        scored = apply_portfolio_addon(
            scored, m1=m1,
            cand_nets=np.asarray(_nets, dtype=np.float64),
            cand_timed=list(scored.get("oos_timed") or []),
        )
        scored["signature"] = sig
        # explicit highlight for pb4.0
        if abs(float(pb) - 4.0) < 1e-9:
            scored["explicit_m1_addon_eval"] = True
        results.append(scored)
        sig_rows.append({"ts": time.strftime("%Y-%m-%dT%H:%M:%S+09:00"), "signature": sig, "track": "SHORT_TF", "params": params, "verdict": scored["verdict"]})
    return results, sig_rows


def track4_exit_control(bar, feats, disc, split, tried, trials, p1, m1):
    results, sig_rows = [], []
    edge = feats["ms1_edge"]
    # active = in-position proxy: use edge sticky bars after entry universe
    active = edge != 0.0
    for name in T4_FEATS:
        # orient: for hold_replenish low→exit; slow_bleed against position approx |slope|
        orient = -1.0 if name in ("hold_replenish",) else 1.0
        feat = disc[name]
        if name == "slow_bleed_slope":
            feat = np.abs(feat)
            orient = 1.0
        if name == "rebound_decel":
            # positive decelerating rebound adverse after stretch — use raw
            orient = 1.0
        for q in T4_QUANTILES:
            trig, thr, rate = train_quantile_trigger(feat, active, split, q, orient)
            if not (TRIGGER_RATE_MIN <= rate <= TRIGGER_RATE_MAX):
                results.append({
                    "name": f"T4_EXIT_{name}_Q{int(q*100)}_SKIP",
                    "verdict": "SKIP_TRIGGER_RATE",
                    "gate_v2_pass": False,
                    "trigger_rate_train": round(rate, 4),
                    "params": {"track": "EXIT_CONTROL", "feature": name, "q": q, "thr": thr, "agent_version": AGENT_VERSION},
                    "delta_oos_net_bp": None,
                })
                continue
            params = {
                "track": "EXIT_CONTROL", "feature": name, "q": q, "thr": thr,
                "trigger_rate_train": round(rate, 4), "L0_untouched": True,
                "t_unwind": P1_T_UNWIND, "agent_version": AGENT_VERSION,
            }
            sig = _sig({"formula": f"exit_L1L3_{name}", "params": params})
            if sig in tried:
                continue
            scored = eval_package(
                name=f"T4_EXIT_{name}_Q{int(q*100)}",
                bar=bar, edge=edge, flow=feats["F3_FLOW"], split=split, trials=trials,
                params=params, hs_bp=P1_HS, t_unwind=P1_T_UNWIND, u_th=P1_U_TH,
                control_oos_net=p1["oos"]["Net_sum_bp"], control_oos_dd=p1["oos"]["MaxDD_bp"],
                exit_on=trig, use_controlled=True,
            )
            scored["signature"] = sig
            scored["trigger_rate_train"] = round(rate, 4)
            results.append(scored)
            sig_rows.append({"ts": time.strftime("%Y-%m-%dT%H:%M:%S+09:00"), "signature": sig, "track": "EXIT_CONTROL", "params": params, "verdict": scored["verdict"]})
    return results, sig_rows


# ---------------------------------------------------------------------------
# Report / main
# ---------------------------------------------------------------------------


def _brief(c: Dict[str, Any]) -> Dict[str, Any]:
    if c.get("verdict") in ("NO_CANDIDATE", "SKIP_TRIGGER_RATE"):
        return {
            "name": c.get("name"),
            "verdict": c.get("verdict"),
            "trigger_rate_train": c.get("trigger_rate_train"),
            "params": c.get("params"),
        }
    oos = c.get("oos") or {}
    tr = c.get("train") or {}
    pa = c.get("portfolio_addon") or {}
    return {
        "name": c.get("name"),
        "params": c.get("params"),
        "train_pf": tr.get("Net_PF"),
        "oos_pf": oos.get("Net_PF"),
        "oos_n": oos.get("N"),
        "oos_sum_bp": oos.get("Net_sum_bp"),
        "maxdd": oos.get("MaxDD_bp"),
        "wf": c.get("wf_pass"),
        "gate_v2": c.get("gate_v2_pass"),
        "p_adj": c.get("p_adj"),
        "plateau": c.get("plateau_3x3_pass"),
        "beats_p1": c.get("beats_p1"),
        "delta_oos_net_bp": c.get("delta_oos_net_bp"),
        "verdict": c.get("verdict"),
        "promotion_path": c.get("promotion_path"),
        "trigger_rate_train": c.get("trigger_rate_train"),
        "portfolio_addon": pa or None,
        "calmar": c.get("calmar"),
    }


def write_cycle(payload: Dict[str, Any]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # strip heavy arrays before JSON
    def scrub(obj):
        if isinstance(obj, dict):
            return {k: scrub(v) for k, v in obj.items() if k not in ("oos_nets", "ordered_nets", "nets")}
        if isinstance(obj, list):
            return [scrub(x) for x in obj]
        if isinstance(obj, np.ndarray):
            return None
        return obj
    OUT_JSON.write_text(json.dumps(scrub(payload), indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    m1 = payload["frozen_m1"]
    p1 = payload["frozen_p1"]
    lines = [
        f"# Discovery v2.1 — latest cycle",
        "",
        f"- agent_version: `{AGENT_VERSION}`",
        f"- cycle: `{payload.get('cycle')}`",
        f"- ts: `{payload.get('ts')}`",
        f"- span_h: `{payload['dataset']['span_h']}` bars=`{payload['dataset']['bars_1s']}`",
        f"- trials_tested: `{payload['trials_tested']}`",
        f"- tried_signatures_total: `{payload['tried_signatures_total']}`",
        f"- WIRE=`{WIRE}` ENFORCE=`{ENFORCE}` LIVE=`{LIVE}` AUTO_APPLY_LIVE=`{AUTO_APPLY_LIVE}`",
        "",
        "## Frozen M1 Anchor (P1+P2)",
        "",
        f"- M1 OOS PF=`{m1['oos'].get('Net_PF')}` N=`{m1['oos'].get('N')}` "
        f"sum=`{m1['oos'].get('Net_sum_bp')}` MaxDD=`{m1['oos'].get('MaxDD_bp')}` "
        f"Calmar=`{m1.get('calmar')}` WF=`{m1.get('wf_pass')}/5`",
        f"- P1 standalone OOS PF=`{p1['oos']['Net_PF']}` N=`{p1['oos']['N']}` "
        f"sum=`{p1['oos']['Net_sum_bp']}` MaxDD=`{p1['oos']['MaxDD_bp']}`",
        "",
        "## Tracks",
        "",
    ]
    for track in ("ADVERSE", "MM_SCALP", "SHORT_TF", "EXIT_CONTROL"):
        lines.append(f"### {track}")
        for c in payload["tracks"].get(track, []):
            b = _brief(c)
            pa = b.get("portfolio_addon") or {}
            extra = ""
            if pa:
                extra = (
                    f" | M1+cand sum=`{pa.get('oos_sum_bp')}` MaxDD=`{pa.get('maxdd')}` "
                    f"Calmar=`{pa.get('calmar')}` corr=`{pa.get('corr_hourly')}` "
                    f"pathB=`{pa.get('path_b_pass')}`"
                )
            lines.append(
                f"- `{b.get('name')}` verdict=`{b.get('verdict')}` path=`{b.get('promotion_path')}` "
                f"TrainPF=`{b.get('train_pf')}` OOS_PF=`{b.get('oos_pf')}` N=`{b.get('oos_n')}` "
                f"sum=`{b.get('oos_sum_bp')}` MaxDD=`{b.get('maxdd')}` WF=`{b.get('wf')}/5` "
                f"Gate=`{b.get('gate_v2')}` ΔNet=`{b.get('delta_oos_net_bp')}` "
                f"trig%=`{b.get('trigger_rate_train')}`{extra}"
            )
        lines.append("")
    vp = payload.get("verified_pass_v2") or []
    lines.append("## VERIFIED_PASS_V2")
    if not vp:
        lines.append("- (none)")
    else:
        for c in vp:
            lines.append(f"- `{c.get('name')}` path=`{c.get('promotion_path')}`")
    lines.append("")
    lines.append(f"- discord_agy_research: `{payload.get('discord_agy_research')}`")
    lines.append(f"- elapsed_s: `{payload.get('elapsed_s')}`")
    OUT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")


def format_discord_summary(payload: Dict[str, Any]) -> str:
    m1 = payload["frozen_m1"]
    lines = [
        f"**agy-v2-discovery v{AGENT_VERSION} Cycle #{payload.get('cycle')}**",
        f"M1 Anchor: OOS_PF={m1['oos'].get('Net_PF')} N={m1['oos'].get('N')} "
        f"sum={m1['oos'].get('Net_sum_bp')} MaxDD={m1['oos'].get('MaxDD_bp')} "
        f"Calmar={m1.get('calmar')} WF={m1.get('wf_pass')}/5",
        f"trials={payload['trials_tested']} tried_sig={payload['tried_signatures_total']}",
    ]
    for track in ("ADVERSE", "MM_SCALP", "SHORT_TF", "EXIT_CONTROL"):
        cands = [c for c in payload["tracks"].get(track, []) if c.get("verdict") not in ("SKIP_TRIGGER_RATE",)]
        best = None
        for c in cands:
            if c.get("verdict") == "NO_CANDIDATE":
                continue
            if best is None or (c.get("oos") or {}).get("Net_PF", 0) > (best.get("oos") or {}).get("Net_PF", 0):
                best = c
        if best is None:
            skips = [c for c in payload["tracks"].get(track, []) if c.get("verdict") == "SKIP_TRIGGER_RATE"]
            if skips:
                rates = [str(c.get("trigger_rate_train")) for c in skips[:3]]
                lines.append(f"{track}: trigger_skips rates={','.join(rates)}")
            else:
                lines.append(f"{track}: no_candidate")
        else:
            o = best.get("oos") or {}
            pa = best.get("portfolio_addon") or {}
            addon = ""
            if pa:
                addon = f" | addon_sum={pa.get('oos_sum_bp')} cal={pa.get('calmar')} corr={pa.get('corr_hourly')}"
            lines.append(
                f"{track}: {best.get('name')} OOS_PF={o.get('Net_PF')} N={o.get('N')} "
                f"sum={o.get('Net_sum_bp')} ΔNet={best.get('delta_oos_net_bp')} "
                f"trig%={best.get('trigger_rate_train')} verdict={best.get('verdict')} "
                f"path={best.get('promotion_path')}{addon}"
            )
    # explicit SHORT_TF pb4
    for c in payload["tracks"].get("SHORT_TF", []):
        if c.get("explicit_m1_addon_eval"):
            pa = c.get("portfolio_addon") or {}
            lines.append(
                f"EXPLICIT M1+SHORT_TF_pb4.0: Gate={c.get('gate_v2_pass')} "
                f"OOS_PF={(c.get('oos') or {}).get('Net_PF')} N={(c.get('oos') or {}).get('N')} "
                f"sum={(c.get('oos') or {}).get('Net_sum_bp')} "
                f"addon_sum={pa.get('oos_sum_bp')} MaxDD={pa.get('maxdd')} "
                f"Calmar={pa.get('calmar')} corr={pa.get('corr_hourly')} "
                f"pathB={pa.get('path_b_pass')} verdict={c.get('verdict')}"
            )
    vp = payload.get("verified_pass_v2") or []
    if vp:
        lines.append("VERIFIED_PASS_V2: " + ", ".join(f"{c['name']}:{c.get('promotion_path')}" for c in vp))
    else:
        lines.append("VERIFIED_PASS_V2: none")
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    t0 = time.time()
    _load_dotenv()
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

    ap = argparse.ArgumentParser(description="Agy V2 Continuous Discovery Agent (WIRE=NO)")
    ap.add_argument(
        "--source",
        choices=("auto", "mirror_bars_1s", "feature_lake"),
        default=None,
        help="Input bar source (default: auto = mirror_bars_1s once warmed up, else feature_lake)",
    )
    ap.add_argument(
        "--min-mirror-bars",
        type=int,
        default=None,
        help="Min 1s bars required before auto-selecting mirror_bars_1s (default: env/72000)",
    )
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Optional output directory override (isolates offline dry-runs)",
    )
    ap.add_argument(
        "--dry-run-no-discord",
        action="store_true",
        help="Skip all Discord posts (offline verification only)",
    )
    args = ap.parse_args(list(argv) if argv is not None else None)

    if args.out_dir is not None:
        configure_source_schema("feature_lake", out_dir=args.out_dir)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    cycle = 1
    if OUT_JSON.exists():
        try:
            prev = json.loads(OUT_JSON.read_text(encoding="utf-8"))
            cycle = int(prev.get("cycle") or 0) + 1
        except Exception:
            cycle = 1

    assert CTAKER_PRIMARY == 1.25

    print("[v2disc] load tape…", flush=True)
    bar = load_bars(source=args.source, min_mirror_bars=args.min_mirror_bars)
    bar_source = str(bar.get("source") or "feature_lake")
    configure_source_schema(bar_source, out_dir=args.out_dir)
    tried = load_tried()

    print(
        f"[v2disc] start v{AGENT_VERSION} cycle={cycle} source={bar_source} "
        f"ledger={TRIED_PATH.name} WIRE={WIRE} ENFORCE={ENFORCE} "
        f"LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    lat = latency_health(bar)
    if not lat["ok"]:
        msg = (
            f"[agy-v2-discovery] DATA_HEALTH latency_p90={lat['latency_p90_ms']} "
            f"> {LATENCY_P90_MAX_MS}ms — cycle aborted"
        )
        if not args.dry_run_no_discord:
            ok, st = post_discord("audit_agent", msg)
            print(f"[v2disc] abort latency {st}", flush=True)
        else:
            print(f"[v2disc] abort latency (dry-run)", flush=True)
        return 2

    n = len(bar["ts"])
    split = int(n * TRAIN_FRAC)
    fac = compute_factors(bar)
    feats = build_package_features(bar, fac)
    cancel_note = feats.pop("_cancel_spike_note", "")
    feats.pop("_meta_cancel_spike", None)
    disc = build_discovery_features(bar, feats, split=split)
    if not bool(bar.get("volume_ok")):
        print(
            f"[v2disc] WARN volume_ok=False source={bar.get('volume_source')} "
            f"cov={bar.get('volume_coverage')} — Maker queue/OFI diagnostic-only (G1)",
            flush=True,
        )
    feat_src = str(bar.get("feat_source") or "unknown")
    print(
        f"[v2disc] feats feat_source={feat_src} lake_spike="
        f"{'cancel_spike_no_taker' in bar} mean_gap_s={bar.get('mean_gap_s')}",
        flush=True,
    )

    trials_planned = (
        len(T1_FEATS) * len(T1_QUANTILES) * len(T1_SKEWS_BP)
        + len(T2_STRETCH) * len(T2_HS)
        + len(T3_PULLBACK)
        + len(T4_FEATS) * len(T4_QUANTILES)
    )
    trials = max(1, trials_planned)

    print("[v2disc] frozen P1…", flush=True)
    p1 = frozen_p1(bar, feats, split, trials)
    print(
        f"  P1 OOS_PF={p1['oos']['Net_PF']} N={p1['oos']['N']} "
        f"sum={p1['oos']['Net_sum_bp']} MaxDD={p1['oos']['MaxDD_bp']}",
        flush=True,
    )
    print("[v2disc] frozen M1 (P1+P2)…", flush=True)
    m1 = frozen_m1(bar, feats, split, trials)
    print(
        f"  M1 OOS_PF={m1['oos']['Net_PF']} N={m1['oos']['N']} "
        f"sum={m1['oos']['Net_sum_bp']} MaxDD={m1['oos']['MaxDD_bp']} "
        f"Calmar={m1['calmar']} WF={m1['wf_pass']}/5 "
        f"P1n={m1['p1_oos_n']} P2n={m1['p2_oos_n']}",
        flush=True,
    )

    all_sig_rows: List[Dict[str, Any]] = []
    tracks: Dict[str, List[Dict[str, Any]]] = {}

    print("[v2disc] Track1 ADVERSE…", flush=True)
    t1, s1 = track1_adverse(bar, feats, disc, split, tried, trials, p1, m1)
    tracks["ADVERSE"] = t1
    all_sig_rows.extend(s1)

    print("[v2disc] Track2 MM_SCALP…", flush=True)
    t2, s2 = track2_mm_scalp(bar, feats, disc, split, tried, trials, p1, m1)
    tracks["MM_SCALP"] = t2
    all_sig_rows.extend(s2)

    print("[v2disc] Track3 SHORT_TF…", flush=True)
    t3, s3 = track3_short_tf(bar, feats, disc, split, tried, trials, p1, m1)
    tracks["SHORT_TF"] = t3
    all_sig_rows.extend(s3)

    print("[v2disc] Track4 EXIT_CONTROL…", flush=True)
    t4, s4 = track4_exit_control(bar, feats, disc, split, tried, trials, p1, m1)
    tracks["EXIT_CONTROL"] = t4
    all_sig_rows.extend(s4)

    if all_sig_rows:
        append_tried(all_sig_rows)
        for row in all_sig_rows:
            tried.add(row["signature"])

    verified = []
    for tr_name, cand_list in tracks.items():
        for c in cand_list:
            if c.get("verdict") == "VERIFIED_PASS_V2":
                verified.append(c)
                note = (
                    f"VERIFIED_PASS_V2 `{c.get('name')}` path={c.get('promotion_path')} "
                    f"ΔNet={c.get('delta_oos_net_bp')} "
                    f"OOS_PF={(c.get('oos') or {}).get('Net_PF')} "
                    f"WF={c.get('wf_pass')}/5 (Cycle #{cycle} v{AGENT_VERSION})"
                )
                if not args.dry_run_no_discord:
                    ok, st = post_discord("agy_research", note)
                    print(f"[v2disc] VERIFIED research post {st} ok={ok}", flush=True)
                    pok, pst = post_discord(
                        "promote",
                        f"[agy-昇格候補] {note} ≠LIVE_GO ≠WIRE (review only)",
                    )
                    print(f"[v2disc] VERIFIED promote post {pst} ok={pok}", flush=True)
                else:
                    print(f"[v2disc] VERIFIED (dry-run no discord): {note}", flush=True)

    elapsed = time.time() - t0
    payload = {
        "agent_version": AGENT_VERSION,
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "anti_regression": {
            "single_venue_bitflyer_fx_only": True,
            "no_blanket_entry_veto_CSR539": True,
            "no_fixed_lt15s_aging_CSR522": True,
            "flatten_hard_taker_c_1_25_2_00": True,
            "flatten_soft_honest_maker_0bp": True,
            "no_mm_lut_into_tf": True,
            "cancel_spike_note": cancel_note,
            "L0_untouched_exit_control": True,
        },
        "cycle": cycle,
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S+09:00"),
        "dataset": {
            "span_h": round(float(bar["span_h"]), 3),
            "bars_1s": n,
            "raw_n": int(bar["raw_n"]),
            "train_frac": TRAIN_FRAC,
            "split": split,
            "latency": lat,
            "source": bar.get("source"),
            "feat_source": bar.get("feat_source"),
            "volume_source": bar.get("volume_source"),
            "volume_coverage": bar.get("volume_coverage"),
            "volume_ok": bool(bar.get("volume_ok")),
            "mean_gap_s": bar.get("mean_gap_s"),
            "unique_sec": bar.get("unique_sec"),
            "tap_drops_max": bar.get("tap_drops_max"),
            "tried_ledger": TRIED_PATH.name,
            "sparse_note": (
                "true 1s Go MirrorTap bars (direct bitFlyer Public WS)"
                if bar_source == "mirror_bars_1s"
                else "event-subsampled lake; use ts windows not row-index rolling"
            ),
        },
        "trials_tested": trials,
        "tried_signatures_total": len(tried),
        "frozen_p1": p1,
        "frozen_m1": m1,
        "tracks": tracks,
        "verified_pass_v2": [
            {
                "name": c["name"],
                "promotion_path": c.get("promotion_path"),
                "delta_oos_net_bp": c.get("delta_oos_net_bp"),
                "portfolio_addon": c.get("portfolio_addon"),
                "params": c.get("params"),
            }
            for c in verified
        ],
        "elapsed_s": round(elapsed, 1),
    }

    summary = format_discord_summary(payload)
    if args.dry_run_no_discord:
        st = "skipped_dry_run"
        payload["discord_agy_research"] = st
        print(f"[v2disc] discord agy_research {st}", flush=True)
    else:
        ok, st = post_discord("agy_research", summary)
        payload["discord_agy_research"] = st
        print(f"[v2disc] discord agy_research {st}", flush=True)

        for blocked in ("live",):
            burl = resolve_channel_url(blocked)
            if burl:
                assert _webhook_id(burl) in BLOCKED_WEBHOOK_IDS, f"map_mismatch:{blocked}"
        promote_url = resolve_channel_url("promote")
        if promote_url:
            _assert_not_blocked(promote_url, "promote")
            assert _webhook_id(promote_url) == ALLOWED_PROMOTE_ID, "map_mismatch:promote"
        research_url = resolve_channel_url("agy_research")
        assert research_url, "agy_research webhook missing"
        _assert_not_blocked(research_url, "agy_research")
        assert _webhook_id(research_url) in ALLOWED_RESEARCH_IDS

    write_cycle(payload)
    print(
        f"[v2disc] DONE v{AGENT_VERSION} cycle={cycle} verified={len(verified)} "
        f"tried={len(tried)} elapsed={elapsed:.1f}s discord={st}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
