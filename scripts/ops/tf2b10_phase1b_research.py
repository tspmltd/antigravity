#!/usr/bin/env python3
"""TF2B10.0 Phase-1B — ENTRY research only.

TF2BP_v1 frozen. No EXIT / SELL / mom_dead / 10s / P2 / LIVE changes.
Thresholds fit on Discovery only. Validation scored once. LIVE14 is sanity.
"""
from __future__ import annotations

import json
import math
import statistics as st
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

AG = Path("/home/azureuser/antigravity")
SHADOW = AG / "data" / "tf2bp_shadow"
LIVE_TRADES = AG / "data" / "mm_research" / "tf2bp_micro_live_trades.jsonl"
OUT = AG / "data" / "mm_research" / "tf2b10_phase1b_report.json"

# Frozen. Do not re-estimate from LIVE14.
BASELINE_EXEC60 = -1.67
ENTRY_DRAG_BP = 0.9538503996231581  # LIVE14 mean, Phase-0, frozen
EXIT_DRAG_BP = 0.8831240961777338
COST_BP = 1.84  # entry_drag + exit_drag, locked round-trip
THR = 0.55
MIN_RETENTION = 0.25
MIN_VAL_N = 40
EPS = 1e-9

DISCOVERY_DAYS = {"2026-10-06", "2026-10-07"}
VALIDATION_DAYS = {"2026-10-08"}
# 2026-10-09 shadow stopped at VM poweroff — not used to fit or promote.


def load_jsonl(path: Path) -> List[dict]:
    if not path.exists():
        return []
    rows = []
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
    root = SHADOW / kind
    rows: List[dict] = []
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
    lo = int(math.floor(i))
    hi = min(lo + 1, len(ys) - 1)
    f = i - lo
    return ys[lo] * (1 - f) + ys[hi] * f


def r4(v: Optional[float]) -> Optional[float]:
    if v is None or not math.isfinite(v):
        return None
    return round(float(v), 4)


def parse_ts(ts: str) -> datetime:
    return datetime.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")


def build_rows() -> List[dict]:
    outcomes = {
        r["observation_id"]: r
        for r in load_shadow("outcomes")
        if r.get("observation_id")
    }
    rows = []
    for r in load_shadow("observations"):
        oid = r.get("observation_id")
        out = outcomes.get(oid)
        if not out:
            continue
        cell = (out.get("futures") or {}).get("h60") or {}
        mid60 = cell.get("future_return_bp")
        if mid60 is None:
            continue
        past60 = r.get("past_mid_return_60s_bp")
        past180 = r.get("past_mid_return_180s_bp")
        past10 = r.get("past_mid_return_10s_bp")
        if past60 is None or past180 is None or past10 is None:
            continue
        mid = float(r.get("mid") or 0) or 1.0
        buy10 = float(r.get("buy10") or 0)
        sell10 = float(r.get("sell10") or 0)
        buy60 = float(r.get("buy60") or 0)
        sell60 = float(r.get("sell60") or 0)
        d10 = float(r.get("flow_delta10") or 0)
        d60 = float(r.get("flow_delta60") or 0)
        d180 = float(r.get("flow_delta180") or 0)
        ask_cancel = float(r.get("ask_cancel") or 0)
        ask_refill = float(r.get("ask_refill") or 0)
        bid_cancel = float(r.get("bid_cancel") or 0)
        bid_refill = float(r.get("bid_refill") or 0)
        ask_depth = float(r.get("ask_depth") or 0)
        micro_dev = float(r.get("micro_dev") or 0)
        micro_dev_bp = (micro_dev / mid) * 1e4
        buy_aggr10 = buy10 / (buy10 + sell10 + EPS)
        buy_aggr60 = buy60 / (buy60 + sell60 + EPS)
        ask_deplete = ask_cancel / (ask_cancel + ask_refill + EPS)
        ask_failed = ask_cancel > ask_refill
        bid_support = bid_refill >= bid_cancel and float(r.get("best_bid_size") or 0) > 0
        imb = float(r.get("imbalance") or 0)
        past60_f = float(past60)
        past180_f = float(past180)
        past10_f = float(past10)
        accel = float(r.get("flow_acceleration_60_180") or (d60 / 60.0 - d180 / 180.0))
        persist_flag = d180 > 0 and d60 > 0 and d10 > 0 and float(r.get("flow_persistence") or 0) > 0
        mid60_f = float(mid60)
        exec60 = mid60_f - COST_BP
        mfe = out.get("max_favorable_mid_bp")
        mae = out.get("max_adverse_mid_bp")
        rows.append({
            "observation_id": oid,
            "timestamp": r.get("timestamp") or "",
            "day": (r.get("timestamp") or "")[:10],
            "ask": float(r.get("raw_ask_score") or 0),
            "baseline": float(r.get("raw_ask_score") or 0) >= THR,
            "mid60": mid60_f,
            "exec60": exec60,
            "mfe": float(mfe) if mfe is not None else None,
            "mae": float(mae) if mae is not None else None,
            "hit2": mid60_f >= 2.0,
            "buy60": buy60,
            "buy_aggr10": buy_aggr10,
            "buy_aggr60": buy_aggr60,
            "ask_depth": ask_depth,
            "ask_cancel": ask_cancel,
            "ask_refill": ask_refill,
            "ask_deplete": ask_deplete,
            "ask_failed": ask_failed,
            "bid_cancel": bid_cancel,
            "bid_refill": bid_refill,
            "bid_support": bid_support,
            "imb": imb,
            "micro_dev_bp": micro_dev_bp,
            "past10": past10_f,
            "past60": past60_f,
            "past180": past180_f,
            "d10": d10,
            "d60": d60,
            "d180": d180,
            "accel": accel,
            "persist_flag": persist_flag,
            "reversal_path": past180_f <= 0 and past60_f > past180_f and d10 > 0 and buy_aggr10 >= 0.55,
            "falling_rebound": past180_f < 0 and past60_f > 0 and d10 > 0 and buy_aggr10 >= 0.55,
            "acceleration_cls": accel > 0 and past60_f > past180_f and d10 > 0,
            "exhaustion_cls": buy_aggr60 >= 0.55 and accel <= 0 and ask_failed,
        })
    rows.sort(key=lambda z: z["timestamp"])
    return rows


def hours_span(rows: List[dict]) -> float:
    if len(rows) < 2:
        return 0.0
    a = parse_ts(rows[0]["timestamp"])
    b = parse_ts(rows[-1]["timestamp"])
    return max((b - a).total_seconds() / 3600.0, 1e-6)


def metrics(rows: List[dict], gate: Callable[[dict], bool], baseline_n: int) -> Dict[str, Any]:
    sel = [r for r in rows if gate(r)]
    n = len(sel)
    execs = [r["exec60"] for r in sel]
    mids = [r["mid60"] for r in sel]
    mfes = [r["mfe"] for r in sel if r["mfe"] is not None]
    maes = [r["mae"] for r in sel if r["mae"] is not None]
    abs_edge = mean(execs)
    span_h = hours_span(sel) if sel else 0.0
    # Rate vs the parent window length, not the selected subset span.
    parent_h = hours_span(rows)
    per_day = (n / parent_h * 24.0) if parent_h > 0 else None
    return {
        "n": n,
        "trades_per_day": r4(per_day),
        "hit2": r4(mean([1.0 if r["hit2"] else 0.0 for r in sel])),
        "mfe": r4(mean(mfes)),
        "mae": r4(mean(maes)),
        "mid60": r4(mean(mids)),
        "exec60": r4(abs_edge),
        "baseline_ratio_bp": r4((abs_edge - BASELINE_EXEC60) if abs_edge is not None else None),
        "absolute_bp": r4(abs_edge),
        "trade_retention": r4((n / baseline_n) if baseline_n else None),
        "span_hours_selected": r4(span_h),
    }


def regime(rows: List[dict], gate: Callable[[dict], bool]) -> Dict[str, Any]:
    buckets = {
        "up60": lambda r: r["past60"] > 1.0,
        "flat60": lambda r: abs(r["past60"]) <= 1.0,
        "down60": lambda r: r["past60"] < -1.0,
    }
    out = {}
    for name, pred in buckets.items():
        sub = [r for r in rows if pred(r) and gate(r)]
        out[name] = {"n": len(sub), "exec60": r4(mean([r["exec60"] for r in sub]))}
    populated = [v for v in out.values() if v["n"] >= 15 and v["exec60"] is not None]
    positive = [v for v in populated if v["exec60"] > 0]
    # Edge is regime-stable only when more than one regime actually clears 0bp.
    stable = len(positive) >= 2
    return {
        "regimes": out,
        "stable": stable,
        "regimes_n15": len(populated),
        "regimes_exec_positive": len(positive),
    }


def class_table(rows: List[dict]) -> List[dict]:
    classes = [
        ("Persistent", lambda r: r["persist_flag"]),
        ("Reversal", lambda r: r["reversal_path"]),
        ("Acceleration", lambda r: r["acceleration_cls"]),
        ("Exhaustion", lambda r: r["exhaustion_cls"]),
        ("Falling-price rebound", lambda r: r["falling_rebound"]),
        ("Ask failed after buy", lambda r: r["buy_aggr60"] >= 0.55 and r["ask_failed"] and r["micro_dev_bp"] > 0),
        ("Ask held after buy", lambda r: r["buy_aggr60"] >= 0.55 and (not r["ask_failed"]) and r["micro_dev_bp"] > 0),
    ]
    base_n = sum(1 for r in rows if r["baseline"])
    out = []
    for name, gate in classes:
        m = metrics(rows, gate, base_n)
        out.append({"class": name, **m})
    return out


def empirical_cdf(sample: List[float]) -> Callable[[float], float]:
    ys = sorted(sample)
    n = len(ys)

    def cdf(x: float) -> float:
        # fraction of discovery sample <= x
        lo, hi = 0, n
        while lo < hi:
            mid = (lo + hi) // 2
            if ys[mid] <= x:
                lo = mid + 1
            else:
                hi = mid
        return lo / n if n else 0.0

    return cdf


def load_live14(obs_by_time: List[dict]) -> List[dict]:
    """Join each LIVE fill to the latest shadow bar at or before entry. No refit."""
    times = [(parse_ts(r["timestamp"]), r) for r in obs_by_time]
    out = []
    for t in load_jsonl(LIVE_TRADES):
        if "real_entry" not in t:
            continue
        ts = parse_ts(t["ts_jst"].replace("+09:00", ""))
        # binary search latest <= ts
        lo, hi = 0, len(times)
        while lo < hi:
            mid = (lo + hi) // 2
            if times[mid][0] <= ts:
                lo = mid + 1
            else:
                hi = mid
        if lo == 0:
            continue
        bar_ts, bar = times[lo - 1]
        lag = (ts - bar_ts).total_seconds()
        if lag > 30:
            continue
        mid_e = float(t["signal_mid_entry"])
        mid_x = float(t["signal_mid_exit"])
        sz = float(t["size"])
        notional = mid_e * sz
        paper_bp = ((mid_x - mid_e) / mid_e) * 1e4 if mid_e else 0.0
        entry_bp = (float(t["slip_entry"]) / notional) * 1e4 if notional else 0.0
        exit_bp = (float(t["slip_exit"]) / notional) * 1e4 if notional else 0.0
        exec_bp = paper_bp - entry_bp - exit_bp
        out.append({
            "n": t.get("n"),
            "bar": bar,
            "lag_sec": lag,
            "paper_bp": paper_bp,
            "entry_drag_bp": entry_bp,
            "exit_drag_bp": exit_bp,
            "exec_bp": exec_bp,
        })
    return out


def live_sanity(gate: Callable[[dict], bool], live: List[dict]) -> Dict[str, Any]:
    keep = [r for r in live if gate(r["bar"])]
    execs = [r["exec_bp"] for r in keep]
    return {
        "n_live": len(live),
        "n_keep": len(keep),
        "retention": r4(len(keep) / len(live) if live else None),
        "mean_exec_bp": r4(mean(execs)),
        "mean_paper_bp": r4(mean([r["paper_bp"] for r in keep])),
        "underpowered": len(keep) < 5,
    }


def overfit_risk(disc_exec: Optional[float], val_exec: Optional[float], live_m: Dict[str, Any], n_filters: int) -> str:
    if disc_exec is None or val_exec is None:
        return "HIGH"
    gap = disc_exec - val_exec
    if gap > 1.0:
        return "HIGH"
    if live_m["n_keep"] >= 5 and live_m["mean_exec_bp"] is not None and val_exec > 0 and live_m["mean_exec_bp"] < -1.0:
        return "HIGH"
    if live_m["underpowered"] or n_filters >= 4:
        return "MEDIUM"
    if gap > 0.5:
        return "MEDIUM"
    return "LOW"


def main() -> None:
    rows = build_rows()
    disc = [r for r in rows if r["day"] in DISCOVERY_DAYS]
    val = [r for r in rows if r["day"] in VALIDATION_DAYS]
    leftover = [r for r in rows if r["day"] not in DISCOVERY_DAYS and r["day"] not in VALIDATION_DAYS]

    base_gate: Callable[[dict], bool] = lambda r: r["baseline"]
    n_base_d = sum(1 for r in disc if r["baseline"])
    n_base_v = sum(1 for r in val if r["baseline"])
    base_d = metrics(disc, base_gate, n_base_d)
    base_v = metrics(val, base_gate, n_base_v)
    base_d["trade_retention"] = 1.0
    base_v["trade_retention"] = 1.0

    # Discovery-only thresholds. Not touched after this block.
    aggr_p60 = pct([r["buy_aggr60"] for r in disc], 60) or 0.55
    dep_p60 = pct([r["ask_deplete"] for r in disc], 60) or 0.55
    depths = [r["ask_depth"] for r in disc if r["ask_depth"] > 0]
    robust_floor = pct(depths, 10) or 1.0
    flow_depth = []
    for r in disc:
        den = max(r["ask_depth"], robust_floor)
        r["_flow_depth"] = max(r["d60"], 0.0) / den
        flow_depth.append(r["_flow_depth"])
    for r in val:
        den = max(r["ask_depth"], robust_floor)
        r["_flow_depth"] = max(r["d60"], 0.0) / den
    for r in leftover:
        den = max(r["ask_depth"], robust_floor)
        r["_flow_depth"] = max(r["d60"], 0.0) / den
    fd_p80 = pct(flow_depth, 80) or 0.0
    cdf_flow = empirical_cdf([r["buy60"] for r in disc])
    cdf_depth = empirical_cdf([r["ask_depth"] for r in disc])

    def flow_depth_gate(r: dict) -> bool:
        return r["_flow_depth"] >= fd_p80

    def rank_gate(r: dict) -> bool:
        # C: high buy-flow rank AND relatively thin ask book. Not a monotone of the ratio.
        return cdf_flow(r["buy60"]) >= 0.80 and cdf_depth(r["ask_depth"]) <= 0.40

    def l1(r: dict) -> bool:
        # Bought, and the ask did not hold, and microprice lifted.
        return r["buy_aggr60"] >= aggr_p60 and r["ask_failed"] and r["micro_dev_bp"] > 0

    def l2(r: dict) -> bool:
        return l1(r) and r["bid_support"] and r["imb"] > 0

    def r1(r: dict) -> bool:
        # 180s background weak → 60s improvement → 10s confirmation. Persistence not required.
        return r["reversal_path"] and r["micro_dev_bp"] > 0 and r["ask_failed"]

    def r2(r: dict) -> bool:
        return r["falling_rebound"] and r["ask_failed"] and r["micro_dev_bp"] > 0

    def d_sep(r: dict) -> bool:
        # Flow and liquidity response are separate gates. No WALL_FLOOR × sat01.
        return r["buy_aggr60"] >= aggr_p60 and r["ask_deplete"] >= dep_p60 and r["micro_dev_bp"] > 0

    specs = [
        {
            "name": "L1_ask_failed",
            "mechanism": "Taker buy met an ask that did not refill. Microprice lifted through the failed ask.",
            "rule": f"buy_aggr60>=p60({aggr_p60:.4f}) AND ask_cancel>ask_refill AND micro_dev_bp>0",
            "gate": l1,
            "n_filters": 3,
            "family": "Liquidity Response",
        },
        {
            "name": "L2_ask_failed_bid_support",
            "mechanism": "Ask failed under buy pressure while the bid refilled and imbalance stayed positive.",
            "rule": "L1 AND bid_refill>=bid_cancel AND imbalance>0",
            "gate": l2,
            "n_filters": 5,
            "family": "Liquidity Response",
        },
        {
            "name": "R1_reversal_180_60_10",
            "mechanism": "180s background was not up, 60s improved on that background, 10s buy confirmed, and the ask failed.",
            "rule": "past180<=0 AND past60>past180 AND flow_delta10>0 AND buy_aggr10>=0.55 AND micro_dev_bp>0 AND ask_cancel>ask_refill",
            "gate": r1,
            "n_filters": 6,
            "family": "Reversal",
        },
        {
            "name": "R2_falling_rebound",
            "mechanism": "Price had fallen over 180s, 60s mid turned positive, 10s buy confirmed, ask failed.",
            "rule": "past180<0 AND past60>0 AND flow_delta10>0 AND buy_aggr10>=0.55 AND ask_cancel>ask_refill AND micro_dev_bp>0",
            "gate": r2,
            "n_filters": 6,
            "family": "Reversal",
        },
        {
            "name": "S_flow_over_robust_depth",
            "mechanism": "Raw 60s net buy flow divided by robust ask depth. log1p is the same gate at a percentile cutoff.",
            "rule": f"max(flow_delta60,0)/max(ask_depth, p10_depth={robust_floor:.4f}) >= discovery p80 ({fd_p80:.6f})",
            "gate": flow_depth_gate,
            "n_filters": 1,
            "family": "Score v2",
        },
        {
            "name": "S_rank_flow_thin_ask",
            "mechanism": "Discovery rank: high buy-flow percentile and thin ask-depth percentile. Not monotone with the ratio.",
            "rule": "CDF_discovery(buy60)>=0.80 AND CDF_discovery(ask_depth)<=0.40",
            "gate": rank_gate,
            "n_filters": 2,
            "family": "Score v2",
        },
        {
            "name": "D_flow_sep_liq",
            "mechanism": "Buy-flow gate and liquidity-response gate are separate. No wall-floor saturation product.",
            "rule": f"buy_aggr60>=p60({aggr_p60:.4f}) AND ask_deplete_ratio>=p60({dep_p60:.4f}) AND micro_dev_bp>0",
            "gate": d_sep,
            "n_filters": 3,
            "family": "Score v2",
        },
    ]

    live = load_live14(rows)
    live_base_exec = r4(mean([r["exec_bp"] for r in live]))
    live_entry = r4(mean([r["entry_drag_bp"] for r in live]))
    live_exit = r4(mean([r["exit_drag_bp"] for r in live]))

    evaluated = []
    for spec in specs:
        md = metrics(disc, spec["gate"], n_base_d)
        mv = metrics(val, spec["gate"], n_base_v)
        stab = regime(val, spec["gate"])
        live_m = live_sanity(spec["gate"], live)
        risk = overfit_risk(md["exec60"], mv["exec60"], live_m, spec["n_filters"])
        disc_ok = (
            md["exec60"] is not None
            and md["exec60"] > 0
            and md["baseline_ratio_bp"] is not None
            and md["baseline_ratio_bp"] > 0
        )
        val_ok = (
            mv["n"] >= MIN_VAL_N
            and mv["exec60"] is not None
            and mv["exec60"] > 0
            and mv["baseline_ratio_bp"] is not None
            and mv["baseline_ratio_bp"] > 0
            and mv["trade_retention"] is not None
            and mv["trade_retention"] >= MIN_RETENTION
            and stab["stable"]
            and disc_ok
        )
        live_contradicts = (
            live_m["n_keep"] >= 5
            and live_m["mean_exec_bp"] is not None
            and live_m["mean_exec_bp"] < -1.0
        )
        live_supports = (
            live_m["n_keep"] >= 5
            and live_m["mean_exec_bp"] is not None
            and live_m["mean_exec_bp"] > 0
        )
        evaluated.append({
            "name": spec["name"],
            "family": spec["family"],
            "mechanism": spec["mechanism"],
            "rule": spec["rule"],
            "discovery_n": md["n"],
            "validation_n": mv["n"],
            "discovery": md,
            "validation": mv,
            "trades_per_day_validation": mv["trades_per_day"],
            "hit2": mv["hit2"],
            "mfe": mv["mfe"],
            "mae": mv["mae"],
            "mid60": mv["mid60"],
            "exec60": mv["exec60"],
            "baseline_ratio_bp": mv["baseline_ratio_bp"],
            "absolute_bp": mv["absolute_bp"],
            "trade_retention_pct": r4((mv["trade_retention"] or 0) * 100),
            "regime_stability": stab,
            "overfit_risk": risk,
            "live14": live_m,
            "numeric_pass": val_ok and not live_contradicts,
            "live_supports": live_supports,
            "live_contradicts": live_contradicts,
            "disc_ok": disc_ok,
        })

    passing = [e for e in evaluated if e["numeric_pass"]]
    passing.sort(key=lambda e: (e["exec60"] or -999, e["trade_retention_pct"] or 0), reverse=True)
    shortlist = passing[:3]
    ready = [e for e in shortlist if e["live_supports"] and e["overfit_risk"] != "HIGH"]

    # Promising requires the same direction on Discovery and Validation.
    # A validation-only lift that loses on Discovery is not OOS-stable.
    improved = [
        e for e in evaluated
        if e["validation"]["n"] >= MIN_VAL_N
        and (e["baseline_ratio_bp"] or -1) > 0
        and (e["discovery"]["baseline_ratio_bp"] or -1) > 0
        and (e["absolute_bp"] is None or e["absolute_bp"] <= 0)
        and (e["trade_retention_pct"] or 0) >= MIN_RETENTION * 100
    ]

    if len(val) < 500 or len(disc) < 500:
        verdict = "INCONCLUSIVE_DATA_GAP"
    elif ready:
        verdict = "ENTRY_V2_CANDIDATE_READY_FOR_SHADOW"
    elif passing or improved:
        verdict = "ENTRY_V2_RESEARCH_PROMISING_BUT_NOT_READY"
    else:
        verdict = "ENTRY_V2_NOT_SUPPORTED"

    report = {
        "title": "TF2B10.0 Phase-1B",
        "verdict": verdict,
        "baseline_frozen": {
            "name": "TF2BP_v1",
            "exec60_bp": BASELINE_EXEC60,
            "changed": False,
            "comparison": "Candidate exec60 - (-1.67bp)",
        },
        "cost_model": {
            "paper_edge": "mid60 future_return_bp",
            "entry_drag_bp": ENTRY_DRAG_BP,
            "exit_drag_bp": EXIT_DRAG_BP,
            "exec_edge": "mid60 - 1.84",
            "cost_locked_bp": COST_BP,
            "refit_on_live14": False,
        },
        "splits": {
            "discovery_days": sorted(DISCOVERY_DAYS),
            "validation_days": sorted(VALIDATION_DAYS),
            "discovery_n": len(disc),
            "validation_n": len(val),
            "discovery_hours": r4(hours_span(disc)),
            "validation_hours": r4(hours_span(val)),
            "excluded_days": sorted({r["day"] for r in leftover}),
            "excluded_n": len(leftover),
            "excluded_reason": "2026-10-09 shadow stopped at VM poweroff 10:49 JST. Not used to fit or promote.",
            "live14_joined": len(live),
        },
        "frozen_thresholds": {
            "buy_aggr60_p60": aggr_p60,
            "ask_deplete_p60": dep_p60,
            "ask_depth_p10_robust": robust_floor,
            "flow_depth_p80": fd_p80,
            "note": "Fit on Discovery only. log1p(flow/depth) p80 selects the same bars as raw flow/depth p80.",
        },
        "baseline_measured": {
            "discovery": base_d,
            "validation": base_v,
            "note": "Measured exec60 is reported. Ranking uses frozen -1.67, not the remeasured mean.",
        },
        "discovery_class_comparison": class_table(disc),
        "validation_class_comparison": class_table(val),
        "candidates": evaluated,
        "shortlist_max3": [
            {k: e[k] for k in (
                "name", "family", "mechanism", "rule", "discovery_n", "validation_n",
                "trades_per_day_validation", "hit2", "mfe", "mae", "mid60", "exec60",
                "baseline_ratio_bp", "absolute_bp", "trade_retention_pct",
                "regime_stability", "overfit_risk", "live14", "numeric_pass", "live_supports",
            )}
            for e in shortlist
        ],
        "live14_all": {
            "n_fills": 14,
            "n_joined": len(live),
            "mean_entry_drag_bp": live_entry,
            "mean_exit_drag_bp": live_exit,
            "mean_exec_bp": live_base_exec,
            "frozen_drags_bp": {"entry": ENTRY_DRAG_BP, "exit": EXIT_DRAG_BP, "roundtrip": COST_BP},
            "note": (
                "14 LIVE fills exist (2026-10-07 11:30-12:37 JST) but shadow tape has no bars "
                "from 10:00 through 12:59 JST that day. Gates were not applied and were not fit "
                "to LIVE14. Cost haircut stays the locked 0.954 + 0.883 = 1.84bp."
            ),
        },
        "prohibitions_honored": [
            "TF2BP_v1 unchanged",
            "LIVE not restarted",
            "no real orders",
            "EXIT unchanged",
            "mom_dead unchanged",
            "no SELL",
            "10s bar unchanged",
            "P2 not deleted",
        ],
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({
        "verdict": verdict,
        "out": str(OUT),
        "disc_n": len(disc),
        "val_n": len(val),
        "base_val_exec60": base_v["exec60"],
        "base_val_n": base_v["n"],
        "live_n": len(live),
        "live_exec": live_base_exec,
        "shortlist": [e["name"] for e in shortlist],
        "candidates": [
            {
                "name": e["name"],
                "d_n": e["discovery_n"],
                "v_n": e["validation_n"],
                "exec60": e["exec60"],
                "ratio": e["baseline_ratio_bp"],
                "ret": e["trade_retention_pct"],
                "pass": e["numeric_pass"],
                "live_n": e["live14"]["n_keep"],
                "live_exec": e["live14"]["mean_exec_bp"],
                "risk": e["overfit_risk"],
                "stable": e["regime_stability"]["stable"],
            }
            for e in evaluated
        ],
    }, indent=2))


if __name__ == "__main__":
    main()
