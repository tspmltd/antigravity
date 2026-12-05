#!/usr/bin/env python3
"""TF2BP Phase-1 ENTRY α再構築 — 7固定トラック調査。

EXIT再fitなし / P2削除なし / SELLなし / 10s変更なし（優位性検証のみ）。
"""
from __future__ import annotations

import json
import math
import statistics as st
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

AG = Path("/home/azureuser/antigravity")
SHADOW = AG / "data" / "tf2bp_shadow"
LIVE_TRADES = AG / "data" / "mm_research" / "tf2bp_micro_live_trades.jsonl"
OUT = AG / "data" / "mm_research" / "tf2bp_phase1_entry_alpha_rebuild.json"

WALL_FLOOR = 0.05
THR = 0.55
P2_MIN = 0.50
COST_BP_LIVE_RT = 1.84  # measured LIVE round-trip mid→fill (Phase-0 cost decomp)
COST_BP_EST = 1.5  # shadow estimated_cost_bp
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


def mean(xs):
    return st.mean(xs) if xs else None


def pct(xs, p):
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


def clip01(x: float) -> float:
    if not math.isfinite(x):
        return 0.0
    return 0.0 if x < 0 else 1.0 if x > 1 else float(x)


def isotonic_fit(xs: List[float], ys: List[float]):
    if not xs:
        return []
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


def isotonic_predict(steps, x: float) -> float:
    if not steps:
        return clip01(float(x))
    y = steps[0][1]
    for xb, yb in steps:
        if x + 1e-15 >= xb:
            y = yb
        else:
            break
    return clip01(float(y))


def fut_ret(out: Optional[dict], h: int) -> Optional[float]:
    if not out:
        return None
    cell = (out.get("futures") or {}).get(f"h{h}") or {}
    v = cell.get("future_return_bp")
    return float(v) if v is not None else None


def hit2_path(out: Optional[dict]) -> Optional[int]:
    if not out:
        return None
    mfe = out.get("max_favorable_mid_bp")
    if mfe is not None:
        return 1 if float(mfe) >= 2.0 else 0
    for h in (60, 30, 120):
        r = fut_ret(out, h)
        if r is not None:
            return 1 if r >= 2.0 else 0
    return None


def exec_adj_edge_bp(out: Optional[dict], horizon: int = 60, cost_bp: float = COST_BP_LIVE_RT) -> Optional[float]:
    """Mid return at horizon minus measured LIVE RT drag (proxy for MARKET entry)."""
    r = fut_ret(out, horizon)
    if r is None:
        return None
    return r - cost_bp


def split_lift(rows: List[dict], key: str, ykey: str = "y"):
    xs = [r[key] for r in rows if r.get(key) is not None and r.get(ykey) is not None]
    if len(xs) < 40:
        return None
    med = pct(xs, 50)
    hi = [r[ykey] for r in rows if r.get(key) is not None and r[key] >= med and r.get(ykey) is not None]
    lo = [r[ykey] for r in rows if r.get(key) is not None and r[key] < med and r.get(ykey) is not None]
    return {
        "metric": key,
        "median": med,
        "n_high": len(hi),
        "n_low": len(lo),
        "mean_high": mean(hi),
        "mean_low": mean(lo),
        "lift": (mean(hi) or 0) - (mean(lo) or 0),
    }


def main():
    obs = load_shadow("observations")
    outcomes = {r["observation_id"]: r for r in load_shadow("outcomes") if r.get("observation_id")}
    live = [r for r in load_jsonl(LIVE_TRADES) if "real_entry" in r]

    # Join working set
    rows = []
    for r in obs:
        oid = r.get("observation_id")
        out = outcomes.get(oid)
        ask = float(r.get("raw_ask_score") or 0)
        wall = max(WALL_FLOOR, float(r.get("best_ask_size") or 0) or WALL_FLOOR)
        buy60 = float(r.get("buy60") or 0)
        sell60 = float(r.get("sell60") or 0)
        buy10 = float(r.get("buy10") or 0)
        buy180 = float(r.get("buy180") or 0)
        x60 = buy60 / wall if wall > 0 else 0.0
        ask_cancel = float(r.get("ask_cancel") or 0)
        ask_refill = float(r.get("ask_refill") or 0)
        bid_cancel = float(r.get("bid_cancel") or 0)
        bid_refill = float(r.get("bid_refill") or 0)
        ask_depth = float(r.get("ask_depth") or 0) or float(r.get("best_ask_size") or 0)
        # ASK depletion proxy: cancel-heavy / poor refill on ask side, normalized
        ask_net_deplete = ask_cancel - ask_refill
        ask_deplete_ratio = ask_cancel / (ask_cancel + ask_refill + EPS)
        imb = float(r.get("imbalance") or 0)
        micro_dev = float(r.get("micro_dev") or 0)
        # micro_dev in JPY in shadow; convert rough bp
        mid = float(r.get("mid") or 0) or 1.0
        micro_dev_bp = (micro_dev / mid) * 1e4
        past60 = r.get("past_mid_return_60s_bp")
        past180 = r.get("past_mid_return_180s_bp")
        past10 = r.get("past_mid_return_10s_bp")
        d10 = float(r.get("flow_delta10") or 0)
        d60 = float(r.get("flow_delta60") or 0)
        d180 = float(r.get("flow_delta180") or 0)
        # persistence: same-side buy rate continuity (60s vs 180s), not discrete flag
        persist = (buy60 / 60.0) / (buy180 / 180.0 + EPS)
        # acceleration: rate60 - rate180 (signed flow)
        accel = d60 / 60.0 - d180 / 180.0
        # reversal: short vs long past mid
        past60_f = float(past60) if past60 is not None else 0.0
        past180_f = float(past180) if past180 is not None else 0.0
        reversal = past60_f - past180_f  # recent turn vs background
        # flow turn: recent signed flow flips vs background
        flow_turn = (1.0 if d60 * d180 < 0 else 0.0) * abs(d60)
        y_hit = hit2_path(out)
        y_exec60 = exec_adj_edge_bp(out, 60, COST_BP_LIVE_RT)
        y_mid60 = fut_ret(out, 60)
        y_exec30 = exec_adj_edge_bp(out, 30, COST_BP_LIVE_RT)
        rows.append({
            **{k: r.get(k) for k in (
                "observation_id", "timestamp", "classification", "p2", "threshold_pass",
                "best_ask_size", "spread",
            )},
            "ask": ask,
            "p2": float(r.get("p2") or 0),
            "wall": wall,
            "wall_is_floor": abs(wall - WALL_FLOOR) < 1e-12 or float(r.get("best_ask_size") or 0) < WALL_FLOOR + 1e-12,
            "x60": x60,
            "sat60": sat01(x60),
            "clip60": clip01(x60),
            "buy60": buy60,
            "sell60": sell60,
            "buy10": buy10,
            "buy180": buy180,
            "ask_cancel": ask_cancel,
            "ask_refill": ask_refill,
            "bid_cancel": bid_cancel,
            "bid_refill": bid_refill,
            "ask_net_deplete": ask_net_deplete,
            "ask_deplete_ratio": ask_deplete_ratio,
            "imb": imb,
            "micro_dev_bp": micro_dev_bp,
            "past10": float(past10) if past10 is not None else None,
            "past60": past60_f,
            "past180": past180_f,
            "d10": d10,
            "d60": d60,
            "d180": d180,
            "persist": persist,
            "accel": accel,
            "reversal": reversal,
            "flow_turn": flow_turn,
            "pass": ask >= THR,
            "y_hit": y_hit,
            "y_mid60": y_mid60,
            "y_exec60": y_exec60,
            "y_exec30": y_exec30,
            "mfe": float(out["max_favorable_mid_bp"]) if out and out.get("max_favorable_mid_bp") is not None else None,
            "mae": float(out["max_adverse_mid_bp"]) if out and out.get("max_adverse_mid_bp") is not None else None,
        })

    pass_rows = [r for r in rows if r["pass"] and r["y_hit"] is not None]
    all_labeled = [r for r in rows if r["y_hit"] is not None]

    # ========== 1 Score saturation ==========
    x95 = -math.log(0.05)
    live_ask_eq1 = sum(1 for t in live if float(t.get("ask_score") or 0) >= 0.999) / max(1, len(live))
    live_wall_floor = sum(1 for t in live if abs(float(t.get("wall") or 0) - WALL_FLOOR) < 1e-9) / max(1, len(live))

    # What does THR select? Compare distributions pass vs fail
    def dist(xs):
        return {"n": len(xs), "mean": mean(xs), "p50": pct(xs, 50), "p90": pct(xs, 90), "frac_eq1": sum(1 for x in xs if x >= 0.999) / len(xs) if xs else None}

    thr_bands = []
    for lo, hi in [(0.0, 0.55), (0.55, 0.70), (0.70, 0.85), (0.85, 0.95), (0.95, 1.01)]:
        sub = [r for r in all_labeled if lo <= r["ask"] < hi]
        thr_bands.append({
            "band": f"{lo:.2f}-{hi:.2f}",
            "n": len(sub),
            "hit2": mean([r["y_hit"] for r in sub]),
            "exec60_mean": mean([r["y_exec60"] for r in sub if r["y_exec60"] is not None]),
            "mid60_mean": mean([r["y_mid60"] for r in sub if r["y_mid60"] is not None]),
            "wall_floor_frac": mean([1.0 if r["wall_is_floor"] else 0.0 for r in sub]),
            "x60_p50": pct([r["x60"] for r in sub], 50),
        })

    # Decomposition of ask=1.0 causes among pass
    sat_causes = {
        "pass_n": len(pass_rows),
        "ask_eq1_frac": sum(1 for r in pass_rows if r["ask"] >= 0.999) / len(pass_rows) if pass_rows else None,
        "wall_floor_frac": sum(1 for r in pass_rows if r["wall_is_floor"]) / len(pass_rows) if pass_rows else None,
        "x60_ge_3_frac": sum(1 for r in pass_rows if r["x60"] >= x95) / len(pass_rows) if pass_rows else None,
        "x60_mean": mean([r["x60"] for r in pass_rows]),
        "x60_p50": pct([r["x60"] for r in pass_rows], 50),
        "sat60_mean": mean([r["sat60"] for r in pass_rows]),
        "clip_would_eq1_frac": sum(1 for r in pass_rows if r["clip60"] >= 0.999) / len(pass_rows) if pass_rows else None,
        "thr_selects": "binary zero vs non-zero mostly; among pass, score rank weak above 0.85 on exec-adj",
    }

    t1 = {
        "mechanics": {
            "WALL_FLOOR": WALL_FLOOR,
            "sat01": "1-exp(-flow/wall)",
            "x_for_0.95": x95,
            "flow60_at_floor_for_sat095": x95 * WALL_FLOOR,
            "chain": "tiny best_ask_size → floor 0.05 → flow/wall ≫ 3 → sat01≈1 → weighted trend≈1 → ask=1.0",
        },
        "live": {"n": len(live), "ask_eq1_frac": live_ask_eq1, "wall_floor_frac": live_wall_floor},
        "shadow_ask_dist_all": dist([r["ask"] for r in rows]),
        "shadow_ask_dist_pass": dist([r["ask"] for r in pass_rows]),
        "thr_bands_exec_adjusted": thr_bands,
        "saturation_causes": sat_causes,
        "verdict": (
            "Root cause is WALL_FLOOR interacting with sat01: best ask size often ≤0.05 so denominator "
            "is artificial. THR=0.55 filters ask=0 (non-aligned / empty) vs ask>0; it does not rank LIVE entries."
        ),
    }

    # ========== 2 Liquidity Response ==========
    liq_keys = [
        "ask_net_deplete", "ask_deplete_ratio", "ask_cancel", "ask_refill",
        "bid_cancel", "bid_refill", "imb", "micro_dev_bp", "past60", "d60",
    ]
    # y = exec-adj edge (primary) and hit2
    liq_lifts_exec = []
    liq_lifts_hit = []
    for k in liq_keys:
        # for exec use y_exec60 as y
        erows = [{**r, "y": r["y_exec60"]} for r in pass_rows if r["y_exec60"] is not None]
        hrows = [{**r, "y": r["y_hit"]} for r in pass_rows]
        le = split_lift(erows, k, "y")
        lh = split_lift(hrows, k, "y")
        if le:
            liq_lifts_exec.append(le)
        if lh:
            liq_lifts_hit.append(lh)
    liq_lifts_exec.sort(key=lambda d: abs(d["lift"]), reverse=True)
    liq_lifts_hit.sort(key=lambda d: abs(d["lift"]), reverse=True)

    # Quintiles on ask_deplete_ratio for exec edge
    def quintile_table(key, ykey="y_exec60"):
        sub = [r for r in pass_rows if r.get(key) is not None and r.get(ykey) is not None]
        if len(sub) < 50:
            return []
        ordered = sorted(sub, key=lambda r: r[key])
        n = len(ordered)
        out = []
        for i in range(5):
            a = int(i * n / 5)
            b = int((i + 1) * n / 5)
            bucket = ordered[a:b]
            out.append({
                "q": i + 1,
                "lo": bucket[0][key] if bucket else None,
                "hi": bucket[-1][key] if bucket else None,
                "n": len(bucket),
                "exec60": mean([r[ykey] for r in bucket]),
                "hit2": mean([r["y_hit"] for r in bucket]),
            })
        return out

    t2 = {
        "hypothesis": "TAKER量(d60)より ASK depletion / refill / cancel / imbalance / micro / price response がENTRY情報を持つ",
        "lifts_exec60_pass": liq_lifts_exec,
        "lifts_hit2_pass": liq_lifts_hit,
        "ask_deplete_ratio_quintiles": quintile_table("ask_deplete_ratio"),
        "micro_dev_bp_quintiles": quintile_table("micro_dev_bp"),
        "imb_quintiles": quintile_table("imb"),
        "past60_quintiles": quintile_table("past60"),
        "d60_quintiles": quintile_table("d60"),
        "verdict": None,
    }
    # verdict: compare |lift| of d60 vs top liquidity metric
    d60_lift = next((x["lift"] for x in liq_lifts_exec if x["metric"] == "d60"), 0)
    top = liq_lifts_exec[0] if liq_lifts_exec else None
    t2["verdict"] = {
        "top_exec_signal": top,
        "d60_lift": d60_lift,
        "liquidity_beats_taker": bool(top and abs(top["lift"]) > abs(d60_lift) + 0.05),
    }

    # ========== 3 Down regime (no SELL; forbid LONG) ==========
    # Define down regimes by past returns
    regime_defs = [
        ("past60<=-2", lambda r: r["past60"] <= -2),
        ("past60<=-5", lambda r: r["past60"] <= -5),
        ("past180<=-5", lambda r: r["past180"] <= -5),
        ("past180<=-10", lambda r: r["past180"] <= -10),
        ("past60<0 & past180<0", lambda r: r["past60"] < 0 and r["past180"] < 0),
        ("micro_dev_bp<=-1", lambda r: r["micro_dev_bp"] <= -1),
        ("imb<=-0.2", lambda r: r["imb"] <= -0.2),
        ("ask_deplete_ratio>=0.6", lambda r: r["ask_deplete_ratio"] >= 0.6),
        ("down60 & ask_deplete>=0.55", lambda r: r["past60"] <= -2 and r["ask_deplete_ratio"] >= 0.55),
        ("down60 & imb<=-0.15", lambda r: r["past60"] <= -2 and r["imb"] <= -0.15),
    ]
    # Baseline: all pass
    base_exec = mean([r["y_exec60"] for r in pass_rows if r["y_exec60"] is not None])
    base_hit = mean([r["y_hit"] for r in pass_rows])
    regimes = []
    for name, pred in regime_defs:
        in_reg = [r for r in pass_rows if pred(r)]
        out_reg = [r for r in pass_rows if not pred(r)]
        regimes.append({
            "regime": name,
            "n_in": len(in_reg),
            "frac_of_pass": len(in_reg) / len(pass_rows) if pass_rows else None,
            "exec60_in": mean([r["y_exec60"] for r in in_reg if r["y_exec60"] is not None]),
            "exec60_out": mean([r["y_exec60"] for r in out_reg if r["y_exec60"] is not None]),
            "hit_in": mean([r["y_hit"] for r in in_reg]),
            "hit_out": mean([r["y_hit"] for r in out_reg]),
            "delta_exec_vs_base": (mean([r["y_exec60"] for r in in_reg if r["y_exec60"] is not None]) or 0) - (base_exec or 0),
        })
    regimes.sort(key=lambda d: (d["exec60_in"] is None, d["exec60_in"] if d["exec60_in"] is not None else 0))

    # Forbid = materially WORSE than baseline exec (more negative), n>=40
    worse = [
        r for r in regimes
        if r["n_in"] >= 40 and r["exec60_in"] is not None and r["delta_exec_vs_base"] is not None
        and r["delta_exec_vs_base"] <= -0.15
    ]
    worse.sort(key=lambda d: d["delta_exec_vs_base"])
    better = [
        r for r in regimes
        if r["n_in"] >= 40 and r["delta_exec_vs_base"] is not None and r["delta_exec_vs_base"] >= 0.3
    ]
    better.sort(key=lambda d: -d["delta_exec_vs_base"])
    t3 = {
        "baseline_pass_exec60": base_exec,
        "baseline_pass_hit2": base_hit,
        "regimes": regimes,
        "forbid_long_candidates": worse[:5],
        "unexpected_long_ok_in_down": better[:5],
        "note": (
            "SELL not built. Price-down alone is NOT a LONG-forbid (often better exec via bounce). "
            "Forbid zones are liquidity-toxic / relative underperformers vs baseline."
        ),
        "verdict": {
            "price_down_is_not_forbid": bool(better),
            "best_down_bounce": better[0] if better else None,
            "forbid": worse[0] if worse else {
                "message": "No n>=40 regime worse than baseline by ≥0.15bp exec; check small-n ask_deplete>=0.6"
            },
        },
    }

    # ========== 4 Persistence / Acceleration / Reversal ==========
    flow_metrics = ["persist", "accel", "reversal", "flow_turn", "d10", "d60", "d180", "past60"]
    flow_lifts = []
    for k in flow_metrics:
        erows = [{**r, "y": r["y_exec60"]} for r in pass_rows if r["y_exec60"] is not None]
        s = split_lift(erows, k, "y")
        if s:
            flow_lifts.append(s)
    flow_lifts.sort(key=lambda d: abs(d["lift"]), reverse=True)

    # Interaction: high accel + not down60
    def gate_stats(name, pred):
        sub = [r for r in pass_rows if pred(r) and r["y_exec60"] is not None]
        return {"gate": name, "n": len(sub), "exec60": mean([r["y_exec60"] for r in sub]), "hit2": mean([r["y_hit"] for r in sub])}

    med_accel = pct([r["accel"] for r in pass_rows], 50) or 0
    med_persist = pct([r["persist"] for r in pass_rows], 50) or 0
    med_rev = pct([r["reversal"] for r in pass_rows], 50) or 0
    t4 = {
        "lifts_exec60": flow_lifts,
        "gates": [
            gate_stats("accel>=med", lambda r: r["accel"] >= med_accel),
            gate_stats("persist>=med", lambda r: r["persist"] >= med_persist),
            gate_stats("reversal>=med (recent>bg)", lambda r: r["reversal"] >= med_rev),
            gate_stats("accel>=med & past60>=-1", lambda r: r["accel"] >= med_accel and r["past60"] >= -1),
            gate_stats("persist>=med & past60>=-1", lambda r: r["persist"] >= med_persist and r["past60"] >= -1),
            gate_stats("accel>=med & ask_deplete_ratio<=0.5", lambda r: r["accel"] >= med_accel and r["ask_deplete_ratio"] <= 0.5),
        ],
        "verdict": {
            "persist_supported": next((x["lift"] for x in flow_lifts if x["metric"] == "persist"), 0) > 0.1,
            "accel_supported": next((x["lift"] for x in flow_lifts if x["metric"] == "accel"), 0) > 0.1,
            "strongest": flow_lifts[0] if flow_lifts else None,
        },
    }

    # ========== 5 P2 audit ==========
    # Build chronological series of (score, hit2) for pass-like points
    series = []
    for r in rows:
        if r["ask"] < THR or r["y_hit"] is None:
            continue
        series.append({"ts": r.get("timestamp") or "", "x": r["ask"], "y": r["y_hit"], "p2_live": r["p2"], "exec60": r["y_exec60"]})
    series.sort(key=lambda z: z["ts"])

    def calib_table(pred_fn, data):
        bins = [(0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.01)]
        out = []
        for lo, hi in bins:
            ys = []
            for d in data:
                p = pred_fn(d)
                if p is None or p < lo or p >= hi:
                    continue
                ys.append(d["y"])
            out.append({"band": f"{lo:.2f}-{hi:.2f}", "n": len(ys), "pred_mid": (lo + hi) / 2, "actual": mean(ys)})
        return out

    # In-sample isotonic (leaky, like live expanding window without purge)
    if len(series) >= 80:
        steps_insample = isotonic_fit([d["x"] for d in series], [d["y"] for d in series])
    else:
        steps_insample = []

    # Walk-forward purged: train on past, gap embargo 24 bars (~4 min), test next block
    wf_preds = []
    block = 80
    embargo = 24
    for start in range(0, max(0, len(series) - block), block):
        test = series[start:start + block]
        train_end = start - embargo
        if train_end < 40:
            continue
        train = series[:train_end]
        steps = isotonic_fit([d["x"] for d in train], [d["y"] for d in train])
        for d in test:
            wf_preds.append({**d, "p2_wf": isotonic_predict(steps, d["x"])})

    # Expanding leaky (refit on all past including recent — closer to live)
    leak_preds = []
    for i, d in enumerate(series):
        if i < 40:
            continue
        steps = isotonic_fit([z["x"] for z in series[:i]], [z["y"] for z in series[:i]])
        leak_preds.append({**d, "p2_leak": isotonic_predict(steps, d["x"])})

    def brier(data, key):
        xs = [(float(d[key]) - float(d["y"])) ** 2 for d in data if d.get(key) is not None]
        return mean(xs)

    t5 = {
        "isotonic_live_spec": {
            "label": "+2bp path before -2bp SL within ≤24 bars (~240s)",
            "fit_gate": "max(ask,bid)>=THR, even bars, >=40 pts",
            "refit": "every 12 bars expanding",
            "leakage": [
                "no purge/embargo between train and decision bar",
                "same-session regime leakage",
                "pathwise high/low label optimistic vs mid-only fill",
            ],
        },
        "n_series": len(series),
        "calibration_shadow_recorded_p2": calib_table(lambda d: d["p2_live"], series),
        "calibration_insample_iso": calib_table(lambda d: isotonic_predict(steps_insample, d["x"]), series) if steps_insample else [],
        "calibration_walkforward_purged": calib_table(lambda d: d.get("p2_wf"), wf_preds) if wf_preds else [],
        "calibration_expanding_leaky": calib_table(lambda d: d.get("p2_leak"), leak_preds) if leak_preds else [],
        "brier": {
            "recorded_p2": brier(series, "p2_live"),
            "walkforward_purged": brier(wf_preds, "p2_wf") if wf_preds else None,
            "expanding_leaky": brier(leak_preds, "p2_leak") if leak_preds else None,
            "raw_score_as_prob": mean([(d["x"] - d["y"]) ** 2 for d in series]),
        },
        "ablation_exec60": {
            "score_alone": mean([r["y_exec60"] for r in pass_rows if r["y_exec60"] is not None]),
            "both_p2ge50": mean([r["y_exec60"] for r in pass_rows if r["p2"] >= P2_MIN and r["y_exec60"] is not None]),
            "p2_ge_070": mean([r["y_exec60"] for r in pass_rows if r["p2"] >= 0.70 and r["y_exec60"] is not None]),
            "n_p2_ge_070": sum(1 for r in pass_rows if r["p2"] >= 0.70),
        },
        "p2_delete": False,
        "verdict": "Audit only; do not delete P2. Compare Brier leaky vs purged — if leaky ≪ purged, live iso overfits temporally.",
    }

    # ========== 6 Why 10s — cadence study ==========
    # Observations are ~10s bars. Compare decision cadence 10/20/30s by taking every k-th pass candidate.
    # For 5s/15s: cannot native-reconstruct; report as data-limited + proxy via horizon sensitivity.
    def cadence_eval(step_bars: int, label: str):
        # take every step_bars-th labeled row in time order (all obs, not only pass)
        ordered = sorted(all_labeled, key=lambda r: r.get("timestamp") or "")
        picked = ordered[::step_bars]
        # entry when ask>=THR at decision bar
        ents = [r for r in picked if r["pass"]]
        return {
            "cadence": label,
            "step_bars": step_bars,
            "decisions": len(picked),
            "entries": len(ents),
            "entry_rate": len(ents) / len(picked) if picked else None,
            "hit2": mean([r["y_hit"] for r in ents]),
            "mid60": mean([r["y_mid60"] for r in ents if r["y_mid60"] is not None]),
            "exec60": mean([r["y_exec60"] for r in ents if r["y_exec60"] is not None]),
            "exec30": mean([r["y_exec30"] for r in ents if r["y_exec30"] is not None]),
            "sum_exec60": sum(r["y_exec60"] for r in ents if r["y_exec60"] is not None),
        }

    cadence = [
        cadence_eval(1, "10s (native)"),
        cadence_eval(2, "20s (every 2nd 10s bar)"),
        cadence_eval(3, "30s (every 3rd 10s bar)"),
    ]
    # Horizon sensitivity as partial evidence for shorter bars (same entries, different label horizon)
    horiz = []
    for h in (10, 20, 30, 60, 120, 180):
        mids = []
        execs = []
        for r in pass_rows:
            out = outcomes.get(r["observation_id"])
            mr = fut_ret(out, h)
            if mr is None:
                continue
            mids.append(mr)
            execs.append(mr - COST_BP_LIVE_RT)
        horiz.append({"horizon_s": h, "n": len(mids), "mid_mean": mean(mids), "exec_adj_mean": mean(execs)})

    t6 = {
        "data_limit": (
            "Shadow observations are 10s bars only. Native 5s/15s bars cannot be reconstructed without tick tape. "
            "Compare decision cadence 10/20/30s on the same series + same wall-clock futures labels + same cost haircut. "
            "5s/15s marked NOT_PROVEN pending finer tape."
        ),
        "cadence_comparison": cadence,
        "horizon_curve_on_10s_entries": horiz,
        "five_fifteen_status": {
            "5s": "NOT_PROVEN — no native 5s bars in archive",
            "15s": "NOT_PROVEN — 15 not multiple of stored 10s grid without ticks",
            "10s": "native",
            "30s": "tested via 3× decimation",
        },
        "verdict": None,
    }
    # Prefer cadence with best exec60 and decent n
    ranked = sorted([c for c in cadence if c["entries"] >= 30], key=lambda c: (c["exec60"] is None, -(c["exec60"] or -999)))
    t6["verdict"] = {
        "best_cadence_by_exec60": ranked[0] if ranked else None,
        "native_10s": cadence[0],
        "10s_still_justified": bool(ranked and ranked[0]["cadence"].startswith("10s")),
    }

    # ========== 7 Execution-adjusted α ==========
    # Paper vs exec for score bands and top alternative gates
    def gate_edge(name, pred):
        sub = [r for r in rows if pred(r) and r["y_mid60"] is not None]
        return {
            "gate": name,
            "n": len(sub),
            "paper_mid60": mean([r["y_mid60"] for r in sub]),
            "exec60": mean([r["y_exec60"] for r in sub if r["y_exec60"] is not None]),
            "hit2": mean([r["y_hit"] for r in sub if r["y_hit"] is not None]),
            "frac_exec_pos": mean([1.0 if (r["y_exec60"] or 0) > 0 else 0.0 for r in sub if r["y_exec60"] is not None]),
        }

    gates7 = [
        gate_edge("THR only (current)", lambda r: r["pass"]),
        gate_edge("THR + p2>=0.5", lambda r: r["pass"] and r["p2"] >= 0.5),
        gate_edge("THR + past60>=-2", lambda r: r["pass"] and r["past60"] >= -2),
        gate_edge("THR + past60>=-2 + ask_deplete_ratio<=0.55", lambda r: r["pass"] and r["past60"] >= -2 and r["ask_deplete_ratio"] <= 0.55),
        gate_edge("THR + imb>=-0.1", lambda r: r["pass"] and r["imb"] >= -0.1),
        gate_edge("THR + micro_dev_bp>=0", lambda r: r["pass"] and r["micro_dev_bp"] >= 0),
        gate_edge("THR + accel>=med", lambda r: r["pass"] and r["accel"] >= med_accel),
        gate_edge("ask>=0.85", lambda r: r["ask"] >= 0.85),
        gate_edge("ask>=0.85 + past60>=-2 + deplete<=0.55", lambda r: r["ask"] >= 0.85 and r["past60"] >= -2 and r["ask_deplete_ratio"] <= 0.55),
    ]
    # LIVE stack reminder
    live_paper = []
    live_exec = []
    for t in live:
        mid_e = float(t["signal_mid_entry"])
        mid_x = float(t["signal_mid_exit"])
        sz = float(t["size"])
        paper = (mid_x - mid_e) * sz
        gross = (float(t["real_exit"]) - float(t["real_entry"])) * sz
        live_paper.append(paper)
        live_exec.append(gross)

    t7 = {
        "cost_model": {
            "live_rt_slip_bp": COST_BP_LIVE_RT,
            "shadow_estimated_cost_bp": COST_BP_EST,
            "rule": "exec_adj = future_mid_return_bp - LIVE_RT_slip_bp; do not rank gates on mid alone",
        },
        "gates_ranked_by_exec60": sorted(gates7, key=lambda g: (g["exec60"] is None, -(g["exec60"] or -999))),
        "live_confirmation": {
            "n": len(live),
            "paper_sum_jpy": round(sum(live_paper), 3),
            "fill_gross_sum_jpy": round(sum(live_exec), 3),
            "note": "LIVE proved paper edge ≠ economic edge under MARKET",
        },
        "verdict": "Entry candidates must clear exec-adjusted hurdle; mid-only hit2 overstates α.",
    }

    report = {
        "title": "TF2BP Phase-1 ENTRY α再構築",
        "constraints": [
            "No new EXIT fit",
            "No P2 deletion",
            "No SELL build",
            "Do not change 10s — only test superiority",
            "Execution-adjusted evaluation required",
        ],
        "sources": {
            "shadow_obs": len(obs),
            "shadow_outcomes": len(outcomes),
            "pass_labeled": len(pass_rows),
            "live_trades": len(live),
        },
        "1_score_saturation": t1,
        "2_liquidity_response": t2,
        "3_down_regime": t3,
        "4_persist_accel_reversal": t4,
        "5_p2_audit": t5,
        "6_why_10s": t6,
        "7_execution_adjusted_alpha": t7,
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    print(json.dumps({"wrote": str(OUT), "pass_labeled": len(pass_rows)}, ensure_ascii=False))
    # compact
    print("T1", t1["verdict"][:120])
    print("T2 top", t2["verdict"])
    print("T3 forbid", t3["forbid_long_candidates"][:2])
    print("T4", t4["verdict"])
    print("T5 brier", t5["brier"])
    print("T6", t6["verdict"])
    print("T7 top gates", t7["gates_ranked_by_exec60"][:3])


if __name__ == "__main__":
    main()
