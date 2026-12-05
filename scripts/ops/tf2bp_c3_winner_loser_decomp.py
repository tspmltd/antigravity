#!/usr/bin/env python3
"""C3 internal winner/loser board-feature decomposition (no new gates)."""
from __future__ import annotations

import json
import math
import statistics as st
from pathlib import Path

AG = Path("/home/azureuser/antigravity")
LOCK = AG / "configs" / "tf2bp_entry_v2_shadow_lock.json"
OUT = AG / "data" / "mm_research" / "tf2bp_c3_winner_loser_decomp.json"
EPS = 1e-9
COST = 1.84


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
    thr = json.loads(LOCK.read_text())["discovery_thresholds_frozen"]
    obs_rows = []
    for p in sorted((AG / "data/tf2bp_shadow/observations").rglob("*.jsonl")):
        for line in p.open():
            if line.strip():
                obs_rows.append(json.loads(line))
    outs = {}
    for p in sorted((AG / "data/tf2bp_shadow/outcomes").rglob("*.jsonl")):
        for line in p.open():
            if line.strip():
                r = json.loads(line)
                outs[r["observation_id"]] = r

    c3 = []
    for r in obs_rows:
        out = outs.get(r.get("observation_id"))
        if not out:
            continue
        mid60 = ((out.get("futures") or {}).get("h60") or {}).get("future_return_bp")
        if mid60 is None:
            continue
        mid = float(r.get("mid") or 1)
        buy10 = float(r.get("buy10") or 0)
        sell10 = float(r.get("sell10") or 0)
        buy60 = float(r.get("buy60") or 0)
        sell60 = float(r.get("sell60") or 0)
        ac = float(r.get("ask_cancel") or 0)
        ar = float(r.get("ask_refill") or 0)
        dep = ac / (ac + ar + EPS)
        micro = (float(r.get("micro_dev") or 0) / mid) * 1e4
        aggr60 = buy60 / (buy60 + sell60 + EPS)
        aggr10 = buy10 / (buy10 + sell10 + EPS)
        score = max(0, min(1, aggr60 * (1 - dep) * (0.5 + 0.5 * math.tanh(micro / 2))))
        past60 = float(r.get("past_mid_return_60s_bp") or 0)
        past180 = float(r.get("past_mid_return_180s_bp") or 0)
        d10 = float(r.get("flow_delta10") or 0)
        mid_improve = past60 > past180
        buy_confirm10 = d10 > 0 and aggr10 >= 0.55
        if not (score >= thr["score_v2_liq_p80"] and mid_improve and buy_confirm10):
            continue
        exec60 = float(mid60) - COST
        c3.append(
            {
                "exec60": exec60,
                "mid60": float(mid60),
                "win": exec60 > 0,
                "micro_dev_bp": micro,
                "ask_deplete_ratio": dep,
                "ask_cancel": ac,
                "ask_refill": ar,
                "ask_net_deplete": ac - ar,
                "imb": float(r.get("imbalance") or 0),
                "buy_aggr60": aggr60,
                "score_v2_liq": score,
                "past60": past60,
                "past180": past180,
                "spread": float(r.get("spread") or 0),
                "best_ask_size": float(r.get("best_ask_size") or 0),
            }
        )

    wins = [r for r in c3 if r["win"]]
    losses = [r for r in c3 if not r["win"]]
    feats = [
        "micro_dev_bp",
        "ask_deplete_ratio",
        "ask_net_deplete",
        "ask_cancel",
        "ask_refill",
        "imb",
        "buy_aggr60",
        "score_v2_liq",
        "past60",
        "past180",
        "spread",
        "best_ask_size",
    ]
    decomp = []
    for k in feats:
        mw = mean([r[k] for r in wins])
        ml = mean([r[k] for r in losses])
        decomp.append(
            {
                "feature": k,
                "win_mean": mw,
                "loss_mean": ml,
                "delta_win_minus_loss": (mw - ml) if mw is not None and ml is not None else None,
            }
        )
    decomp.sort(key=lambda d: abs(d["delta_win_minus_loss"] or 0), reverse=True)

    report = {
        "title": "C3 winner/loser board decomposition",
        "n_c3": len(c3),
        "n_win_abs_pos": len(wins),
        "n_loss": len(losses),
        "mean_exec60": mean([r["exec60"] for r in c3]),
        "frac_abs_pos": len(wins) / len(c3) if c3 else None,
        "feature_deltas": decomp,
        "note": "No new gates. Use deltas to see which board state keeps negative cases inside C3.",
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
