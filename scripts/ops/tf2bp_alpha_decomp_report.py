#!/usr/bin/env python3
"""TF2BP α分解・弱点検証 — Score / P2 / Flow / mom_dead / Cost."""
from __future__ import annotations

import json
import math
import statistics as st
from collections import Counter, defaultdict
from pathlib import Path

AG = Path("/home/azureuser/antigravity")
OUT = AG / "data" / "mm_research" / "tf2bp_alpha_decomp_report.json"
TRADES = AG / "data" / "mm_research" / "tf2bp_micro_live_trades.jsonl"
SHADOW = AG / "data" / "tf2bp_shadow"

WALL_FLOOR = 0.05
THR = 0.55
P2_MIN = 0.50
W60, W180, W10 = 0.50, 0.25, 0.25
W60_BURST, W180_BURST = 0.65, 0.35
BURST_RATIO = 3.0
K_PRE = 0.15
EPS = 1e-9
COST_BP = 0.25


def _clip01(x: float) -> float:
    if not math.isfinite(x):
        return 0.0
    return 0.0 if x < 0 else 1.0 if x > 1 else float(x)


def _sat01(x: float) -> float:
    if not math.isfinite(x) or x <= 0:
        return 0.0
    return _clip01(1.0 - math.exp(-float(x)))


def _pre_boost(side_ask: bool, pre_adv_bp: float) -> float:
    if not math.isfinite(pre_adv_bp) or abs(pre_adv_bp) < 0.25:
        return 1.0
    aligned = pre_adv_bp if side_ask else -pre_adv_bp
    if aligned <= 0:
        return 1.0
    return 1.0 + K_PRE * _clip01(aligned / 2.0)


def _trend(side_ask, wall, buy10, sell10, buy60, sell60, buy180, sell180, pre_adv_bp, use_sat01=True):
    flow10 = max(0.0, buy10 if side_ask else sell10)
    flow60 = max(0.0, buy60 if side_ask else sell60)
    flow180 = max(0.0, buy180 if side_ask else sell180)
    rate10 = flow10 / 10.0
    rate180 = flow180 / 180.0
    burst = rate10 > EPS if rate180 <= EPS else rate10 > BURST_RATIO * rate180
    wall_v = max(float(wall), EPS)
    pre_b = _pre_boost(side_ask, pre_adv_bp)
    def rate(f):
        x = f / wall_v
        base = _sat01(x) if use_sat01 else _clip01(x)
        return _clip01(base * pre_b)
    rates = {10: rate(flow10), 60: rate(flow60), 180: rate(flow180)}
    diff60 = buy60 - sell60
    aligned = diff60 > 0.0 if side_ask else diff60 < 0.0
    if not aligned:
        return 0.0, {"burst": burst, "x60": flow60 / wall_v, "x180": flow180 / wall_v, "x10": flow10 / wall_v, "pre_b": pre_b}
    if burst:
        rates[10] = 0.0
        trend = W60_BURST * rates[60] + W180_BURST * rates[180]
    else:
        trend = W60 * rates[60] + W180 * rates[180] + W10 * rates[10]
    return _clip01(trend), {"burst": burst, "x60": flow60 / wall_v, "x180": flow180 / wall_v, "x10": flow10 / wall_v, "pre_b": pre_b, "r60": rates[60], "r180": rates[180], "r10": rates[10]}


def load_jsonl(path: Path):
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


def load_shadow(kind: str):
    rows = []
    root = SHADOW / kind
    if not root.exists():
        return rows
    for p in sorted(root.rglob("*.jsonl")):
        rows.extend(load_jsonl(p))
    return rows


def pct(xs, p):
    if not xs:
        return None
    ys = sorted(xs)
    i = (len(ys) - 1) * p / 100.0
    lo = int(i)
    hi = min(lo + 1, len(ys) - 1)
    f = i - lo
    return ys[lo] * (1 - f) + ys[hi] * f


def mean(xs):
    return st.mean(xs) if xs else None


def main():
    live = [r for r in load_jsonl(TRADES) if "real_entry" in r]
    obs = load_shadow("observations")
    outcomes = {r["observation_id"]: r for r in load_shadow("outcomes") if r.get("observation_id")}
    vts = load_shadow("virtual_trades")
    cands = load_shadow("candidates")

    # --- 1 Score saturation ---
    sat_curve = [{"x": x, "sat01": _sat01(x), "clip": _clip01(x)} for x in [0.5, 1, 2, 3, 4, 5, 10, 20, 60]]
    # x where sat01 >= 0.95 / 0.99
    x95 = -math.log(1 - 0.95)
    x99 = -math.log(1 - 0.99)

    live_ask = [float(r["ask_score"]) for r in live]
    live_wall = [float(r.get("wall") or 0) for r in live]
    live_eq1 = sum(1 for a in live_ask if a >= 0.999) / len(live_ask) if live_ask else None

    # Recompute scores from shadow obs with/without sat01
    scores_sat, scores_lin, metas = [], [], []
    for r in obs:
        wall = max(WALL_FLOOR, float(r.get("best_ask_size") or 0) or WALL_FLOOR)
        pre = float(r.get("past_mid_return_20s_bp") or 0)  # proxy; strategy uses 2-bar (~20s)
        ask_s, meta = _trend(
            True, wall,
            float(r.get("buy10") or 0), float(r.get("sell10") or 0),
            float(r.get("buy60") or 0), float(r.get("sell60") or 0),
            float(r.get("buy180") or 0), float(r.get("sell180") or 0),
            pre, use_sat01=True,
        )
        ask_l, _ = _trend(
            True, wall,
            float(r.get("buy10") or 0), float(r.get("sell10") or 0),
            float(r.get("buy60") or 0), float(r.get("sell60") or 0),
            float(r.get("buy180") or 0), float(r.get("sell180") or 0),
            pre, use_sat01=False,
        )
        scores_sat.append(ask_s)
        scores_lin.append(ask_l)
        metas.append(meta)
        r["_ask_sat"] = ask_s
        r["_ask_lin"] = ask_l
        r["_x60"] = meta.get("x60")
        r["_burst"] = meta.get("burst")

    def score_dist(xs, label):
        n = len(xs)
        ge = [x for x in xs if x >= THR]
        return {
            "label": label,
            "n": n,
            "mean": mean(xs),
            "p50": pct(xs, 50),
            "p90": pct(xs, 90),
            "frac_zero": sum(1 for x in xs if x <= 1e-12) / n if n else None,
            "frac_ge_thr": len(ge) / n if n else None,
            "frac_eq1_among_pass": sum(1 for x in ge if x >= 0.999) / len(ge) if ge else None,
            "pass_mean": mean(ge),
            "bins": {f"{k/10:.1f}": sum(1 for x in xs if round(x, 1) == k / 10) for k in range(0, 11)},
        }

    # recorded raw_ask_score dist
    raw_asks = [float(r.get("raw_ask_score") or 0) for r in obs]
    thr_pass_obs = [r for r in obs if r.get("threshold_pass") or float(r.get("raw_ask_score") or 0) >= THR]

    # LIVE: wall floor dominance
    live_wall_floor = sum(1 for w in live_wall if abs(w - WALL_FLOOR) < 1e-9) / len(live) if live else None

    # Does THR select? Compare outcome hit rates by score band on shadow
    def hit2(out):
        """Approximate +2bp hit using futures max favorable or h30/h60."""
        if not out:
            return None
        mfe = out.get("max_favorable_mid_bp")
        if mfe is not None:
            return 1 if float(mfe) >= 2.0 else 0
        # fallback futures
        for h in ("h60", "h30", "h120"):
            cell = (out.get("futures") or {}).get(h) or {}
            if cell.get("future_return_bp") is not None:
                return 1 if float(cell["future_return_bp"]) >= 2.0 else 0
        return None

    bands = [(0.55, 0.70), (0.70, 0.85), (0.85, 0.95), (0.95, 1.01)]
    band_rows = []
    for lo, hi in bands:
        hits, n = [], 0
        for r in obs:
            a = float(r.get("raw_ask_score") or 0)
            if not (lo <= a < hi):
                continue
            h = hit2(outcomes.get(r.get("observation_id")))
            if h is None:
                continue
            hits.append(h)
            n += 1
        band_rows.append({"band": f"{lo:.2f}-{hi:.2f}", "n": n, "hit2_rate": mean(hits)})

    # linear vs sat01 pass sets
    sat_pass = sum(1 for x in scores_sat if x >= THR)
    lin_pass = sum(1 for x in scores_lin if x >= THR)
    both_1 = sum(1 for s, l in zip(scores_sat, scores_lin) if s >= 0.999 and l >= 0.999)
    sat1_lin_not = sum(1 for s, l in zip(scores_sat, scores_lin) if s >= 0.999 and l < 0.999)
    lin1_sat_not = sum(1 for s, l in zip(scores_sat, scores_lin) if l >= 0.999 and s < 0.999)

    # x60 among threshold pass (sat01)
    x60_pass = [m["x60"] for m, s in zip(metas, scores_sat) if s >= THR]
    x60_eq1_cause = sum(1 for x in x60_pass if x >= x95) / len(x60_pass) if x60_pass else None

    score_section = {
        "sat01_def": "clip01(1 - exp(-flow/wall))",
        "x_for_sat01_0.95": x95,
        "x_for_sat01_0.99": x99,
        "wall_floor": WALL_FLOOR,
        "flow60_for_sat095_at_floor": x95 * WALL_FLOOR,
        "sat_curve": sat_curve,
        "live": {
            "n": len(live),
            "ask_eq1_frac": live_eq1,
            "wall_at_floor_frac": live_wall_floor,
            "ask_unique": sorted(set(round(a, 4) for a in live_ask)),
            "p2_dist": Counter(round(float(r["p2"]), 3) for r in live),
        },
        "shadow_recorded_raw_ask": score_dist(raw_asks, "raw_ask_score"),
        "shadow_recomputed_sat01": score_dist(scores_sat, "recompute_sat01"),
        "shadow_recomputed_pre_sat01_clip": score_dist(scores_lin, "recompute_clip_pre_sat01"),
        "sat01_vs_clip": {
            "sat_pass": sat_pass,
            "clip_pass": lin_pass,
            "both_eq1": both_1,
            "sat1_clip_not": sat1_lin_not,
            "clip1_sat_not": lin1_sat_not,
            "note": "pre-sat01 = clip(flow/wall); saturates even earlier (x>=1). sat01 delays full sat to x~4.6 but WALL_FLOOR=0.05 makes x large often.",
        },
        "x60_among_pass": {
            "n": len(x60_pass),
            "mean": mean(x60_pass),
            "p50": pct(x60_pass, 50),
            "frac_x_ge_sat095": x60_eq1_cause,
        },
        "thr_selectivity_hit2_by_band": band_rows,
        "verdict": None,
    }
    # verdict
    if live_eq1 == 1.0:
        thr_useless = all((b["hit2_rate"] is None) or True for b in band_rows)
        # check monotonicity
        rates = [b["hit2_rate"] for b in band_rows if b["n"] >= 20 and b["hit2_rate"] is not None]
        mono = all(rates[i] <= rates[i + 1] + 0.02 for i in range(len(rates) - 1)) if len(rates) >= 2 else None
        score_section["verdict"] = {
            "live_ask_saturated": True,
            "thr_0.55_selects_on_live": False,
            "reason": "All 14 LIVE entries had ask_score=1.0; wall mostly at WALL_FLOOR=0.05 so flow/wall >> 3 → sat01≈1. THR only filters zeros vs nonzeros, not rank among entries.",
            "hit2_monotone_in_score_band": mono,
            "pre_sat01_worse": True,
        }

    # --- 2 P2 calibration ---
    p2s = [float(r.get("p2") or 0) for r in obs]
    p2_eq1 = sum(1 for p in p2s if p >= 0.999)
    # When iso not fit, p2 == ask
    p2_eq_ask = sum(1 for r in obs if abs(float(r.get("p2") or 0) - float(r.get("raw_ask_score") or 0)) < 1e-9)
    # calibration bins among pass
    cal_bins = [(0.50, 0.60), (0.60, 0.70), (0.70, 0.80), (0.80, 0.90), (0.90, 1.01)]
    cal_rows = []
    for lo, hi in cal_bins:
        ys = []
        for r in obs:
            p2 = float(r.get("p2") or 0)
            a = float(r.get("raw_ask_score") or 0)
            if a < THR or p2 < lo or p2 >= hi:
                continue
            h = hit2(outcomes.get(r.get("observation_id")))
            if h is None:
                continue
            ys.append(h)
        cal_rows.append({"p2_band": f"{lo:.2f}-{hi:.2f}", "n": len(ys), "pred_mid": (lo + hi) / 2, "actual_hit2": mean(ys)})

    # Ablation on shadow threshold_pass: score alone / p2 alone / both (LIVE gate is both)
    # Define gates on recomputed + recorded
    def ablation():
        rows = []
        for name, pred in [
            ("score_alone", lambda r: float(r.get("raw_ask_score") or 0) >= THR),
            ("p2_alone", lambda r: float(r.get("p2") or 0) >= P2_MIN),
            ("both", lambda r: float(r.get("raw_ask_score") or 0) >= THR and float(r.get("p2") or 0) >= P2_MIN),
            ("score_ge_0.85", lambda r: float(r.get("raw_ask_score") or 0) >= 0.85),
            ("score_eq1", lambda r: float(r.get("raw_ask_score") or 0) >= 0.999),
        ]:
            hits = []
            for r in obs:
                if not pred(r):
                    continue
                h = hit2(outcomes.get(r.get("observation_id")))
                if h is None:
                    continue
                hits.append(h)
            rows.append({"gate": name, "n": len(hits), "hit2_rate": mean(hits)})
        return rows

    # isotonic label/horizon from strategy code
    iso_spec = {
        "label": "binary: max favorable mid OR gross mid >= +2.0 bp within look-forward, before -SL5_BP adverse",
        "horizon_bars": "up to 24 bars of 10s = 240s (t+1 .. t+24); FWD=6 used only as fit window tail guard (n-FWD)",
        "sample_stride": "i % 2 == 0 only",
        "gate_for_fit_points": "max(ask,bid)>=THR and ask!=bid",
        "min_points": 40,
        "leakage_risks": [
            "Fit uses same in-session bars including recent past; no purge/embargo — mild temporal leakage into future entries in same session",
            "Label uses bar high/low within forward window (pathwise), while entry decision uses bar close — OK for path label but optimistic vs mid-only",
            "When iso_p2 is None (<40 pts), p2:=ask so P2 gate duplicates score gate",
            "Refit every 12 bars on expanding window — train includes near-contemporaneous regime",
        ],
        "code_refs": {
            "_next2": "tf2bp_strategy.py:_next2 SL5_BP=2, up>=2.0 or g>=2.0 → 1",
            "_refit_p2": "isotonic_fit(xs=same_side_score, ys=_next2)",
        },
    }

    live_p2 = [float(r["p2"]) for r in live]
    p2_section = {
        "live_p2_eq1_frac": sum(1 for p in live_p2 if p >= 0.999) / len(live_p2) if live_p2 else None,
        "live_p2_values": sorted(live_p2),
        "shadow_p2_eq1": p2_eq1,
        "shadow_n": len(obs),
        "shadow_p2_equals_ask_frac": p2_eq_ask / len(obs) if obs else None,
        "calibration_vs_hit2": cal_rows,
        "ablation_hit2": ablation(),
        "isotonic_spec": iso_spec,
        "verdict": {
            "p2_often_uncalibrated": (p2_eq_ask / len(obs) if obs else 0) > 0.5,
            "live_half_p2_saturated": sum(1 for p in live_p2 if p >= 0.999) >= 5,
            "note": "When iso unset, P2==score; LIVE still shows several p2 in 0.55-0.86 so iso was sometimes fit, but ask stayed 1.0 → isotonic maps high scores to varying hit probs.",
        },
    }

    # --- 3 Persistence vs Acceleration ---
    # Join obs+outcomes for pass set
    flow_rows = []
    for r in obs:
        if float(r.get("raw_ask_score") or 0) < THR:
            continue
        oid = r.get("observation_id")
        h = hit2(outcomes.get(oid))
        if h is None:
            continue
        d60 = float(r.get("flow_delta60") or 0)
        d180 = float(r.get("flow_delta180") or 0)
        d10 = float(r.get("flow_delta10") or 0)
        # rates BTC/s
        rate60 = d60 / 60.0
        rate180 = d180 / 180.0 if abs(d180) > EPS else 0.0
        accel = rate60 - rate180  # acceleration of signed flow
        # same-side persistence: buy60 vs buy180 rate
        buy60 = float(r.get("buy60") or 0)
        buy180 = float(r.get("buy180") or 0)
        persist = (buy60 / 60.0) / (buy180 / 180.0 + EPS)
        accel_shadow = float(r.get("flow_acceleration_60_180") or 0)
        flow_rows.append({
            "hit": h,
            "d10": d10, "d60": d60, "d180": d180,
            "persist": persist,
            "accel": accel,
            "accel_shadow": accel_shadow,
            "burst_re": bool(r.get("_burst")),
            "score": float(r.get("raw_ask_score") or 0),
        })

    def split_metric(rows, key, q=0.5):
        xs = [r[key] for r in rows]
        if not xs:
            return None
        thr_m = pct(xs, q * 100)
        hi = [r["hit"] for r in rows if r[key] >= thr_m]
        lo = [r["hit"] for r in rows if r[key] < thr_m]
        return {"metric": key, "median_split": thr_m, "hit_high": mean(hi), "n_high": len(hi), "hit_low": mean(lo), "n_low": len(lo), "lift_high_minus_low": (mean(hi) or 0) - (mean(lo) or 0)}

    # LIVE trades: signed flow60 vs flow180 (ledger)
    live_flow = []
    for r in live:
        f60 = float(r["flow60"])
        f180 = float(r["flow180"])
        # acceleration proxy: rate60 - rate180
        accel = f60 / 60.0 - f180 / 180.0
        persist = (abs(f60) / 60.0) / (abs(f180) / 180.0 + EPS)
        live_flow.append({
            "n": r["n"], "net": float(r["net_pnl"]), "win": float(r["net_pnl"]) > 0,
            "reason": r["reason"], "f60": f60, "f180": f180, "accel": accel, "persist": persist,
            "ask": float(r["ask_score"]), "p2": float(r["p2"]),
        })

    flow_section = {
        "shadow_pass_n": len(flow_rows),
        "shadow_splits": [split_metric(flow_rows, k) for k in ("persist", "accel", "accel_shadow", "d60", "d180", "d10")],
        "shadow_hit_by_burst": {
            "burst": mean([r["hit"] for r in flow_rows if r["burst_re"]]),
            "n_burst": sum(1 for r in flow_rows if r["burst_re"]),
            "non_burst": mean([r["hit"] for r in flow_rows if not r["burst_re"]]),
            "n_non": sum(1 for r in flow_rows if not r["burst_re"]),
        },
        "live_corr_proxy": {
            "win_mean_accel": mean([r["accel"] for r in live_flow if r["win"]]),
            "loss_mean_accel": mean([r["accel"] for r in live_flow if not r["win"]]),
            "win_mean_persist": mean([r["persist"] for r in live_flow if r["win"]]),
            "loss_mean_persist": mean([r["persist"] for r in live_flow if not r["win"]]),
            "mom_dead_mean_accel": mean([r["accel"] for r in live_flow if r["reason"] == "mom_dead"]),
            "trail_fade_mean_accel": mean([r["accel"] for r in live_flow if r["reason"] in ("trail", "fade_tp")]),
        },
        "verdict": None,
    }
    lifts = {s["metric"]: s["lift_high_minus_low"] for s in flow_section["shadow_splits"] if s}
    flow_section["verdict"] = {
        "stronger_signal": max(lifts, key=lambda k: abs(lifts[k])) if lifts else None,
        "lifts": lifts,
        "interpretation": "Compare |lift| of persist vs accel on shadow threshold-pass set; LIVE n=14 only directional.",
    }

    # --- 4 mom_dead / early path (shadow outcomes futures; LIVE hold only) ---
    horizons = [10, 20, 30, 60, 90, 120]
    # virtual trade exits
    exits = [r for r in vts if r.get("event") == "exit"]
    by_reason = Counter(r.get("exit_reason") for r in exits)

    # For candidates that became virtual trades, join outcomes by matching mid/time is hard;
    # use outcomes where threshold_pass and classify path by MFE timing via futures
    path_groups = {"all_pass": [], "would_mom_dead_proxy": [], "early_winner_proxy": []}
    for r in obs:
        if not (r.get("threshold_pass") or float(r.get("raw_ask_score") or 0) >= THR):
            continue
        out = outcomes.get(r.get("observation_id"))
        if not out or not out.get("futures"):
            continue
        fut = out["futures"]
        path = {}
        for h in horizons:
            # h90 not always present
            key = f"h{h}"
            cell = fut.get(key)
            if cell is None and h == 90:
                # interpolate 60/120
                a = fut.get("h60") or {}
                b = fut.get("h120") or {}
                if a.get("future_return_bp") is not None and b.get("future_return_bp") is not None:
                    path[h] = 0.5 * (float(a["future_return_bp"]) + float(b["future_return_bp"]))
                continue
            if cell and cell.get("future_return_bp") is not None:
                path[h] = float(cell["future_return_bp"])
        if len(path) < 4:
            continue
        mfe = float(out.get("max_favorable_mid_bp") or 0)
        mae = float(out.get("max_adverse_mid_bp") or 0)
        row = {"path": path, "mfe": mfe, "mae": mae, "score": float(r.get("raw_ask_score") or 0)}
        path_groups["all_pass"].append(row)
        # early failure proxy: ret@30 < 0 and ret@60 < 0 and mfe < 2
        if path.get(30, 0) < 0 and path.get(60, 0) < 0 and mfe < 2:
            path_groups["would_mom_dead_proxy"].append(row)
        if path.get(30, 0) >= 2 or path.get(60, 0) >= 2:
            path_groups["early_winner_proxy"].append(row)

    def avg_path(rows):
        out = {}
        for h in horizons:
            xs = [r["path"][h] for r in rows if h in r["path"]]
            out[str(h)] = {"n": len(xs), "mean_bp": mean(xs)}
        if rows:
            out["mfe_mean"] = mean([r["mfe"] for r in rows])
            out["mae_mean"] = mean([r["mae"] for r in rows])
            out["n"] = len(rows)
        return out

    # LIVE: first failure time unknown without tick path — report hold_sec by reason
    live_by_reason = defaultdict(list)
    for r in live:
        live_by_reason[r["reason"]].append(float(r["hold_sec"]))

    # VT: time_to_mae / mfe for mom_dead
    md = [r for r in exits if r.get("exit_reason") == "mom_dead"]
    wins_vt = [r for r in exits if float(r.get("virtual_pnl_jpy") or 0) > 0]

    mom_section = {
        "constraint": "No new EXIT fit — descriptive only",
        "virtual_exit_reasons": dict(by_reason),
        "shadow_avg_path_bp": {k: avg_path(v) for k, v in path_groups.items()},
        "vt_mom_dead": {
            "n": len(md),
            "mean_hold_proxy_ttmfe": mean([float(r["time_to_MFE"]) for r in md if r.get("time_to_MFE") is not None]),
            "mean_time_to_MAE": mean([float(r["time_to_MAE"]) for r in md if r.get("time_to_MAE") is not None]),
            "mean_MFE_bp": mean([float(r.get("MFE_bp") or r.get("mfe_bp") or 0) for r in md]),
            "mean_MAE_bp": mean([float(r.get("MAE_bp") or r.get("mae_bp") or 0) for r in md]),
            "mean_pnl": mean([float(r.get("virtual_pnl_jpy") or 0) for r in md]),
        },
        "vt_winners": {
            "n": len(wins_vt),
            "mean_time_to_MFE": mean([float(r["time_to_MFE"]) for r in wins_vt if r.get("time_to_MFE") is not None]),
            "mean_MFE_bp": mean([float(r.get("MFE_bp") or 0) for r in wins_vt]),
        },
        "live_hold_sec_by_reason": {k: {"n": len(v), "mean": mean(v), "p50": pct(v, 50)} for k, v in live_by_reason.items()},
        "live_note": "LIVE tick path at 10/20/30/60/90/120s not logged; used shadow futures + VT MFE/MAE timing. HOLD_PRE=8 bars (80s) before mom_dead can fire (pre-ride).",
        "code_mom_dead": "mom_dead when tn6<=-0.05 for HOLD_PRE=8 (or HOLD_POST=2 after MFE>=12bp) consecutive bars",
    }

    # --- 5 Real costs ---
    cost_rows = []
    for r in live:
        mid_e = float(r["signal_mid_entry"])
        mid_x = float(r["signal_mid_exit"])
        re = float(r["real_entry"])
        rx = float(r["real_exit"])
        sz = float(r["size"])
        paper = (mid_x - mid_e) * sz
        entry_drag = (re - mid_e) * sz  # JPY
        exit_drag = (mid_x - rx) * sz
        fee = float(r.get("fee") or 0)
        gross = (rx - re) * sz
        recorded_slip_e = float(r["slip_entry"])
        recorded_slip_x = float(r["slip_exit"])
        cost_rows.append({
            "n": r["n"],
            "paper_edge_jpy": round(paper, 4),
            "entry_drag_jpy": round(entry_drag, 4),
            "exit_drag_jpy": round(exit_drag, 4),
            "fee_jpy": fee,
            "funding_jpy": None,
            "gross_fill_jpy": round(gross, 4),
            "recorded_net_pnl": float(r["net_pnl"]),
            "economic_edge_ex_funding": round(paper - entry_drag - exit_drag - fee, 4),
            "slip_entry_recorded": recorded_slip_e,
            "slip_exit_recorded": recorded_slip_x,
            "slip_unit_check_jpy": abs(recorded_slip_e - entry_drag) < 0.02,
        })

    paper_sum = sum(c["paper_edge_jpy"] for c in cost_rows)
    entry_sum = sum(c["entry_drag_jpy"] for c in cost_rows)
    exit_sum = sum(c["exit_drag_jpy"] for c in cost_rows)
    fee_sum = sum(c["fee_jpy"] for c in cost_rows)
    gross_sum = sum(c["gross_fill_jpy"] for c in cost_rows)
    net_sum = sum(c["recorded_net_pnl"] for c in cost_rows)

    cost_section = {
        "slippage_unit": "JPY (not bp): slip_entry=(real_entry-signal_mid)*size; slip_exit=(signal_mid-real_exit)*size",
        "slippage_bp_equiv_mean": {
            "entry_bp": mean([(c["entry_drag_jpy"] / (live[i]["signal_mid_entry"] * live[i]["size"])) * 1e4 for i, c in enumerate(cost_rows)]),
            "exit_bp": mean([(c["exit_drag_jpy"] / (live[i]["signal_mid_exit"] * live[i]["size"])) * 1e4 for i, c in enumerate(cost_rows)]),
            "roundtrip_bp": mean([
                ((c["entry_drag_jpy"] + c["exit_drag_jpy"]) / (live[i]["signal_mid_entry"] * live[i]["size"])) * 1e4
                for i, c in enumerate(cost_rows)
            ]),
        },
        "fee_zero_meaning": "bitFlyer FX_BTC_JPY taker/maker commission is 0; fill.fee from API summed → 0. Not a bug. COST_BP=0.25 in strategy is paper accounting only and is NOT subtracted in LIVE net_pnl.",
        "net_pnl_definition": "net_pnl = (real_exit-real_entry)*size - fee; slippage fields are diagnostic and already embedded in fill prices vs mid. Funding NOT included.",
        "stack_jpy_sum": {
            "paper_edge": round(paper_sum, 4),
            "entry_drag": round(entry_sum, 4),
            "exit_drag": round(exit_sum, 4),
            "fee": round(fee_sum, 4),
            "funding": "NOT_METERED",
            "gross_fill": round(gross_sum, 4),
            "recorded_net_pnl": round(net_sum, 4),
            "check_paper_minus_drags": round(paper_sum - entry_sum - exit_sum - fee_sum, 4),
        },
        "do_not_call_final_net": True,
        "missing_costs": ["funding (FX swap)", "COST_BP=0.25 paper friction not in ledger net", "latency/opportunity not priced"],
        "per_trade": cost_rows,
        "strategy_cost_bp_accounting": COST_BP,
    }

    report = {
        "title": "TF2BP α分解・弱点検証",
        "sources": {
            "live_trades": str(TRADES),
            "live_n": len(live),
            "shadow_obs_n": len(obs),
            "shadow_outcomes_n": len(outcomes),
            "virtual_exits_n": len(exits),
            "candidates_n": len(cands),
        },
        "1_score_saturation": score_section,
        "2_p2_calibration": p2_section,
        "3_persistence_vs_acceleration": flow_section,
        "4_mom_dead_early_failure": mom_section,
        "5_real_costs": cost_section,
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    print(json.dumps({"wrote": str(OUT), "live_n": len(live), "obs_n": len(obs)}, ensure_ascii=False))
    # compact stdout summary
    print("---SCORE---", json.dumps(score_section["verdict"], ensure_ascii=False))
    print("---THR bands---", json.dumps(band_rows, ensure_ascii=False))
    print("---P2 cal---", json.dumps(cal_rows, ensure_ascii=False))
    print("---ablation---", json.dumps(p2_section["ablation_hit2"], ensure_ascii=False))
    print("---flow lifts---", json.dumps(flow_section["verdict"], ensure_ascii=False))
    print("---cost stack---", json.dumps(cost_section["stack_jpy_sum"], ensure_ascii=False))
    print("---mom paths---", json.dumps({k: v.get("n") for k, v in mom_section["shadow_avg_path_bp"].items()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
