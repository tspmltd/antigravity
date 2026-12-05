# -*- coding: utf-8 -*-
"""4-strategy entry anatomy + MM×TF regime gating counterfactual (READ-ONLY).

Targets:
  TF: TF_TAKER_TREND_VR20_IMB85_120, TF_BREAKOUT_FLOW_EV_900, TF_OVERHEAT_STALL_900
  MM: MS1x2_PROT_MODEL_D, MS1_D2xS10_PROT

Hard locks: never touch systemd / live / shadow units; never submit orders.
Outputs ONLY under data/research/signal_interaction/.
"""
from __future__ import annotations


# --- AGY governance lock (Gate a) ---
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

import argparse
import json
import math
import os
import statistics as stats
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
JST = timezone(timedelta(hours=9))

TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"
MM_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
SHADOW_INTENTS = ROOT / "data" / "live" / "unified_shadow" / "runtime100_intents.jsonl"
LANE_B_INTENTS = ROOT / "data" / "live" / "unified_shadow" / "lane_b_intents.jsonl"

CORE_TF = (
    "TF_TAKER_TREND_VR20_IMB85_120",
    "TF_BREAKOUT_FLOW_EV_900",
    "TF_OVERHEAT_STALL_900",
)
CORE_MM = ("MS1x2_PROT_MODEL_D", "MS1_D2xS10_PROT")
SHORT = {
    "TF_TAKER_TREND_VR20_IMB85_120": "TAKER_TREND",
    "TF_BREAKOUT_FLOW_EV_900": "BREAKOUT",
    "TF_OVERHEAT_STALL_900": "OVERHEAT",
    "MS1x2_PROT_MODEL_D": "MS1x2_MODEL_D",
    "MS1_D2xS10_PROT": "MS1_D2xS10",
}
TF_ALIASES = {
    "TF_BREAKOUT_FLOW_900": "TF_BREAKOUT_FLOW_EV_900",
    "TF_BREAKOUT_FLOW_EV_900": "TF_BREAKOUT_FLOW_EV_900",
    "TF_TAKER_TREND_VR20_IMB85_120": "TF_TAKER_TREND_VR20_IMB85_120",
    "TF_OVERHEAT_STALL_900": "TF_OVERHEAT_STALL_900",
}
MM_ALIASES = {
    "MS1x2_PROT_MODEL_D": "MS1x2_PROT_MODEL_D",
    "MS1_D2xS10_PROT": "MS1_D2xS10_PROT",
    "MS1_D2xS10": "MS1_D2xS10_PROT",
}
MIN_N = 30


# ---------------------------------------------------------------------------
# Code-level anatomy (static from source audit)
# ---------------------------------------------------------------------------
ENTRY_LOGIC: Dict[str, Any] = {
    "TF_TAKER_TREND_VR20_IMB85_120": {
        "sleeve": "TF",
        "feature": "taker_trend_10s_vr20_imb85_long",
        "signal_type": "Edge",
        "entry_predicates": [
            "10s taker volume ratio VR10 >= 2.0 vs 15m mean rate",
            "10s |buy-sell|/vol imb >= 0.85",
            "signed flow > 0 (long-only tip; shorts stored as 0)",
            "feature tip cooldown COOLDOWN_S=60s after fire",
            "TfTipStateMachine: pulse!=0 AND now>=cool_until (post-exit COOLDOWN_S=2s from tf_dryrun.engine)",
        ],
        "lookback": {"VR/imb": "10s prints", "baseline_vol": "15m", "feature_cd": "60s"},
        "reset": "Tip returns to 0 next ticks until next edge (cooldown-gated). Position sticky via HOLD until exit.",
        "exit": [
            "fixed horizon_s=120",
            "TP +8bp / SL -20bp",
            "HOLD while open even if tip quiet (level-sticky position)",
        ],
        "source_files": [
            "scripts/portfolio_runtime/features_incremental.py",
            "scripts/portfolio_runtime/tf_brain.py",
            "scripts/research/tf_dryrun/strategies.py",
        ],
    },
    "TF_BREAKOUT_FLOW_EV_900": {
        "sleeve": "TF",
        "feature": "breakout_flow_900s",
        "signal_type": "Edge",
        "entry_predicates": [
            "mid within 5% of 900s high (low) AND flow_ema >0 (<0)",
            "900s hi/lo mono window; flow_ema = 0.9*prev+0.1*(buy-sell)",
            "feature tip cooldown 60s",
            "TfTipStateMachine pulse entry → sticky HOLD",
        ],
        "lookback": {"breakout_range": "900s", "flow_ema": "tick EMA", "feature_cd": "60s"},
        "reset": "Edge tip zeros after fire until cooldown; position holds.",
        "exit": [
            "horizon_s=900",
            "TP +100bp / SL -90bp",
            "ev_mode=True: EV stagnation (held>=180s & mfe<8bp & unreal<0) or unreal<=-45bp EXIT_EV_SURGE",
        ],
        "source_files": [
            "scripts/portfolio_runtime/features_incremental.py",
            "scripts/portfolio_runtime/tf_brain.py",
            "scripts/research/tf_dryrun/strategies.py",
        ],
    },
    "TF_OVERHEAT_STALL_900": {
        "sleeve": "TF",
        "feature": "overheat_stall_rev",
        "signal_type": "Edge",
        "entry_predicates": [
            "|ret_ema| >= 3.0 bp (EMA of mid returns)",
            "stall_s >= 2.0s since last |ret_bp|>=0.5 move",
            "fade: oh = -1 if ret_ema>0 else +1",
            "feature tip cooldown 60s",
        ],
        "lookback": {"ret_ema": "tick EMA", "stall": ">=2s quiet", "feature_cd": "60s"},
        "reset": "Edge tip; sticky HOLD while open.",
        "exit": ["horizon_s=900", "TP +15bp / SL -35bp", "HOLD until horizon/TP/SL"],
        "source_files": [
            "scripts/portfolio_runtime/features_incremental.py",
            "scripts/portfolio_runtime/tf_brain.py",
            "scripts/research/tf_dryrun/strategies.py",
        ],
        "note": "Shadow runtime100 intents currently show 0 OVERHEAT ENTRY_QUOTE (tip rarely fires in live 100ms path).",
    },
    "MM_LANE_B": {
        "strategies": ["MS1x2_PROT_MODEL_D", "MS1_D2xS10_PROT"],
        "signal_type": "Level",
        "entry_predicates": {
            "MS1x2_PROT_MODEL_D": [
                "BUY if ofi>0 AND wobi>=0.20; SELL if ofi<0 AND wobi<=-0.20",
                "wobi = clip(micro_skew_bp/5 + 0.25*ofi10, ±1,1)",
                "post-only quote at BBO; honest maker fill on tape hit / BBO cross",
            ],
            "MS1_D2xS10_PROT": [
                "spread_bp >= 1.5",
                "same-side ofi & wobi>=|0.20|",
                "cancel_spread sign agrees; td_2s (2s taker delta) agrees",
            ],
        },
        "reset": "Signal re-evaluated every tick while flat (level). Entry quote stays until fill/cancel.",
        "exit": [
            "TP post +1.5bp (Model D path)",
            "IH flatten / PROT / repeg flatten",
            "max-hold / soft exits via decide_strategy (mm_brain / lane_b)",
        ],
        "source_files": [
            "scripts/portfolio_runtime/lane_b_maker.py",
            "scripts/portfolio_runtime/mm_brain.py",
        ],
    },
    "A1_E2_overlay": {
        "note": "Live Warm Path nets TF legs via a1_net_target then E2 exit machine; does not change tip edge semantics but can flatten early (wall/p_hardstop/ContEV).",
        "source_files": ["scripts/portfolio_runtime/a1_e2_brain.py"],
    },
}


@dataclass
class Trade:
    sid: str
    side: str
    entry_ts: float
    exit_ts: float
    pnl_bp: float
    hold_s: float
    entry_px: float = 0.0
    mae_bp: float = 0.0
    source: str = ""
    mfe_bp: float = 0.0


@dataclass
class Interval:
    sid: str
    side: str
    t0: float
    t1: float
    source: str = ""


def _now_jst() -> datetime:
    return datetime.now(JST)


def _parse_ts(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        if isinstance(v, (int, float)):
            x = float(v)
            # wall_ms vs unix
            if x > 1e12:
                return x / 1000.0
            return x
        dt = datetime.fromisoformat(str(v))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.timestamp()
    except Exception:
        return None


def _pct(xs: Sequence[float], q: float) -> float:
    if not xs:
        return float("nan")
    ys = sorted(xs)
    if len(ys) == 1:
        return float(ys[0])
    pos = (len(ys) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(ys[lo])
    w = pos - lo
    return float(ys[lo] * (1 - w) + ys[hi] * w)


def _metrics(pnls: Sequence[float], maes: Optional[Sequence[float]] = None) -> Dict[str, Any]:
    n = len(pnls)
    if n == 0:
        return {
            "N": 0,
            "WR": None,
            "PF": None,
            "mean_bp": None,
            "sum_bp": 0.0,
            "max_mae_bp": None,
            "flag_low_n": True,
        }
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    gw = sum(wins)
    gl = abs(sum(losses))
    pf = (gw / gl) if gl > 1e-12 else (float("inf") if gw > 0 else 0.0)
    out = {
        "N": n,
        "WR": 100.0 * len(wins) / n,
        "PF": float(pf) if math.isfinite(pf) else None,
        "mean_bp": float(stats.fmean(pnls)),
        "sum_bp": float(sum(pnls)),
        "max_mae_bp": float(max(maes)) if maes else None,
        "flag_low_n": n < MIN_N,
    }
    return out


def _maxdd(pnls: Sequence[float]) -> float:
    eq = 0.0
    peak = 0.0
    dd = 0.0
    for x in pnls:
        eq += float(x)
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return float(dd)


def load_tf_trades() -> List[Trade]:
    out: List[Trade] = []
    if not TF_LEDGER.exists():
        return out
    with TF_LEDGER.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            raw = str(r.get("strategy_id") or "")
            sid = TF_ALIASES.get(raw)
            if sid is None or sid not in CORE_TF:
                continue
            et = _parse_ts(r.get("entry_ts"))
            xt = _parse_ts(r.get("exit_ts"))
            if et is None or xt is None or r.get("pnl_bp") is None:
                continue
            out.append(
                Trade(
                    sid=sid,
                    side=str(r.get("side") or "BUY").upper(),
                    entry_ts=float(et),
                    exit_ts=float(xt),
                    pnl_bp=float(r["pnl_bp"]),
                    hold_s=float(r.get("hold_s") or max(0.0, xt - et)),
                    entry_px=float(r.get("entry_px") or 0.0),
                    source="tf_dryrun",
                )
            )
    return out


def load_mm_trades() -> List[Trade]:
    out: List[Trade] = []
    if not MM_LEDGER.exists():
        return out
    with MM_LEDGER.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            raw = str(r.get("strategy") or "")
            sid = MM_ALIASES.get(raw)
            if sid is None or sid not in CORE_MM:
                continue
            et = _parse_ts(r.get("entry_time") or r.get("time"))
            xt = _parse_ts(r.get("exit_time") or r.get("time"))
            if et is None or xt is None or r.get("ret_bp") is None:
                continue
            out.append(
                Trade(
                    sid=sid,
                    side=str(r.get("side") or "BUY").upper(),
                    entry_ts=float(et),
                    exit_ts=float(xt),
                    pnl_bp=float(r["ret_bp"]),
                    hold_s=float(r.get("hold_s") or max(0.0, xt - et)),
                    entry_px=float(r.get("entry_px") or 0.0),
                    mae_bp=float(r.get("mae_bp") or 0.0),
                    mfe_bp=float(r.get("mfe_bp") or 0.0),
                    source="unified_ledger",
                )
            )
    return out


def shadow_tf_firing_profile(path: Path = SHADOW_INTENTS) -> Dict[str, Any]:
    """ENTRY_QUOTE firings + continuous HOLD ON duration from shadow intents."""
    entries: Dict[str, List[float]] = {s: [] for s in CORE_TF}
    # track open hold segments: sid -> (t0, last_seen, side)
    open_seg: Dict[str, Tuple[float, float, str]] = {}
    holds: Dict[str, List[float]] = {s: [] for s in CORE_TF}
    t_min = None
    t_max = None
    n_rows = 0
    if not path.exists():
        return {"error": f"missing {path}"}

    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            n_rows += 1
            ts = _parse_ts(r.get("ts_jst") or r.get("tip_wall_ms"))
            if ts is None:
                continue
            t_min = ts if t_min is None else min(t_min, ts)
            t_max = ts if t_max is None else max(t_max, ts)
            present = set()
            for it in r.get("intents") or []:
                sid = TF_ALIASES.get(str(it.get("strategy_id") or ""))
                if sid is None or sid not in CORE_TF:
                    continue
                reason = str(it.get("reason") or "")
                side = str(it.get("side") or "BUY").upper()
                if reason.startswith("ENTRY"):
                    entries[sid].append(ts)
                if reason in ("HOLD", "ENTRY_QUOTE") or reason.startswith("ENTRY"):
                    present.add(sid)
                    if sid not in open_seg:
                        open_seg[sid] = (ts, ts, side)
                    else:
                        t0, _, s0 = open_seg[sid]
                        open_seg[sid] = (t0, ts, s0)
                if reason.startswith("EXIT"):
                    if sid in open_seg:
                        t0, t1, _ = open_seg.pop(sid)
                        holds[sid].append(max(0.0, t1 - t0))
            # close segments that disappeared this row (no HOLD/ENTRY)
            for sid in list(open_seg):
                if sid not in present:
                    t0, t1, _ = open_seg.pop(sid)
                    holds[sid].append(max(0.0, t1 - t0))

    for sid, seg in open_seg.items():
        t0, t1, _ = seg
        holds[sid].append(max(0.0, t1 - t0))

    span_h = ((t_max - t_min) / 3600.0) if (t_min is not None and t_max and t_max > t_min) else 0.0
    out: Dict[str, Any] = {
        "source": str(path),
        "intent_rows": n_rows,
        "span_h": span_h,
        "t_min_jst": datetime.fromtimestamp(t_min, JST).isoformat() if t_min else None,
        "t_max_jst": datetime.fromtimestamp(t_max, JST).isoformat() if t_max else None,
        "by_strategy": {},
    }
    for sid in CORE_TF:
        ets = entries[sid]
        gaps = [ets[i] - ets[i - 1] for i in range(1, len(ets))]
        hs = holds[sid]
        out["by_strategy"][sid] = {
            "N_firings": len(ets),
            "firings_per_hour": (len(ets) / span_h) if span_h > 0 else None,
            "on_duration_s_mean": float(stats.fmean(hs)) if hs else None,
            "on_duration_s_median": float(stats.median(hs)) if hs else None,
            "interarrival_s": {
                "p10": _pct(gaps, 0.10),
                "p50": _pct(gaps, 0.50),
                "p90": _pct(gaps, 0.90),
                "n_gaps": len(gaps),
            },
            "hold_segments_n": len(hs),
        }
    return out


def dryrun_tf_intervals(trades: List[Trade]) -> List[Interval]:
    return [
        Interval(sid=t.sid, side=t.side, t0=t.entry_ts, t1=t.exit_ts, source=t.source)
        for t in trades
        if t.exit_ts > t.entry_ts
    ]


def active_tfs_at(ts: float, intervals: Sequence[Interval]) -> List[Interval]:
    return [iv for iv in intervals if iv.t0 <= ts < iv.t1]


def classify_mm_state(
    mm: Trade,
    intervals: Sequence[Interval],
    *,
    pre_stall_frac: float = 0.20,
    pre_stall_max_s: float = 60.0,
) -> Dict[str, Any]:
    """Return state bucket + same/opposing vs dominant TF."""
    active = active_tfs_at(mm.entry_ts, intervals)
    # PRE_STALL: inside a TF hold and within last frac of that hold
    pre = []
    for iv in intervals:
        if not (iv.t0 <= mm.entry_ts < iv.t1):
            continue
        hold = max(1e-6, iv.t1 - iv.t0)
        rem = iv.t1 - mm.entry_ts
        if rem <= min(pre_stall_max_s, pre_stall_frac * hold) and iv.sid in (
            "TF_TAKER_TREND_VR20_IMB85_120",
            "TF_BREAKOUT_FLOW_EV_900",
        ):
            pre.append(iv)

    if not active:
        return {
            "state": "TF_IDLE",
            "state_id": 0,
            "tf_sid": None,
            "tf_side": None,
            "relation": "n/a",
            "n_active": 0,
        }

    # Dominant = most recently started
    dom = max(active, key=lambda iv: iv.t0)
    if pre and dom.sid in (
        "TF_TAKER_TREND_VR20_IMB85_120",
        "TF_BREAKOUT_FLOW_EV_900",
    ):
        # Prefer PRE_STALL when near exit of trend/breakout
        state = "PRE_STALL_HIGH_VOL"
        state_id = 4
        dom = max(pre, key=lambda iv: iv.t0)
    elif dom.sid == "TF_TAKER_TREND_VR20_IMB85_120":
        state, state_id = "TAKER_TREND_ACTIVE", 1
    elif dom.sid == "TF_BREAKOUT_FLOW_EV_900":
        state, state_id = "BREAKOUT_ACTIVE", 2
    else:
        state, state_id = "OVERHEAT_STALL_ACTIVE", 3

    if mm.side == dom.side:
        rel = "same_side"
    else:
        rel = "opposing_side"
    return {
        "state": state,
        "state_id": state_id,
        "tf_sid": dom.sid,
        "tf_side": dom.side,
        "relation": rel,
        "n_active": len(active),
        "active_sids": [iv.sid for iv in active],
    }


def overlap_time_share(intervals: Sequence[Interval]) -> Dict[str, Any]:
    """Approximate % of union timeline in each exclusive TF state (priority TAKER>BREAKOUT>OVERHEAT)."""
    if not intervals:
        return {}
    t0 = min(iv.t0 for iv in intervals)
    t1 = max(iv.t1 for iv in intervals)
    # 1s grid over union (cap to avoid huge)
    span = t1 - t0
    step = 1.0 if span <= 200_000 else max(1.0, span / 100_000)
    counts = Counter()
    n = 0
    t = t0
    while t < t1:
        act = active_tfs_at(t, intervals)
        n += 1
        if not act:
            counts["TF_IDLE"] += 1
        else:
            sids = {iv.sid for iv in act}
            if "TF_TAKER_TREND_VR20_IMB85_120" in sids:
                counts["TAKER_TREND"] += 1
            elif "TF_BREAKOUT_FLOW_EV_900" in sids:
                counts["BREAKOUT_FLOW"] += 1
            elif "TF_OVERHEAT_STALL_900" in sids:
                counts["OVERHEAT_STALL"] += 1
            else:
                counts["OTHER"] += 1
        t += step
    total = max(1, n)
    return {
        "step_s": step,
        "span_s": span,
        "samples": n,
        "pct": {k: 100.0 * v / total for k, v in counts.items()},
        "counts": dict(counts),
    }


def mm_decomposition(mm: List[Trade], tf_iv: List[Interval]) -> Dict[str, Any]:
    buckets: Dict[str, List[Trade]] = defaultdict(list)
    tagged = []
    for tr in mm:
        st = classify_mm_state(tr, tf_iv)
        key = st["state"] if st["state"] == "TF_IDLE" else f"{st['state']}|{st['relation']}"
        buckets[key].append(tr)
        tagged.append({**asdict(tr), **st, "bucket": key})

    table = {}
    for k, rows in sorted(buckets.items()):
        table[k] = _metrics([r.pnl_bp for r in rows], [r.mae_bp for r in rows])
        table[k]["by_sid"] = {
            sid: _metrics([r.pnl_bp for r in rows if r.sid == sid], [r.mae_bp for r in rows if r.sid == sid])
            for sid in CORE_MM
        }
    return {"buckets": table, "n_mm": len(mm), "tagged_n": len(tagged)}


def simulate_rules(mm: List[Trade], tf_iv: List[Interval], tf_trades: List[Trade]) -> Dict[str, Any]:
    """Baseline + R1–R4 on MM trades; TF PnL always included in portfolio sum."""
    tf_pnls = [t.pnl_bp for t in sorted(tf_trades, key=lambda x: x.exit_ts)]
    tf_sum = sum(tf_pnls)
    tf_m = _metrics(tf_pnls)

    def tf_active_kinds(ts: float) -> set:
        act = active_tfs_at(ts, tf_iv)
        return {iv.sid for iv in act}

    def is_trendish(sids: set) -> bool:
        return bool(
            sids
            & {
                "TF_TAKER_TREND_VR20_IMB85_120",
                "TF_BREAKOUT_FLOW_EV_900",
            }
        )

    def resume_r4(ts: float) -> bool:
        """Resume if no trend TF started in last 45s OR only OVERHEAT active / idle."""
        sids = tf_active_kinds(ts)
        if not is_trendish(sids):
            return True
        # still in trend/breakout hold — resume only after 45s from that interval start
        for iv in active_tfs_at(ts, tf_iv):
            if iv.sid in (
                "TF_TAKER_TREND_VR20_IMB85_120",
                "TF_BREAKOUT_FLOW_EV_900",
            ):
                if (ts - iv.t0) >= 45.0:
                    return True
                return False
        return True

    rules = {
        "Baseline": lambda tr, st: True,
        "R1_FullPauseAnyTF": lambda tr, st: st["state"] == "TF_IDLE",
        "R2_TrendOnlyPause": lambda tr, st: st["state"]
        in ("TF_IDLE", "OVERHEAT_STALL_ACTIVE")
        or (
            st["state"] == "PRE_STALL_HIGH_VOL"
            and st.get("tf_sid") == "TF_OVERHEAT_STALL_900"
        ),
        "R3_OpposingPauseSkew": lambda tr, st: (
            st["state"] == "TF_IDLE"
            or st["state"] == "OVERHEAT_STALL_ACTIVE"
            or st["relation"] == "same_side"
        ),
        "R4_FlowDecayResume": lambda tr, st: resume_r4(tr.entry_ts),
    }

    out = {}
    for name, keep_fn in rules.items():
        kept = []
        skipped = []
        for tr in sorted(mm, key=lambda x: x.exit_ts):
            st = classify_mm_state(tr, tf_iv)
            if keep_fn(tr, st):
                kept.append(tr)
            else:
                skipped.append(tr)
        mm_pnls = [t.pnl_bp for t in kept]
        port = tf_pnls + mm_pnls
        # BadSkip = skipped winners; GoodSkip = skipped losers
        bad = [t for t in skipped if t.pnl_bp > 0]
        good = [t for t in skipped if t.pnl_bp <= 0]
        n_skip = max(1, len(skipped))
        out[name] = {
            "mm_kept_N": len(kept),
            "mm_skipped_N": len(skipped),
            "mm": _metrics(mm_pnls, [t.mae_bp for t in kept]),
            "tf": tf_m,
            "portfolio": {
                **_metrics(port),
                "MaxDD_bp": _maxdd(port),
                "sum_bp": float(sum(port)),
            },
            "BadSkip_pct": 100.0 * len(bad) / n_skip if skipped else 0.0,
            "GoodSkip_pct": 100.0 * len(good) / n_skip if skipped else 0.0,
            "BadSkip_sum_bp": float(sum(t.pnl_bp for t in bad)),
            "GoodSkip_sum_bp": float(sum(t.pnl_bp for t in good)),
            "starvation_flag": len(kept) < max(10, int(0.3 * len(mm))),
        }
    return out


def render_md(report: Dict[str, Any]) -> str:
    lines = []
    lines.append("# 4-Strategy Regime-Gating Report (READ-ONLY)")
    lines.append("")
    lines.append(f"- Generated: `{report['generated_jst']}`")
    lines.append(f"- AUTO_APPLY_LIVE: `False` / live units untouched")
    lines.append(f"- Sources: TF ledger `{TF_LEDGER.name}`, MM ledger `{MM_LEDGER.name}`, shadow `{SHADOW_INTENTS.name}`")
    lines.append("")
    lines.append("## 1. Entry logic & signal type")
    lines.append("")
    lines.append("| Strategy | Sleeve | Signal | Entry gist | Exit |")
    lines.append("|---|---|---|---|---|")
    for sid in CORE_TF:
        e = ENTRY_LOGIC[sid]
        lines.append(
            f"| `{sid}` | TF | **{e['signal_type']}** | `{e['feature']}` + tip CD60s | "
            f"{'; '.join(e['exit'][:2])} |"
        )
    mm = ENTRY_LOGIC["MM_LANE_B"]
    lines.append(
        f"| MM Lane B | MM | **{mm['signal_type']}** | ModelD OFI×WOBI±0.20 / D2xS10 spread≥1.5bp | "
        f"TP/IH/PROT/repeg |"
    )
    lines.append("")
    lines.append("## 2. Shadow firing profile")
    lines.append("")
    fp = report["firing_profile"]["by_strategy"]
    lines.append("| Strategy | N | /hour | ON mean_s | ON med_s | gap P10/P50/P90 |")
    lines.append("|---|---:|---:|---:|---:|---|")
    for sid in CORE_TF:
        s = fp.get(sid, {})
        ia = s.get("interarrival_s") or {}
        lines.append(
            f"| `{SHORT[sid]}` | {s.get('N_firings')} | {s.get('firings_per_hour')} | "
            f"{s.get('on_duration_s_mean')} | {s.get('on_duration_s_median')} | "
            f"{ia.get('p10')}/{ia.get('p50')}/{ia.get('p90')} |"
        )
    ov = report.get("overlap_pct") or {}
    lines.append("")
    lines.append(f"Overlap % (dryrun TF intervals, priority TAKER>BREAKOUT>OVERHEAT): `{ov.get('pct')}`")
    lines.append("")
    lines.append("## 3. MM PnL by TF state")
    lines.append("")
    lines.append("| Bucket | N | WR% | PF | mean_bp | sum_bp | max_mae | low_N |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---|")
    for k, m in report["mm_decomp"]["buckets"].items():
        flag = "⚠" if m.get("flag_low_n") else ""
        lines.append(
            f"| `{k}` | {m['N']} | {m['WR']} | {m['PF']} | {m['mean_bp']} | {m['sum_bp']} | "
            f"{m['max_mae_bp']} | {flag} |"
        )
    lines.append("")
    lines.append("## 4. Counterfactual rules")
    lines.append("")
    lines.append(
        "| Rule | port sum_bp | port PF | MaxDD_bp | WR% | MM kept N | BadSkip% | GoodSkip% | starve |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for name, r in report["counterfactual"].items():
        p = r["portfolio"]
        lines.append(
            f"| `{name}` | {p['sum_bp']} | {p['PF']} | {p['MaxDD_bp']} | {p['WR']} | "
            f"{r['mm_kept_N']} | {r['BadSkip_pct']} | {r['GoodSkip_pct']} | "
            f"{'⚠' if r['starvation_flag'] else ''} |"
        )
    lines.append("")
    lines.append("## Recommendation")
    lines.append("")
    lines.append(report.get("recommendation", ""))
    lines.append("")
    return "\n".join(lines)


def pick_recommendation(cf: Dict[str, Any]) -> str:
    # Maximize PF among non-starving; break ties by MaxDD (less negative) then sum_bp
    cands = []
    for name, r in cf.items():
        if r.get("starvation_flag") and name != "Baseline":
            # still consider but penalize
            pass
        p = r["portfolio"]
        pf = p.get("PF")
        if pf is None:
            pf = 0.0
        cands.append(
            (
                0 if r.get("starvation_flag") else 1,
                float(pf),
                float(p.get("MaxDD_bp") or 0.0),
                float(p.get("sum_bp") or 0.0),
                name,
                r,
            )
        )
    cands.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
    best = cands[0]
    name = best[4]
    r = best[5]
    return (
        f"Best non-starving (or least-starved) rule: **{name}** — "
        f"portfolio PF={r['portfolio'].get('PF')}, sum_bp={r['portfolio'].get('sum_bp')}, "
        f"MaxDD_bp={r['portfolio'].get('MaxDD_bp')}, "
        f"BadSkip%={r['BadSkip_pct']:.1f}, GoodSkip%={r['GoodSkip_pct']:.1f}, "
        f"MM kept={r['mm_kept_N']}."
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = ap.parse_args()
    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    tf_trades = load_tf_trades()
    mm_trades = load_mm_trades()
    tf_iv = dryrun_tf_intervals(tf_trades)
    firing = shadow_tf_firing_profile()
    overlap = overlap_time_share(tf_iv)
    decomp = mm_decomposition(mm_trades, tf_iv)
    cf = simulate_rules(mm_trades, tf_iv, tf_trades)
    reco = pick_recommendation(cf)

    report = {
        "generated_jst": _now_jst().isoformat(),
        "AUTO_APPLY_LIVE": False,
        "WIRE": "NO",
        "LIVE": "OFF",
        "entry_logic": ENTRY_LOGIC,
        "firing_profile": firing,
        "overlap_pct": overlap,
        "n_tf_trades": {sid: sum(1 for t in tf_trades if t.sid == sid) for sid in CORE_TF},
        "n_mm_trades": {sid: sum(1 for t in mm_trades if t.sid == sid) for sid in CORE_MM},
        "mm_decomp": decomp,
        "counterfactual": cf,
        "recommendation": reco,
        "sources": {
            "tf_ledger": str(TF_LEDGER),
            "mm_ledger": str(MM_LEDGER),
            "shadow_intents": str(SHADOW_INTENTS),
            "lane_b_intents": str(LANE_B_INTENTS),
        },
    }

    md = render_md(report)
    (out_dir / "regime_gating_report.md").write_text(md, encoding="utf-8")
    (out_dir / "regime_gating_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    # also refresh latest pointers for convenience (research dir only)
    (out_dir / "regime_gating_latest.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"\n[wrote] {out_dir / 'regime_gating_report.md'}")
    print(f"[wrote] {out_dir / 'regime_gating_report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
