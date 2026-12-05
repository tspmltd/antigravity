#!/usr/bin/env python3
"""TF2BP Phase-1B ENTRY v2 Candidate Research.

Baseline forever frozen. Discover ≤3 ENTRY candidates on Discovery,
confirm on Validation OOS, sanity-check vs LIVE14. No EXIT/SELL/LIVE restart.
"""
from __future__ import annotations

import json
import math
import statistics as st
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

AG = Path("/home/azureuser/antigravity")
SHADOW = AG / "data" / "tf2bp_shadow"
LIVE_TRADES = AG / "data" / "mm_research" / "tf2bp_micro_live_trades.jsonl"
OUT = AG / "data" / "mm_research" / "tf2bp_phase1b_entry_v2_candidates.json"

# Frozen constants (Phase-1 lock)
THR = 0.55
WALL_FLOOR = 0.05
COST_BP_LIVE_RT = 1.84  # execution haircut — frozen measurement
BASELINE_KEY = "TF2BP_v1_Baseline"
# Promotion thresholds
MIN_RETENTION = 0.25  # vs baseline trade count on Validation
MIN_VAL_N = 40
MIN_BASELINE_LIFT_BP = 0.0  # must beat baseline
MIN_ABS_EDGE_BP = 0.0  # absolute exec-adj > 0 for Shadow promote
EPS = 1e-9


def load_jsonl(path: Path) -> List[dict]:
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def load_shadow(kind: str) -> List[dict]:
    rows = []
    root = SHADOW / kind
    if not root.exists():
        return rows
    for p in sorted(root.rglob("*.jsonl")):
        rows.extend(load_jsonl(p))
    return rows


def mean(xs: List[float]) -> Optional[float]:
    return st.mean(xs) if xs else None


def pct(xs: List[float], p: float) -> Optional[float]:
    if not xs:
        return None
    ys = sorted(xs)
    i = (len(ys) - 1) * p / 100.0
    lo = int(i)
    hi = min(lo + 1, len(ys) - 1)
    f = i - lo
    return ys[lo] * (1 - f) + ys[hi] * f


def sat01(x: float) -> float:
    if not math.isfinite(x) or x <= 0:
        return 0.0
    return min(1.0, max(0.0, 1.0 - math.exp(-float(x))))


def fut_ret(out: Optional[dict], h: int) -> Optional[float]:
    if not out:
        return None
    cell = (out.get("futures") or {}).get(f"h{h}") or {}
    v = cell.get("future_return_bp")
    return float(v) if v is not None else None


def build_rows() -> List[dict]:
    obs = load_shadow("observations")
    outcomes = {r["observation_id"]: r for r in load_shadow("outcomes") if r.get("observation_id")}
    rows = []
    for r in obs:
        oid = r.get("observation_id")
        out = outcomes.get(oid)
        mid60 = fut_ret(out, 60)
        if mid60 is None:
            continue
        mid = float(r.get("mid") or 0) or 1.0
        wall_raw = float(r.get("best_ask_size") or 0)
        wall = max(WALL_FLOOR, wall_raw) if wall_raw > 0 else WALL_FLOOR
        buy10 = float(r.get("buy10") or 0)
        sell10 = float(r.get("sell10") or 0)
        buy60 = float(r.get("buy60") or 0)
        sell60 = float(r.get("sell60") or 0)
        buy180 = float(r.get("buy180") or 0)
        sell180 = float(r.get("sell180") or 0)
        d10 = float(r.get("flow_delta10") or 0)
        d60 = float(r.get("flow_delta60") or 0)
        d180 = float(r.get("flow_delta180") or 0)
        ask_cancel = float(r.get("ask_cancel") or 0)
        ask_refill = float(r.get("ask_refill") or 0)
        bid_cancel = float(r.get("bid_cancel") or 0)
        bid_refill = float(r.get("bid_refill") or 0)
        imb = float(r.get("imbalance") or 0)
        micro_dev = float(r.get("micro_dev") or 0)
        micro_dev_bp = (micro_dev / mid) * 1e4
        past10 = float(r.get("past_mid_return_10s_bp") or 0)
        past60 = float(r.get("past_mid_return_60s_bp") or 0)
        past180 = float(r.get("past_mid_return_180s_bp") or 0)
        ask = float(r.get("raw_ask_score") or 0)
        p2 = float(r.get("p2") or 0)
        # Liquidity response features
        ask_deplete_ratio = ask_cancel / (ask_cancel + ask_refill + EPS)
        ask_net_deplete = ask_cancel - ask_refill
        buy_aggr10 = buy10 / (buy10 + sell10 + EPS)
        buy_aggr60 = buy60 / (buy60 + sell60 + EPS)
        # absorption: buy aggression high but ask refill >= cancel (book holds)
        absorbed = buy_aggr60 >= 0.55 and ask_refill >= ask_cancel
        # broken: buy aggression + ask depleting
        broken = buy_aggr60 >= 0.55 and ask_deplete_ratio >= 0.55
        # Score v2 candidates (no WALL_FLOOR sat)
        # v2a: log1p flow rates without wall
        rate60 = max(0.0, d60) / 60.0
        rate180 = max(0.0, d180) / 180.0
        score_v2_log = min(1.0, 0.5 * math.log1p(max(0.0, buy60)) / math.log1p(2.0)
                           + 0.25 * math.log1p(max(0.0, buy180)) / math.log1p(5.0)
                           + 0.25 * math.log1p(max(0.0, buy10)) / math.log1p(0.5))
        # v2b: liquidity-weighted — aggression * (1 - deplete) * softplus(micro_dev_bp)
        score_v2_liq = clip01(
            buy_aggr60
            * (1.0 - ask_deplete_ratio)
            * (0.5 + 0.5 * math.tanh(micro_dev_bp / 2.0))
        )
        # v2c: soft sat with effective wall = max(ask_depth proxy, 0.5) — avoid floor
        ask_depth = float(r.get("ask_depth") or 0) or max(wall_raw, 0.5)
        eff_wall = max(ask_depth * 0.05, 0.5)  # never use 0.05 floor on tiny best
        x60 = buy60 / eff_wall
        score_v2_depth = clip01(0.5 * sat01(x60) + 0.25 * sat01(buy180 / eff_wall) + 0.25 * sat01(buy10 / max(eff_wall, EPS)))
        # Reversal / transition
        bg_weak_sell = past180 <= 0 or d180 <= 0  # background weak / sellish
        mid_improve = past60 > past180  # 60s improves vs 180s
        buy_confirm10 = d10 > 0 and buy_aggr10 >= 0.55
        reversal = past60 - past180
        persist = (buy60 / 60.0) / (buy180 / 180.0 + EPS)
        accel = d60 / 60.0 - d180 / 180.0
        exec60 = mid60 - COST_BP_LIVE_RT
        rows.append({
            "observation_id": oid,
            "timestamp": r.get("timestamp") or "",
            "day": (r.get("timestamp") or "")[:10],
            "ask": ask,
            "p2": p2,
            "baseline": ask >= THR,
            "mid60": mid60,
            "exec60": exec60,
            "buy_aggr10": buy_aggr10,
            "buy_aggr60": buy_aggr60,
            "ask_deplete_ratio": ask_deplete_ratio,
            "ask_net_deplete": ask_net_deplete,
            "ask_cancel": ask_cancel,
            "ask_refill": ask_refill,
            "bid_cancel": bid_cancel,
            "bid_refill": bid_refill,
            "imb": imb,
            "micro_dev_bp": micro_dev_bp,
            "past10": past10,
            "past60": past60,
            "past180": past180,
            "d10": d10,
            "d60": d60,
            "d180": d180,
            "absorbed": absorbed,
            "broken": broken,
            "bg_weak_sell": bg_weak_sell,
            "mid_improve": mid_improve,
            "buy_confirm10": buy_confirm10,
            "reversal": reversal,
            "persist": persist,
            "accel": accel,
            "score_v2_log": score_v2_log,
            "score_v2_liq": score_v2_liq,
            "score_v2_depth": score_v2_depth,
            "wall_is_floor": wall_raw <= WALL_FLOOR + 1e-12,
            "ask_eq1": ask >= 0.999,
        })
    rows.sort(key=lambda z: z["timestamp"])
    return rows


def clip01(x: float) -> float:
    if not math.isfinite(x):
        return 0.0
    return 0.0 if x < 0 else 1.0 if x > 1 else float(x)


def assign_splits(rows: List[dict]) -> List[dict]:
    """Discovery / Validation by time. LIVE14 held out separately."""
    # Prefer calendar: Discovery = 2026-10-06 + early 2026-10-07, Validation = late 2026-10-07
    d6 = [r for r in rows if r["day"] == "2026-10-06"]
    d7 = [r for r in rows if r["day"] == "2026-10-07"]
    # If uneven, also allow 60/40 time split within all
    if len(d7) >= 200:
        cut = int(len(d7) * 0.45)
        for r in d6:
            r["split"] = "discovery"
        for i, r in enumerate(d7):
            r["split"] = "discovery" if i < cut else "validation"
    else:
        cut = int(len(rows) * 0.6)
        for i, r in enumerate(rows):
            r["split"] = "discovery" if i < cut else "validation"
    return rows


GateFn = Callable[[dict], bool]


@dataclass
class CandSpec:
    key: str
    family: str  # A_liquidity / B_reversal / C_score_v2
    description: str
    gate: GateFn
    uses_legacy_score: bool


def metrics(rows: List[dict], gate: GateFn, baseline_n: int, baseline_exec: float) -> Dict[str, Any]:
    sel = [r for r in rows if gate(r)]
    n = len(sel)
    execs = [r["exec60"] for r in sel]
    mids = [r["mid60"] for r in sel]
    abs_edge = mean(execs)
    base_lift = (abs_edge - baseline_exec) if abs_edge is not None else None
    retention = (n / baseline_n) if baseline_n > 0 else None
    sat_frac = mean([1.0 if r["ask_eq1"] else 0.0 for r in sel]) if sel else None
    floor_frac = mean([1.0 if r["wall_is_floor"] else 0.0 for r in sel]) if sel else None
    return {
        "n": n,
        "abs_exec60_bp": abs_edge,
        "baseline_lift_bp": base_lift,
        "paper_mid60_bp": mean(mids),
        "trade_retention": retention,
        "frac_exec_pos": mean([1.0 if e > 0 else 0.0 for e in execs]) if execs else None,
        "ask_eq1_frac": sat_frac,
        "wall_floor_frac": floor_frac,
    }


def regime_stability(rows: List[dict], gate: GateFn) -> Dict[str, Any]:
    """Check candidate not only works in one regime."""
    regimes = {
        "up60": lambda r: r["past60"] > 1,
        "flat60": lambda r: abs(r["past60"]) <= 1,
        "down60": lambda r: r["past60"] < -1,
    }
    out = {}
    for name, pred in regimes.items():
        sub = [r for r in rows if pred(r) and gate(r)]
        out[name] = {"n": len(sub), "exec60": mean([r["exec60"] for r in sub])}
    # stable if at least 2 regimes with n>=15 and none catastrophically worse alone
    ok = sum(1 for v in out.values() if v["n"] >= 15) >= 2
    return {"regimes": out, "multi_regime_ok": ok}


def promote_ok(val: Dict[str, Any], disc: Dict[str, Any], stab: Dict[str, Any], uses_legacy: bool) -> Tuple[bool, List[str]]:
    reasons = []
    ok = True
    if val["n"] < MIN_VAL_N:
        ok = False
        reasons.append(f"val_n<{MIN_VAL_N}")
    if val["baseline_lift_bp"] is None or val["baseline_lift_bp"] <= MIN_BASELINE_LIFT_BP:
        ok = False
        reasons.append("val_baseline_lift<=0")
    if val["abs_exec60_bp"] is None or val["abs_exec60_bp"] <= MIN_ABS_EDGE_BP:
        ok = False
        reasons.append("val_abs_edge<=0")
    if val["trade_retention"] is None or val["trade_retention"] < MIN_RETENTION:
        ok = False
        reasons.append(f"retention<{MIN_RETENTION}")
    # saturation dependency: if still >80% ask=1.0 and uses legacy score, fail
    if uses_legacy and (val.get("ask_eq1_frac") or 0) >= 0.80:
        ok = False
        reasons.append("score_saturation_dependent")
    if not stab.get("multi_regime_ok"):
        ok = False
        reasons.append("not_multi_regime")
    # discovery should not be opposite sign wildly
    if disc["baseline_lift_bp"] is not None and disc["baseline_lift_bp"] < -0.5:
        ok = False
        reasons.append("discovery_collapse")
    if ok:
        reasons.append("PASS_SHADOW_PROMOTE")
    else:
        # improvement-but-not-alpha
        if (
            val.get("baseline_lift_bp") is not None
            and val["baseline_lift_bp"] > 0
            and val.get("abs_exec60_bp") is not None
            and val["abs_exec60_bp"] <= 0
        ):
            reasons.append("IMPROVED_BUT_ALPHA_NOT_READY")
    return ok, reasons


def live14_check(gate: GateFn, rows_feat_from_live: List[dict]) -> Dict[str, Any]:
    """Apply gate to LIVE14 feature rows; report retention and realized bp."""
    if not rows_feat_from_live:
        return {"n_live": 0, "n_keep": 0, "retention": None, "mean_net_bp": None}
    keep = [r for r in rows_feat_from_live if gate(r)]
    nets = [r["net_bp"] for r in keep]
    return {
        "n_live": len(rows_feat_from_live),
        "n_keep": len(keep),
        "retention": len(keep) / len(rows_feat_from_live),
        "mean_net_bp": mean(nets),
        "sum_net_jpy": sum(r["net_jpy"] for r in keep) if keep else 0.0,
    }


def load_live14_features() -> List[dict]:
    """Map LIVE trades into gate-compatible feature dicts (approximate)."""
    live = [r for r in load_jsonl(LIVE_TRADES) if "real_entry" in r]
    out = []
    for t in live:
        mid_e = float(t["signal_mid_entry"])
        mid_x = float(t["signal_mid_exit"])
        sz = float(t["size"])
        # realized economic in bp vs entry notional
        net_jpy = float(t["net_pnl"])
        notional = mid_e * sz
        net_bp = (net_jpy / notional) * 1e4 if notional > 0 else 0.0
        # LIVE ledger lacks full microstructure — use available proxies
        f60 = float(t.get("flow60") or 0)
        f180 = float(t.get("flow180") or 0)
        ask = float(t.get("ask_score") or 0)
        p2 = float(t.get("p2") or 0)
        wall = float(t.get("wall") or WALL_FLOOR)
        pre = float(t.get("pre_adv_bp") or 0)
        # approximate features
        buy_aggr60 = 1.0 if f60 > 0 else 0.5
        # no ask cancel/refill on LIVE — set neutral so liquidity gates need shadow
        row = {
            "ask": ask,
            "p2": p2,
            "baseline": ask >= THR,
            "buy_aggr10": buy_aggr60,
            "buy_aggr60": buy_aggr60,
            "ask_deplete_ratio": 0.45,  # neutral — LIVE cannot evaluate liquidity gates fully
            "ask_net_deplete": 0.0,
            "ask_cancel": 0.0,
            "ask_refill": 0.0,
            "imb": 0.0,
            "micro_dev_bp": 0.0,
            "past10": 0.0,
            "past60": pre,  # weak proxy
            "past180": f180,  # not same unit — mark limited
            "d10": 0.0,
            "d60": f60,
            "d180": f180,
            "absorbed": True,
            "broken": False,
            "bg_weak_sell": f180 < 0,
            "mid_improve": True,
            "buy_confirm10": f60 > 0,
            "reversal": pre,
            "persist": abs(f60) / (abs(f180) + EPS),
            "accel": f60 / 60.0 - f180 / 180.0,
            "score_v2_log": ask,
            "score_v2_liq": ask * 0.5,
            "score_v2_depth": ask,
            "wall_is_floor": abs(wall - WALL_FLOOR) < 1e-9,
            "ask_eq1": ask >= 0.999,
            "net_bp": net_bp,
            "net_jpy": net_jpy,
            "live_liquidity_incomplete": True,
        }
        out.append(row)
    return out


def build_candidate_grid(disc: List[dict]) -> List[CandSpec]:
    """Bounded grid — not open-ended hypothesis explosion."""
    # thresholds from discovery percentiles only
    def q(key, p):
        return pct([r[key] for r in disc], p)

    micro_p50 = q("micro_dev_bp", 50) or 0.0
    micro_p60 = q("micro_dev_bp", 60) or 0.0
    dep_p40 = q("ask_deplete_ratio", 40) or 0.40
    dep_p50 = q("ask_deplete_ratio", 50) or 0.45
    rev_p60 = q("reversal", 60) or 0.0
    rev_p70 = q("reversal", 70) or 0.0
    aggr_p50 = q("buy_aggr60", 50) or 0.55
    v2liq_p70 = q("score_v2_liq", 70) or 0.3
    v2liq_p80 = q("score_v2_liq", 80) or 0.35
    v2dep_p70 = q("score_v2_depth", 70) or 0.5
    v2log_p70 = q("score_v2_log", 70) or 0.4
    accel_p60 = q("accel", 60) or 0.0

    cands: List[CandSpec] = []

    # --- Family A: Liquidity Response ---
    cands.append(CandSpec(
        "A1_broken_book_reject",
        "A_liquidity",
        "Baseline ∩ ¬broken ∩ micro_dev>=p50 ∩ ask_deplete<=p50 (reject absorbed-failure)",
        lambda r, m=micro_p50, d=dep_p50: r["baseline"] and (not r["broken"]) and r["micro_dev_bp"] >= m and r["ask_deplete_ratio"] <= d,
        True,
    ))
    cands.append(CandSpec(
        "A2_buy_aggr_x_micro_x_refill",
        "A_liquidity",
        "buy_aggr60>=p50 ∩ micro_dev>=p60 ∩ ask_refill>=ask_cancel ∩ ask_deplete<=p40",
        lambda r, a=aggr_p50, m=micro_p60, d=dep_p40: (
            r["buy_aggr60"] >= a and r["micro_dev_bp"] >= m and r["ask_refill"] >= r["ask_cancel"] and r["ask_deplete_ratio"] <= d
        ),
        False,
    ))
    cands.append(CandSpec(
        "A3_absorbed_not_broken",
        "A_liquidity",
        "absorbed ∩ micro_dev>=0 ∩ imb>=-0.15 (book holds under buy aggression)",
        lambda r: r["absorbed"] and r["micro_dev_bp"] >= 0 and r["imb"] >= -0.15,
        False,
    ))
    cands.append(CandSpec(
        "A4_baseline_liq_filter",
        "A_liquidity",
        "Baseline ∩ micro_dev>=0 ∩ ask_deplete<=p40 ∩ buy_aggr60>=0.55",
        lambda r, d=dep_p40: r["baseline"] and r["micro_dev_bp"] >= 0 and r["ask_deplete_ratio"] <= d and r["buy_aggr60"] >= 0.55,
        True,
    ))

    # --- Family B: Reversal / Transition ---
    cands.append(CandSpec(
        "B1_transition_core",
        "B_reversal",
        "bg_weak_sell ∩ mid_improve ∩ buy_confirm10 ∩ ¬broken ∩ micro_dev>=p50",
        lambda r, m=micro_p50: r["bg_weak_sell"] and r["mid_improve"] and r["buy_confirm10"] and (not r["broken"]) and r["micro_dev_bp"] >= m,
        False,
    ))
    cands.append(CandSpec(
        "B2_reversal_p70_liq",
        "B_reversal",
        "reversal>=p70 ∩ buy_confirm10 ∩ ask_deplete<=p50 ∩ micro_dev>=0",
        lambda r, rv=rev_p70, d=dep_p50: r["reversal"] >= rv and r["buy_confirm10"] and r["ask_deplete_ratio"] <= d and r["micro_dev_bp"] >= 0,
        False,
    ))
    cands.append(CandSpec(
        "B3_baseline_reversal",
        "B_reversal",
        "Baseline ∩ reversal>=p60 ∩ accel>=p60 ∩ ask_deplete<=p50 (no blanket down-block)",
        lambda r, rv=rev_p60, ac=accel_p60, d=dep_p50: r["baseline"] and r["reversal"] >= rv and r["accel"] >= ac and r["ask_deplete_ratio"] <= d,
        True,
    ))
    cands.append(CandSpec(
        "B4_transition_plus_absorbed",
        "B_reversal",
        "bg_weak_sell ∩ mid_improve ∩ buy_confirm10 ∩ absorbed",
        lambda r: r["bg_weak_sell"] and r["mid_improve"] and r["buy_confirm10"] and r["absorbed"],
        False,
    ))

    # --- Family C: Score v2 (replace WALL_FLOOR×sat01) ---
    cands.append(CandSpec(
        "C1_score_v2_liq",
        "C_score_v2",
        f"score_v2_liq>=p70 ({v2liq_p70:.3f}) ∩ ¬broken",
        lambda r, thr=v2liq_p70: r["score_v2_liq"] >= thr and (not r["broken"]),
        False,
    ))
    cands.append(CandSpec(
        "C2_score_v2_depth",
        "C_score_v2",
        f"score_v2_depth>=p70 ({v2dep_p70:.3f}) ∩ micro_dev>=0 ∩ ask_deplete<=p50",
        lambda r, thr=v2dep_p70, d=dep_p50: r["score_v2_depth"] >= thr and r["micro_dev_bp"] >= 0 and r["ask_deplete_ratio"] <= d,
        False,
    ))
    cands.append(CandSpec(
        "C3_score_v2_liq_transition",
        "C_score_v2",
        "score_v2_liq>=p80 ∩ mid_improve ∩ buy_confirm10",
        lambda r, thr=v2liq_p80: r["score_v2_liq"] >= thr and r["mid_improve"] and r["buy_confirm10"],
        False,
    ))
    cands.append(CandSpec(
        "C4_score_v2_log",
        "C_score_v2",
        f"score_v2_log>=p70 ({v2log_p70:.3f}) ∩ micro_dev>=p50 ∩ ¬broken",
        lambda r, thr=v2log_p70, m=micro_p50: r["score_v2_log"] >= thr and r["micro_dev_bp"] >= m and (not r["broken"]),
        False,
    ))

    # thresholds frozen into descriptions for audit
    _ = (micro_p50, micro_p60, dep_p40, dep_p50, rev_p60, rev_p70, aggr_p50, v2liq_p70, v2liq_p80, v2dep_p70, v2log_p70, accel_p60)
    return cands


def main():
    rows = assign_splits(build_rows())
    disc = [r for r in rows if r["split"] == "discovery"]
    val = [r for r in rows if r["split"] == "validation"]
    live_feat = load_live14_features()

    base_gate: GateFn = lambda r: r["baseline"]
    base_disc = metrics(disc, base_gate, 1, 0.0)
    base_val = metrics(val, base_gate, 1, 0.0)
    # recompute retention self=1
    base_disc["trade_retention"] = 1.0
    base_val["trade_retention"] = 1.0
    baseline_exec_val = base_val["abs_exec60_bp"]
    baseline_exec_disc = base_disc["abs_exec60_bp"]
    baseline_n_val = base_val["n"]
    baseline_n_disc = base_disc["n"]

    # Freeze reported baseline to Phase-1 figure for communication, keep measured alongside
    frozen_baseline_exec60 = -1.67

    cands = build_candidate_grid(disc)
    results = []
    for c in cands:
        md = metrics(disc, c.gate, baseline_n_disc, baseline_exec_disc or frozen_baseline_exec60)
        mv = metrics(val, c.gate, baseline_n_val, baseline_exec_val or frozen_baseline_exec60)
        # also lift vs frozen -1.67 for reporting consistency
        mv_frozen_lift = (mv["abs_exec60_bp"] - frozen_baseline_exec60) if mv["abs_exec60_bp"] is not None else None
        md_frozen_lift = (md["abs_exec60_bp"] - frozen_baseline_exec60) if md["abs_exec60_bp"] is not None else None
        stab = regime_stability(val, c.gate)
        ok, reasons = promote_ok(mv, md, stab, c.uses_legacy_score)
        live_m = live14_check(c.gate, live_feat)
        results.append({
            "key": c.key,
            "family": c.family,
            "description": c.description,
            "uses_legacy_score": c.uses_legacy_score,
            "discovery": {**md, "baseline_lift_vs_frozen_bp": md_frozen_lift},
            "validation": {**mv, "baseline_lift_vs_frozen_bp": mv_frozen_lift},
            "regime_stability": stab,
            "live14": live_m,
            "promote_shadow": ok,
            "flags": reasons,
        })

    # Rank for shortlist: Validation absolute edge, then baseline lift, then N
    def rank_key(x):
        v = x["validation"]
        abs_e = v["abs_exec60_bp"] if v["abs_exec60_bp"] is not None else -999
        lift = v["baseline_lift_vs_frozen_bp"] if v["baseline_lift_vs_frozen_bp"] is not None else -999
        # prefer promote, then abs, then lift, then retention
        return (
            1 if x["promote_shadow"] else 0,
            abs_e,
            lift,
            v["trade_retention"] or 0,
            v["n"],
        )

    # Attach lift vs measured Validation baseline (period-fair) alongside frozen -1.67
    for r in results:
        ae = r["validation"]["abs_exec60_bp"]
        r["validation"]["baseline_lift_vs_measured_bp"] = (
            (ae - baseline_exec_val) if ae is not None and baseline_exec_val is not None else None
        )
        ae_d = r["discovery"]["abs_exec60_bp"]
        r["discovery"]["baseline_lift_vs_measured_bp"] = (
            (ae_d - baseline_exec_disc) if ae_d is not None and baseline_exec_disc is not None else None
        )

    ranked = sorted(results, key=rank_key, reverse=True)

    def is_improved(r):
        v = r["validation"]
        return (
            v["n"] >= MIN_VAL_N
            and (v.get("baseline_lift_vs_frozen_bp") or -1) > 0
            and (v.get("abs_exec60_bp") is not None)
        )

    # Select max 3: promote first, else improved-but-not-ready (lift>0 vs frozen, n>=40)
    shortlist = [r for r in ranked if r["promote_shadow"]][:3]
    if len(shortlist) < 3:
        for r in ranked:
            if len(shortlist) >= 3:
                break
            if r["key"] in {p["key"] for p in shortlist}:
                continue
            if is_improved(r):
                shortlist.append(r)
    # Near-miss: strong lift, n in [25, 40)
    near_miss = [
        r for r in ranked
        if 25 <= r["validation"]["n"] < MIN_VAL_N
        and (r["validation"].get("baseline_lift_vs_frozen_bp") or -1) > 0.2
    ][:3]
    # Fill to max 3 with best near-miss (explicitly flagged — not promote-eligible)
    if len(shortlist) < 3 and near_miss:
        for r in near_miss:
            if len(shortlist) >= 3:
                break
            if r["key"] in {p["key"] for p in shortlist}:
                continue
            rr = dict(r)
            rr["flags"] = list(r["flags"]) + ["SHORTLIST_NEAR_MISS_N"]
            rr["promote_shadow"] = False
            shortlist.append(rr)

    # P2 purged comparison (keep P2 — do not delete): baseline vs baseline∩p2_purged_proxy
    # Proxy: on validation, isotonic fit on discovery only, apply as p2_hat>=0.55
    from copy import deepcopy

    def isotonic_fit(xs, ys):
        order = sorted(range(len(xs)), key=lambda i: xs[i])
        x_s = [xs[i] for i in order]
        y_s = [float(ys[i]) for i in order]
        stack = []
        for y in y_s:
            stack.append([1.0, y])
            while len(stack) >= 2:
                c0, s0 = stack[-2]
                c1, s1 = stack[-1]
                if (s0 / c0) <= (s1 / c1) + 1e-15:
                    break
                stack[-2] = [c0 + c1, s0 + s1]
                stack.pop()
        y_hat = []
        for c, s in stack:
            y_hat.extend([s / c] * int(c))
        return list(zip(x_s, y_hat))

    def iso_pred(steps, x):
        if not steps:
            return x
        y = steps[0][1]
        for xb, yb in steps:
            if x + 1e-15 >= xb:
                y = yb
            else:
                break
        return y

    # label hit2 from mid60>=2 as crude for p2 audit only
    disc_xy = [(r["ask"], 1.0 if r["mid60"] >= 2.0 else 0.0) for r in disc if r["baseline"]]
    steps = isotonic_fit([a for a, _ in disc_xy], [y for _, y in disc_xy]) if len(disc_xy) >= 40 else []
    p2_live_gate = lambda r: r["baseline"] and r["p2"] >= 0.50
    p2_purged_gate = lambda r: r["baseline"] and iso_pred(steps, r["ask"]) >= 0.55
    p2_compare = {
        "baseline": metrics(val, base_gate, baseline_n_val, baseline_exec_val or frozen_baseline_exec60),
        "baseline_and_live_p2": metrics(val, p2_live_gate, baseline_n_val, baseline_exec_val or frozen_baseline_exec60),
        "baseline_and_purged_iso_p2": metrics(val, p2_purged_gate, baseline_n_val, baseline_exec_val or frozen_baseline_exec60),
        "note": "P2 not deleted. Purged iso fitted on Discovery baseline bars only; evaluated on Validation.",
    }

    report = {
        "title": "TF2BP Phase-1B ENTRY v2 Candidate Research",
        "constraints": [
            "Baseline permanently frozen",
            "EXIT / SELL / LIVE restart forbidden",
            "Max 3 candidates",
            "Shadow promote requires Validation abs exec60 > 0bp",
            "P2 not deleted",
        ],
        "baseline": {
            "key": BASELINE_KEY,
            "frozen_exec60_bp": frozen_baseline_exec60,
            "measured_discovery_exec60_bp": baseline_exec_disc,
            "measured_validation_exec60_bp": baseline_exec_val,
            "discovery_n": baseline_n_disc,
            "validation_n": baseline_n_val,
            "cost_haircut_bp": COST_BP_LIVE_RT,
            "definition": "raw_ask_score >= 0.55; exec60 = mid60_return_bp - 1.84",
        },
        "splits": {
            "discovery_n": len(disc),
            "validation_n": len(val),
            "discovery_days": sorted(set(r["day"] for r in disc)),
            "validation_days": sorted(set(r["day"] for r in val)),
            "live14_n": len(live_feat),
            "rule": "Discovery=Oct6 + first 45% Oct7; Validation=remaining Oct7; LIVE14 held out",
        },
        "promotion_rules": {
            "validation_baseline_lift_bp": f"> {MIN_BASELINE_LIFT_BP}",
            "validation_abs_exec60_bp": f"> {MIN_ABS_EDGE_BP}",
            "trade_retention": f">= {MIN_RETENTION}",
            "validation_n": f">= {MIN_VAL_N}",
            "not_score_saturation_dependent": True,
            "multi_regime": True,
            "not_live14_overfit": "LIVE14 is sanity only; promotion decided on Validation",
        },
        "p2_audit": p2_compare,
        "all_candidates": [
            {k: v for k, v in r.items()} for r in ranked
        ],
        "shortlist_max3": shortlist,
        "near_miss_n25_39": near_miss,
        "shadow_promotion": {
            "any_promote": any(r["promote_shadow"] for r in shortlist),
            "promote_keys": [r["key"] for r in shortlist if r["promote_shadow"]],
            "next_step": (
                "Register promote_keys as separate Shadow keys (not Baseline). "
                "EXIT Phase-2 only after Shadow confirmation. LIVE restart forbidden now."
                if any(r["promote_shadow"] for r in shortlist)
                else "No candidate cleared Absolute exec60 > 0 on Validation. "
                     "Shortlist is IMPROVED_BUT_ALPHA_NOT_READY only. Do not open EXIT Phase-2. "
                     "Do not restart LIVE."
            ),
        },
        "tree": {
            "baseline": BASELINE_KEY,
            "candidates": [r["key"] for r in shortlist],
            "near_miss": [r["key"] for r in near_miss],
        },
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))

    print(json.dumps({
        "wrote": str(OUT),
        "baseline_val_exec60": baseline_exec_val,
        "baseline_val_n": baseline_n_val,
        "shortlist": [
            {
                "key": r["key"],
                "promote": r["promote_shadow"],
                "flags": r["flags"],
                "val_abs": r["validation"]["abs_exec60_bp"],
                "val_lift_frozen": r["validation"]["baseline_lift_vs_frozen_bp"],
                "retention": r["validation"]["trade_retention"],
                "n": r["validation"]["n"],
            }
            for r in shortlist
        ],
        "promote_keys": report["shadow_promotion"]["promote_keys"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
