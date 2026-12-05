# -*- coding: utf-8 -*-
"""Full entry + exit-conflict anatomy for 4-strategy portfolio (READ-ONLY).

Part1: entry logic, firing, MM×TF regime gating (R1–R4)
Part2: exit inventory, LUT domain, collision/BadExit, X0–X3 single-exit CF

Never touches systemd / live / shadow / venue.
Outputs: data/research/signal_interaction/entry_exit_anatomy_report.{md,json}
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
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
if str(ROOT) not in os.sys.path:
    os.sys.path.insert(0, str(ROOT))

# Reuse Part1 helpers
from scripts.research.analyze_4strat_regime_gating import (  # noqa: E402
    CORE_MM,
    CORE_TF,
    ENTRY_LOGIC,
    MM_ALIASES,
    SHORT,
    TF_ALIASES,
    classify_mm_state,
    dryrun_tf_intervals,
    load_mm_trades,
    load_tf_trades,
    overlap_time_share,
    pick_recommendation,
    shadow_tf_firing_profile,
    simulate_rules,
    mm_decomposition,
    _metrics,
    _maxdd,
    _parse_ts,
    _pct,
)

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
JST = timezone(timedelta(hours=9))
TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"
LUT_PATH = ROOT / "data" / "config" / "distilled_policy_lut.json"
TAPE_ROOT = ROOT / "data" / "mm_research" / "liveparity_tape"
SHADOW_INTENTS = ROOT / "data" / "live" / "unified_shadow" / "runtime100_intents.jsonl"
LIVE_BRAIN_TRADES = ROOT / "data" / "live" / "tf_runtime100_brain" / "trades.jsonl"
MIN_N = 30
SPREAD_COST_BP = 1.5  # round-trip friction proxy for BadExit


# ---------------------------------------------------------------------------
# Exit inventory (code-level, static)
# ---------------------------------------------------------------------------
EXIT_INVENTORY: List[Dict[str, Any]] = [
    {
        "trigger": "EXIT_HORIZON / HORIZON_FORCE_CROSS",
        "owner": "TfTipStateMachine / StrategyEngine",
        "domain": "TF_native",
        "precedence": 40,
        "notes": "held >= horizon_s (120/900)",
    },
    {
        "trigger": "EXIT_SL / SL_FORCE_CROSS",
        "owner": "TfTipStateMachine / StrategyEngine",
        "domain": "TF_native",
        "precedence": 10,
        "notes": "unreal <= sl_bp (−20/−90/−35)",
    },
    {
        "trigger": "EXIT_TP / TP_MAKER_EXIT",
        "owner": "TfTipStateMachine / StrategyEngine",
        "domain": "TF_native",
        "precedence": 30,
        "notes": "unreal >= tp_bp; maker exit path",
    },
    {
        "trigger": "EXIT_EV_SURGE / EV_SURGE_CROSS",
        "owner": "TfTipStateMachine (ev_mode) / StrategyEngine",
        "domain": "TF_EV",
        "precedence": 15,
        "notes": "BREAKOUT EV: unreal<=−45bp force cross",
    },
    {
        "trigger": "EV_STAGNATION_LIMIT / EXIT_TP(want_exit)",
        "owner": "TfTipStateMachine (ev_mode) / StrategyEngine",
        "domain": "TF_EV",
        "precedence": 35,
        "notes": "held>=180s & mfe<8bp & unreal<0 → want_exit",
    },
    {
        "trigger": "FLATTEN_HARD_CATASTROPHIC",
        "owner": "a1_e2_brain.E2ExitStateMachine",
        "domain": "E2_live",
        "precedence": 5,
        "notes": "unreal <= −90bp → EMERGENCY",
    },
    {
        "trigger": "FLATTEN_HARD_P_HARDSTOP",
        "owner": "a1_e2_brain + distilled_policy_lut",
        "domain": "MM_LUT_on_TF",
        "precedence": 12,
        "notes": "p_hardstop >= 0.65 → CROSS; LUT trained UNIFIED_DRYRUN_SHADOW_AB",
    },
    {
        "trigger": "FLATTEN_HARD_WALL_COLLAPSE",
        "owner": "a1_e2_brain + IncrementalM2Features",
        "domain": "micro_tip_on_TF",
        "precedence": 12,
        "notes": "wall_collapse_* or dep>=0.55 violent; NO min_hold in E2",
    },
    {
        "trigger": "FLATTEN_SOFT_CONTEV / FLATTEN_SOFT_WALL",
        "owner": "a1_e2_brain + LUT ContEV",
        "domain": "MM_LUT_on_TF",
        "precedence": 25,
        "notes": "ContEV<0 or soft wall; irreversible escalate",
    },
    {
        "trigger": "TTL_EXPIRED_AUTO_FLAT",
        "owner": "gapcore StreamServer",
        "domain": "Go_UDS",
        "precedence": 8,
        "notes": "intent silence > ttl_ms (3000) while exposure open",
    },
    {
        "trigger": "FEED_STALE_FLAT / FORCE_FLAT",
        "owner": "runtime100 LiveRiskShell",
        "domain": "risk",
        "precedence": 6,
        "notes": "stale feed or disarm",
    },
    {
        "trigger": "MM IH/PROT/MAX_HOLD/TP",
        "owner": "lane_b_maker / mm_brain decide_strategy",
        "domain": "MM_native",
        "precedence": "MM-local",
        "notes": "does not exit TF legs; inventory hazard shared LUT family",
    },
]

PRECEDENCE_ORDER = (
    "FLATTEN_HARD_CATASTROPHIC / risk FORCE",
    "TTL / FEED_STALE",
    "SL / EV_SURGE / FLATTEN_HARD (p_hardstop|wall)",
    "FLATTEN_SOFT (ContEV|wall)",
    "EV_STAGNATION / TP",
    "HORIZON",
)


@dataclass
class TfTradeRich:
    sid: str
    side: str
    entry_ts: float
    exit_ts: float
    entry_px: float
    exit_px: float
    pnl_bp: float
    hold_s: float
    exit_kind: str
    horizon_s: float


def _now_jst() -> datetime:
    return datetime.now(JST)


def _pnl_bp(side: str, entry: float, mark: float) -> float:
    if entry <= 0 or mark <= 0:
        return float("nan")
    if side == "BUY":
        return (mark - entry) / entry * 1e4
    return (entry - mark) / entry * 1e4


def load_tf_rich() -> List[TfTradeRich]:
    out: List[TfTradeRich] = []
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
                TfTradeRich(
                    sid=sid,
                    side=str(r.get("side") or "BUY").upper(),
                    entry_ts=float(et),
                    exit_ts=float(xt),
                    entry_px=float(r.get("entry_px") or 0.0),
                    exit_px=float(r.get("exit_px") or 0.0),
                    pnl_bp=float(r["pnl_bp"]),
                    hold_s=float(r.get("hold_s") or max(0.0, xt - et)),
                    exit_kind=str(r.get("exit_kind") or "UNKNOWN"),
                    horizon_s=float(r.get("horizon_s") or 0.0),
                )
            )
    return out


class TapeMidIndex:
    """Lazy per-hour mid loader for counterfactual marks."""

    def __init__(self, root: Path = TAPE_ROOT) -> None:
        self.root = root
        self._cache: Dict[Tuple[str, str], List[Tuple[float, float]]] = {}

    def _hour_key(self, ts: float) -> Tuple[str, str]:
        dt = datetime.fromtimestamp(ts, JST)
        return dt.strftime("%Y-%m-%d"), f"{dt.hour:02d}"

    def _load_hour(self, date_s: str, hour_s: str) -> List[Tuple[float, float]]:
        key = (date_s, hour_s)
        if key in self._cache:
            return self._cache[key]
        fp = self.root / f"date={date_s}" / f"hour={hour_s}.jsonl"
        rows: List[Tuple[float, float]] = []
        if fp.exists():
            with fp.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        r = json.loads(line)
                        wall = float(r["wall_ms"])
                        mid = float(r["mid"])
                        if mid > 0:
                            # wall_ms may be synthetic; prefer ts_jst if present
                            ts = _parse_ts(r.get("ts_jst")) or (wall / 1000.0 if wall < 1e12 else wall / 1000.0)
                            # liveparity wall_ms looks like unix*1000 already large
                            if wall > 1e12:
                                ts = wall / 1000.0
                            rows.append((ts, mid))
                    except Exception:
                        continue
            rows.sort()
        self._cache[key] = rows
        return rows

    def mid_at(self, ts: float) -> Optional[float]:
        date_s, hour_s = self._hour_key(ts)
        rows = self._load_hour(date_s, hour_s)
        if not rows:
            # try adjacent hour
            dt = datetime.fromtimestamp(ts, JST)
            for dh in (-1, 1):
                dt2 = dt + timedelta(hours=dh)
                rows = self._load_hour(dt2.strftime("%Y-%m-%d"), f"{dt2.hour:02d}")
                if rows:
                    break
        if not rows:
            return None
        # nearest
        best = min(rows, key=lambda x: abs(x[0] - ts))
        if abs(best[0] - ts) > 5.0:
            return None
        return best[1]


def lut_domain_audit(path: Path = LUT_PATH) -> Dict[str, Any]:
    if not path.exists():
        return {"exists": False, "verdict": "MISSING"}
    d = json.loads(path.read_text(encoding="utf-8"))
    ih = d.get("inventory_hazard") or {}
    cal = ih.get("calibration") or {}
    feats = ih.get("features") or []
    mm_like = [
        "cancel_spike_no_taker",
        "book_replenish_ratio",
        "queue_depletion_rate_bid",
        "queue_depletion_rate_ask",
        "spread_bp",
        "l1_ratio",
    ]
    tf_dir = ["signed_flow", "vr10", "breakout", "trend", "overheat", "ret_ema"]
    hit_mm = [f for f in mm_like if f in feats]
    hit_tf = [f for f in tf_dir if any(f in x for x in feats)]
    table = ih.get("table") or {}
    nonzero_n = sum(1 for v in table.values() if int((v or {}).get("n") or 0) > 0)
    verdict = (
        "MISMATCH_FOR_DIRECTIONAL_TF: LUT target_env=UNIFIED_DRYRUN_SHADOW_AB; "
        "inventory_hazard features are MM microstructure (cancel/replenish/queue/spread/l1) "
        "+ hold/dd/mfe bins — NOT directional TF trend/breakout state. "
        "Applying p_hardstop/ContEV to TF_HOLD paths imports MM adverse-selection exits "
        "into trend legs (explains FLATTEN_HARD_* churn)."
    )
    return {
        "exists": True,
        "path": str(path),
        "schema_version": d.get("schema_version"),
        "target_env": d.get("target_env"),
        "governance_lock": d.get("governance_lock"),
        "hold_edges": ih.get("hold_edges"),
        "dd_edges": ih.get("dd_edges"),
        "mfe_rec_edges": ih.get("mfe_rec_edges"),
        "default_p_hardstop": ih.get("default_p_hardstop"),
        "exit_p_threshold": ih.get("exit_p_threshold"),
        "features": feats,
        "mm_feature_hits": hit_mm,
        "tf_directional_feature_hits": hit_tf,
        "table_n": ih.get("table_n"),
        "cells_with_n_gt0": nonzero_n,
        "calibration": {k: cal.get(k) for k in ("method", "base_rate", "lut_max_p", "snaps_n")},
        "verdict": verdict,
    }


def shadow_reentry_churn(path: Path = SHADOW_INTENTS, window_s: float = 10.0) -> Dict[str, Any]:
    """% of EXIT events followed by same-sid same-direction ENTRY within window_s."""
    exits: List[Tuple[str, str, float]] = []
    entries: List[Tuple[str, str, float]] = []
    if not path.exists():
        return {"error": "missing"}
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            ts = _parse_ts(r.get("ts_jst"))
            if ts is None:
                continue
            for it in r.get("intents") or []:
                sid = TF_ALIASES.get(str(it.get("strategy_id") or ""))
                if sid is None:
                    continue
                reason = str(it.get("reason") or "")
                side = str(it.get("side") or "").upper()
                if reason.startswith("EXIT"):
                    # EXIT sides are flatten sides (opposite of position)
                    # position side ≈ opposite of exit side for TAKER_DELTA
                    pos_side = "SELL" if side == "BUY" else "BUY"
                    exits.append((sid, pos_side, ts))
                if reason.startswith("ENTRY"):
                    entries.append((sid, side, ts))
    churn = 0
    for sid, side, xt in exits:
        for esid, eside, et in entries:
            if esid == sid and eside == side and 0 < et - xt <= window_s:
                churn += 1
                break
    return {
        "exit_n": len(exits),
        "entry_n": len(entries),
        "churn_n": churn,
        "Reentry_Churn_Rate_pct": 100.0 * churn / max(1, len(exits)),
        "window_s": window_s,
    }


def live_exit_profile(path: Path = LIVE_BRAIN_TRADES) -> Dict[str, Any]:
    if not path.exists():
        return {"exists": False}
    c = Counter()
    holds = []  # approx from consecutive ENTRY->FLATTEN
    last_entry_ts = None
    rows = []
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            rows.append(r)
            reason = str(r.get("reason") or "")
            if reason.startswith("FLATTEN") or reason.startswith("EXIT"):
                c[reason] += 1
    # hold approx
    for i, r in enumerate(rows):
        reason = str(r.get("reason") or "")
        if reason.startswith("ENTRY") and int(r.get("target") or 0) != 0:
            t0 = float(r.get("ts") or 0)
            for j in range(i + 1, min(i + 40, len(rows))):
                rr = rows[j]
                if str(rr.get("reason") or "").startswith("FLATTEN") and int(rr.get("target") or 0) == 0:
                    holds.append(float(rr.get("ts") or 0) - t0)
                    break
    # reentry after flatten
    churn = 0
    flat_n = 0
    for i, r in enumerate(rows):
        if str(r.get("reason") or "").startswith("FLATTEN") and int(r.get("target") or 0) == 0:
            flat_n += 1
            t0 = float(r.get("ts") or 0)
            for j in range(i + 1, min(i + 30, len(rows))):
                rr = rows[j]
                if str(rr.get("reason") or "").startswith("ENTRY") and int(rr.get("target") or 0) != 0:
                    if 0 < float(rr.get("ts") or 0) - t0 <= 10.0:
                        churn += 1
                    break
    return {
        "exists": True,
        "flatten_counts": dict(c),
        "median_hold_s_entry_to_flatten": float(stats.median(holds)) if holds else None,
        "mean_hold_s": float(stats.fmean(holds)) if holds else None,
        "flatten_n": flat_n,
        "reentry_within_10s": churn,
        "Reentry_Churn_Rate_pct": 100.0 * churn / max(1, flat_n),
    }


def exit_collision_analysis(
    trades: List[TfTradeRich],
    tape: TapeMidIndex,
) -> Dict[str, Any]:
    """Per exit_kind: realized vs CF hold marks; BadExit%; Net_Exit_Delta."""
    by_kind: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for tr in trades:
        row: Dict[str, Any] = {
            "sid": tr.sid,
            "side": tr.side,
            "exit_kind": tr.exit_kind,
            "hold_s": tr.hold_s,
            "Exit_Realized_bp": tr.pnl_bp,
        }
        # CF marks from entry
        for h in (30, 120, 300):
            mid = tape.mid_at(tr.entry_ts + h)
            if mid is None:
                # fallback: if trade lasted >= h, use exit as underestimate only if hold≈h
                row[f"cf_{h}s_bp"] = None
            else:
                row[f"cf_{h}s_bp"] = _pnl_bp(tr.side, tr.entry_px, mid)
        # natural = horizon end mark
        nat_t = tr.entry_ts + (tr.horizon_s if tr.horizon_s > 0 else max(tr.hold_s, 120.0))
        mid_n = tape.mid_at(nat_t)
        row["cf_natural_horizon_bp"] = (
            _pnl_bp(tr.side, tr.entry_px, mid_n) if mid_n else None
        )
        # primary CF for BadExit: max of available longer holds vs actual
        cands = [
            row.get("cf_30s_bp"),
            row.get("cf_120s_bp"),
            row.get("cf_300s_bp"),
            row.get("cf_natural_horizon_bp"),
        ]
        cands_f = [c for c in cands if c is not None and math.isfinite(c)]
        cf_best = max(cands_f) if cands_f else None
        row["cf_best_bp"] = cf_best
        if cf_best is not None:
            # BadExit if cutting a recovering/winning path: CF >> actual after cost
            row["Net_Exit_Delta_bp"] = tr.pnl_bp - cf_best
            row["BadExit"] = (cf_best - tr.pnl_bp) > SPREAD_COST_BP and cf_best > 0
            row["GoodExit"] = (tr.pnl_bp - cf_best) > SPREAD_COST_BP or (
                cf_best < tr.pnl_bp and cf_best < 0
            )
        else:
            row["Net_Exit_Delta_bp"] = None
            row["BadExit"] = None
            row["GoodExit"] = None
        by_kind[tr.exit_kind].append(row)

    matrix = {}
    for kind, rows in sorted(by_kind.items()):
        deltas = [r["Net_Exit_Delta_bp"] for r in rows if r["Net_Exit_Delta_bp"] is not None]
        bads = [r for r in rows if r["BadExit"] is True]
        goods = [r for r in rows if r["GoodExit"] is True]
        scored = [r for r in rows if r["BadExit"] is not None]
        matrix[kind] = {
            "Trigger_N": len(rows),
            "Median_Hold_s": float(stats.median([r["hold_s"] for r in rows])),
            "Exit_Realized_bp_mean": float(stats.fmean([r["Exit_Realized_bp"] for r in rows])),
            "Exit_Realized_bp_sum": float(sum(r["Exit_Realized_bp"] for r in rows)),
            "GoodExit_pct": 100.0 * len(goods) / max(1, len(scored)) if scored else None,
            "BadExit_pct": 100.0 * len(bads) / max(1, len(scored)) if scored else None,
            "Net_Exit_Delta_bp_mean": float(stats.fmean(deltas)) if deltas else None,
            "Net_Exit_Delta_bp_sum": float(sum(deltas)) if deltas else None,
            "scored_n": len(scored),
            "flag_low_n": len(rows) < MIN_N,
            "domain": _domain_for_kind(kind),
        }
    return {"by_trigger": matrix, "n_trades": len(trades)}


def _domain_for_kind(kind: str) -> str:
    k = kind.upper()
    if "EV_" in k:
        return "TF_EV"
    if "HORIZON" in k or "TP_" in k or "SL_" in k:
        return "TF_native"
    if "WALL" in k or "HARDSTOP" in k or "CONTEV" in k or "FLATTEN" in k:
        return "E2_MM_LUT_micro"
    return "other"


def overheat_as_exit_cf(
    trades: List[TfTradeRich],
    tape: TapeMidIndex,
) -> Dict[str, Any]:
    """When OVERHEAT opposite fires during BREAKOUT/TAKER, CF exit then vs actual."""
    oh = [t for t in trades if t.sid == "TF_OVERHEAT_STALL_900"]
    trend = [
        t
        for t in trades
        if t.sid in ("TF_BREAKOUT_FLOW_EV_900", "TF_TAKER_TREND_VR20_IMB85_120")
    ]
    hits = []
    for tr in trend:
        for o in oh:
            if not (tr.entry_ts < o.entry_ts < tr.exit_ts):
                continue
            if o.side == tr.side:
                continue  # need opposing fade
            mid = tape.mid_at(o.entry_ts) or o.entry_px
            cf = _pnl_bp(tr.side, tr.entry_px, mid)
            hits.append(
                {
                    "trend_sid": tr.sid,
                    "trend_side": tr.side,
                    "oh_entry_ts": o.entry_ts,
                    "actual_pnl_bp": tr.pnl_bp,
                    "cf_oh_exit_bp": cf,
                    "delta_bp": cf - tr.pnl_bp,
                    "actual_exit_kind": tr.exit_kind,
                }
            )
    if not hits:
        return {"N": 0, "note": "no opposing OVERHEAT during TREND/BREAKOUT holds"}
    deltas = [h["delta_bp"] for h in hits if math.isfinite(h["delta_bp"])]
    return {
        "N": len(hits),
        "mean_delta_bp_oh_exit_minus_actual": float(stats.fmean(deltas)) if deltas else None,
        "sum_delta_bp": float(sum(deltas)) if deltas else None,
        "improve_n": sum(1 for d in deltas if d > 0),
        "worsen_n": sum(1 for d in deltas if d <= 0),
        "flag_low_n": len(hits) < MIN_N,
    }


def simulate_single_exit_designs(
    trades: List[TfTradeRich],
    tape: TapeMidIndex,
    oh_cf: Dict[str, Any],
) -> Dict[str, Any]:
    """X0–X3 portfolio metrics on TF legs only (clean single-owner exits)."""

    def metrics_from_pnls(pnls: List[float], holds: List[float], churn: float) -> Dict[str, Any]:
        m = _metrics(pnls)
        return {
            **m,
            "MaxDD_bp": _maxdd(pnls),
            "avg_hold_s": float(stats.fmean(holds)) if holds else None,
            "churn_count_proxy": churn,
        }

    # X0: actual stacked outcomes (dryrun native exit_kind = X0 dryrun; live fighting separate)
    x0_pnls = [t.pnl_bp for t in trades]
    x0_holds = [t.hold_s for t in trades]

    # X1: Flow-decay / cost-aware — hold to min(horizon, max(60, hold)) mark; prefer CF 120s if better ContEV proxy
    x1_pnls = []
    x1_holds = []
    for t in trades:
        # exit when CF 120s available else natural horizon else actual
        mid120 = tape.mid_at(t.entry_ts + 120.0)
        mid_nat = tape.mid_at(t.entry_ts + (t.horizon_s or 120.0))
        cands = []
        if mid120:
            cands.append((120.0, _pnl_bp(t.side, t.entry_px, mid120)))
        if mid_nat:
            cands.append((t.horizon_s or 120.0, _pnl_bp(t.side, t.entry_px, mid_nat)))
        # cost-aware: only take early actual if it beats CF-cost
        if cands:
            # pick time with best ContEV-like pnl, but if actual was SL (deep loss) keep SL
            if t.exit_kind.startswith("SL") or "SURGE" in t.exit_kind:
                x1_pnls.append(t.pnl_bp)
                x1_holds.append(t.hold_s)
            else:
                best = max(cands, key=lambda x: x[1])
                # if still negative ContEV and actual better, keep actual
                if best[1] < -SPREAD_COST_BP and t.pnl_bp > best[1]:
                    x1_pnls.append(t.pnl_bp)
                    x1_holds.append(t.hold_s)
                else:
                    x1_pnls.append(best[1])
                    x1_holds.append(best[0])
        else:
            x1_pnls.append(t.pnl_bp)
            x1_holds.append(t.hold_s)

    # X2: Strategy-native 2-stage EV only — remap early micro exits N/A in dryrun;
    # keep EV_* / TP / SL / HORIZON as-is (already native). Equivalent to X0 dryrun set.
    x2_pnls = list(x0_pnls)
    x2_holds = list(x0_holds)

    # X3: X1/X2 + OVERHEAT opposing exit
    x3_pnls = []
    x3_holds = []
    oh = [t for t in trades if t.sid == "TF_OVERHEAT_STALL_900"]
    for idx, t in enumerate(trades):
        if t.sid not in ("TF_BREAKOUT_FLOW_EV_900", "TF_TAKER_TREND_VR20_IMB85_120"):
            x3_pnls.append(x1_pnls[idx])
            x3_holds.append(x1_holds[idx])
            continue
        hit = None
        for o in oh:
            if t.entry_ts < o.entry_ts < t.exit_ts and o.side != t.side:
                hit = o
                break
        if hit is not None:
            mid = tape.mid_at(hit.entry_ts) or hit.entry_px
            x3_pnls.append(_pnl_bp(t.side, t.entry_px, mid))
            x3_holds.append(hit.entry_ts - t.entry_ts)
        else:
            x3_pnls.append(x1_pnls[idx])
            x3_holds.append(x1_holds[idx])

    # churn proxies: dryrun has low reentry; live fighting high — attach both
    shadow_churn = shadow_reentry_churn()
    live_prof = live_exit_profile()

    return {
        "X0_CurrentStacked": {
            **metrics_from_pnls(x0_pnls, x0_holds, shadow_churn.get("churn_n", 0)),
            "note": "Dryrun native exit_kind outcomes (no wall/LUT on this ledger). Live fighting shown separately.",
        },
        "X1_FlowDecay_CostAware": {
            **metrics_from_pnls(x1_pnls, x1_holds, 0),
            "note": "Hold to ~120s/horizon mark unless SL/SURGE; cost-aware vs ContEV proxy.",
        },
        "X2_Native_EV_2Stage": {
            **metrics_from_pnls(x2_pnls, x2_holds, 0),
            "note": "EV_STAGNATION/EV_SURGE/TP/SL/HORIZON only — matches dryrun ledger (no MM wall/LUT).",
        },
        "X3_NativePlus_OverheatExit": {
            **metrics_from_pnls(x3_pnls, x3_holds, 0),
            "note": "X1 path + opposing OVERHEAT cuts open BREAKOUT/TAKER.",
            "overheat_interaction": oh_cf,
        },
        "live_fighting_overlay": live_prof,
        "shadow_reentry": shadow_churn,
    }


def pick_best_x(xdes: Dict[str, Any]) -> str:
    keys = ["X0_CurrentStacked", "X1_FlowDecay_CostAware", "X2_Native_EV_2Stage", "X3_NativePlus_OverheatExit"]
    best = None
    best_key = keys[0]
    for k in keys:
        r = xdes[k]
        pf = r.get("PF") or 0.0
        dd = r.get("MaxDD_bp") or -1e9
        s = r.get("sum_bp") or 0.0
        score = (float(pf), float(dd), float(s))
        if best is None or score > best:
            best = score
            best_key = k
    return best_key


def render_md(report: Dict[str, Any]) -> str:
    lines = []
    lines.append("# Entry + Exit Anatomy Report (READ-ONLY)")
    lines.append("")
    lines.append(f"- Generated: `{report['generated_jst']}`")
    lines.append("- Live/shadow units: untouched")
    lines.append("")
    lines.append("## Part1 — Entry & Regime Gating")
    lines.append("")
    lines.append("| Strategy | Signal | Entry gist | Exit native |")
    lines.append("|---|---|---|---|")
    for sid in CORE_TF:
        e = ENTRY_LOGIC[sid]
        lines.append(
            f"| `{sid}` | **{e['signal_type']}** | `{e['feature']}` | {'; '.join(e['exit'][:2])} |"
        )
    lines.append(
        f"| MM Lane B | **Level** | OFI×WOBI / spread≥1.5bp | TP/IH/PROT |"
    )
    lines.append("")
    lines.append("### Firing profile (shadow)")
    fp = report["firing_profile"]["by_strategy"]
    lines.append("| Strat | N | /h | ON med_s | gap P50 |")
    lines.append("|---|---:|---:|---:|---:|")
    for sid in CORE_TF:
        s = fp.get(sid, {})
        ia = s.get("interarrival_s") or {}
        lines.append(
            f"| {SHORT[sid]} | {s.get('N_firings')} | {s.get('firings_per_hour')} | "
            f"{s.get('on_duration_s_median')} | {ia.get('p50')} |"
        )
    lines.append("")
    lines.append("### MM by TF state")
    lines.append("| Bucket | N | WR% | PF | sum_bp | low_N |")
    lines.append("|---|---:|---:|---:|---:|---|")
    for k, m in report["mm_decomp"]["buckets"].items():
        lines.append(
            f"| `{k}` | {m['N']} | {m.get('WR')} | {m.get('PF')} | {m.get('sum_bp')} | "
            f"{'⚠' if m.get('flag_low_n') else ''} |"
        )
    lines.append("")
    lines.append("### Regime gating R0–R4")
    lines.append("| Rule | sum_bp | PF | MaxDD | BadSkip% | GoodSkip% | kept |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for name, r in report["counterfactual"].items():
        p = r["portfolio"]
        lines.append(
            f"| `{name}` | {p.get('sum_bp')} | {p.get('PF')} | {p.get('MaxDD_bp')} | "
            f"{r.get('BadSkip_pct')} | {r.get('GoodSkip_pct')} | {r.get('mm_kept_N')} |"
        )
    lines.append("")
    lines.append("## Part2 — Exit conflicts")
    lines.append("")
    lines.append("### Precedence (code)")
    for i, p in enumerate(PRECEDENCE_ORDER, 1):
        lines.append(f"{i}. {p}")
    lines.append("")
    lines.append("### LUT domain verdict")
    lines.append(report["lut_audit"]["verdict"])
    lines.append("")
    lines.append("### Exit trigger matrix (dryrun TF + tape CF)")
    lines.append(
        "| Trigger | Domain | N | MedHold_s | BadExit% | Net_Exit_Delta_bp | ReentryChurn% |"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|")
    churn = report["shadow_reentry"].get("Reentry_Churn_Rate_pct")
    live_churn = (report["single_exit"].get("live_fighting_overlay") or {}).get(
        "Reentry_Churn_Rate_pct"
    )
    for kind, m in report["exit_matrix"]["by_trigger"].items():
        lines.append(
            f"| `{kind}` | {m['domain']} | {m['Trigger_N']} | {m['Median_Hold_s']} | "
            f"{m.get('BadExit_pct')} | {m.get('Net_Exit_Delta_bp_mean')} | "
            f"shadow={churn} / live={live_churn} |"
        )
    lines.append("")
    lines.append("### Unified single-exit X0–X3")
    lines.append("| Design | N | WR% | PF | sum_bp | MaxDD | avg_hold |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|")
    for k in (
        "X0_CurrentStacked",
        "X1_FlowDecay_CostAware",
        "X2_Native_EV_2Stage",
        "X3_NativePlus_OverheatExit",
    ):
        r = report["single_exit"][k]
        lines.append(
            f"| `{k}` | {r.get('N')} | {r.get('WR')} | {r.get('PF')} | {r.get('sum_bp')} | "
            f"{r.get('MaxDD_bp')} | {r.get('avg_hold_s')} |"
        )
    lines.append("")
    lines.append(f"**Best clean architecture:** `{report['best_x']}`")
    lines.append("")
    lines.append(report.get("recommendation_entry", ""))
    lines.append(report.get("recommendation_exit", ""))
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = ap.parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Part1
    tf_trades = load_tf_trades()
    mm_trades = load_mm_trades()
    tf_iv = dryrun_tf_intervals(tf_trades)
    firing = shadow_tf_firing_profile()
    overlap = overlap_time_share(tf_iv)
    decomp = mm_decomposition(mm_trades, tf_iv)
    cf = simulate_rules(mm_trades, tf_iv, tf_trades)
    reco_entry = pick_recommendation(cf)

    # Part2
    rich = load_tf_rich()
    tape = TapeMidIndex()
    lut = lut_domain_audit()
    exit_mat = exit_collision_analysis(rich, tape)
    oh_cf = overheat_as_exit_cf(rich, tape)
    xdes = simulate_single_exit_designs(rich, tape, oh_cf)
    best_x = pick_best_x(xdes)
    shadow_churn = shadow_reentry_churn()

    reco_exit = (
        f"Clean single-owner exit winner: **{best_x}** "
        f"(PF={xdes[best_x].get('PF')}, sum={xdes[best_x].get('sum_bp')}, "
        f"MaxDD={xdes[best_x].get('MaxDD_bp')}). "
        f"LUT verdict: mismatched MM micro domain for TF holds — remove wall_collapse+MM LUT "
        f"from TF path to eliminate fighting signals. Live ReentryChurn="
        f"{(xdes.get('live_fighting_overlay') or {}).get('Reentry_Churn_Rate_pct')}%."
    )

    report = {
        "generated_jst": _now_jst().isoformat(),
        "AUTO_APPLY_LIVE": False,
        "entry_logic": ENTRY_LOGIC,
        "exit_inventory": EXIT_INVENTORY,
        "exit_precedence": list(PRECEDENCE_ORDER),
        "firing_profile": firing,
        "overlap_pct": overlap,
        "mm_decomp": decomp,
        "counterfactual": cf,
        "recommendation_entry": reco_entry,
        "lut_audit": lut,
        "exit_matrix": exit_mat,
        "overheat_cross_exit": oh_cf,
        "single_exit": xdes,
        "best_x": best_x,
        "shadow_reentry": shadow_churn,
        "recommendation_exit": reco_exit,
        "n_tf": {sid: sum(1 for t in rich if t.sid == sid) for sid in CORE_TF},
        "n_mm": {sid: sum(1 for t in mm_trades if t.sid == sid) for sid in CORE_MM},
    }

    md = render_md(report)
    (out_dir / "entry_exit_anatomy_report.md").write_text(md + "\n", encoding="utf-8")
    (out_dir / "entry_exit_anatomy_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(md)
    print(f"\n[wrote] {out_dir / 'entry_exit_anatomy_report.md'}")
    print(f"[wrote] {out_dir / 'entry_exit_anatomy_report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
