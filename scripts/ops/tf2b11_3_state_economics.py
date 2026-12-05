#!/usr/bin/env python3
"""TF2B11.3 State Economics Study.

Fixed States:
- State A: High Bid Depth + High Imbalance + Low Ask Depth
- State B: High Bid Depth + High Imbalance
New features strictly prohibited.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tf2b10_mfe_state import bisect_left, parse_trades
from tf2b11_market_state import load_observations, pct, tercile, mean
from tf2b10_execution_feasibility import ENTRY_DRAG, EXIT_DRAG, COST

ENTRY_COST_BP = ENTRY_DRAG      # 0.954 bp
EXIT_COST_BP = EXIT_DRAG        # 0.883 bp
TOTAL_COST_BP = COST            # 1.84 bp
MFE_THRESHOLD_BP = 5.0          # Hit rate threshold
INDEPENDENT_GAP_S = 120.0       # 独立試行判定（120秒窓重複排除）

def main():
    obs = load_observations()
    times = [row["ts"] for row in obs]
    mids = [(row["ts"], row["mid"]) for row in obs]
    trades = parse_trades()

    # パスラベル付与
    labeled = []
    for trade in trades:
        idx = bisect_left(times, trade["entry_ts"] + 1e-6) - 1
        if idx < 0 or trade["entry_ts"] - times[idx] > 20.0:
            continue
        entry_ts = trade["entry_ts"]
        entry_px = trade["entry_px"]

        w60 = [(ts, m) for ts, m in mids if entry_ts < ts <= entry_ts + 60.0]
        w120 = [(ts, m) for ts, m in mids if entry_ts < ts <= entry_ts + 120.0]
        w240 = [(ts, m) for ts, m in mids if entry_ts < ts <= entry_ts + 240.0]

        if len(w120) < 6 or w120[-1][0] - entry_ts < 90.0:
            continue

        marks60 = [(m - entry_px) / entry_px * 1e4 for _, m in w60]
        marks120 = [(m - entry_px) / entry_px * 1e4 for _, m in w120]
        marks240 = [(m - entry_px) / entry_px * 1e4 for _, m in w240]

        row = dict(obs[idx])
        row.update(trade)
        row.update({
            "ret60": marks60[-1] if marks60 else 0.0,
            "ret120": marks120[-1],
            "ret240": marks240[-1] if marks240 and (w240[-1][0] - entry_ts >= 180.0) else marks120[-1],
            "mfe": max(marks120),
            "mae": min(marks120),
            "hit": max(marks120) >= MFE_THRESHOLD_BP,
        })
        labeled.append(row)

    labeled.sort(key=lambda r: r["entry_ts"])
    half = len(labeled) // 2
    early, late = labeled[:half], labeled[half:]

    # Discoveryセットで三分位カットを固定
    cuts = {}
    for feat in ["bid_depth", "imb", "ask_depth"]:
        usable = [row[feat] for row in early if row.get(feat) is not None]
        cuts[feat] = (pct(usable, 1/3), pct(usable, 2/3))

    def is_high(r, feat):
        return tercile(r[feat], cuts[feat][0], cuts[feat][1]) == "high" if r.get(feat) is not None else False

    def is_low(r, feat):
        return tercile(r[feat], cuts[feat][0], cuts[feat][1]) == "low" if r.get(feat) is not None else False

    states = {
        "State A (High Bid Depth + High Imb + Low Ask Depth)": lambda r: is_high(r, "bid_depth") and is_high(r, "imb") and is_low(r, "ask_depth"),
        "State B (High Bid Depth + High Imb)": lambda r: is_high(r, "bid_depth") and is_high(r, "imb"),
    }

    print(f"Cuts fixed from Discovery split: {cuts}")
    print(f"Costs: Entry={ENTRY_COST_BP:.3f} bp, Exit={EXIT_COST_BP:.3f} bp, Total={TOTAL_COST_BP:.3f} bp\n")

    report = {}

    for state_name, cond in states.items():
        print("=" * 85)
        print(f"  {state_name}")
        print("=" * 85)
        report[state_name] = {}
        for split_name, dataset in [("Discovery", early), ("Validation", late), ("All", labeled)]:
            matched = [r for r in dataset if cond(r)]
            n = len(matched)
            if n == 0:
                print(f"[{split_name}] N = 0")
                continue

            indep_n = 0
            last_ts = -999999.0
            for r in matched:
                if r["entry_ts"] - last_ts >= INDEPENDENT_GAP_S:
                    indep_n += 1
                    last_ts = r["entry_ts"]

            hits = sum(1 for r in matched if r["hit"])
            hit_rate = hits / n * 100.0

            mfe = mean([r["mfe"] for r in matched])
            mae = mean([r["mae"] for r in matched])

            ret60 = mean([r["ret60"] for r in matched])
            ret120 = mean([r["ret120"] for r in matched])
            ret240 = mean([r["ret240"] for r in matched])

            exec60 = ret60 - TOTAL_COST_BP
            exec120 = ret120 - TOTAL_COST_BP
            exec240 = ret240 - TOTAL_COST_BP

            r120_vals = [r["ret120"] for r in matched]
            pos_sum = sum(x for x in r120_vals if x > 0)
            neg_sum = abs(sum(x for x in r120_vals if x < 0))
            pf = pos_sum / (neg_sum if neg_sum > 0 else 1e-9)
            expectancy = ret120

            report[state_name][split_name] = {
                "n": n,
                "indep_n": indep_n,
                "hit_rate": hit_rate,
                "mfe": mfe,
                "mae": mae,
                "ret60": ret60,
                "ret120": ret120,
                "ret240": ret240,
                "exec60": exec60,
                "exec120": exec120,
                "exec240": exec240,
                "profit_factor": pf,
                "expectancy": expectancy,
            }

            print(f"[{split_name}]")
            print(f"  N:                    {n} (Independent N: {indep_n})")
            print(f"  Hit Rate (MFE >= 5):  {hit_rate:.1f}%")
            print(f"  MFE / MAE:            {mfe:+.2f} bp / {mae:+.2f} bp")
            print(f"  Ret60 / 120 / 240:    {ret60:+.2f} bp / {ret120:+.2f} bp / {ret240:+.2f} bp")
            print(f"  Entry / Exit Cost:    {ENTRY_COST_BP:.2f} bp / {EXIT_COST_BP:.2f} bp (Total: {TOTAL_COST_BP:.2f} bp)")
            print(f"  Exec60 / 120 / 240:   {exec60:+.2f} bp / {exec120:+.2f} bp / {exec240:+.2f} bp")
            print(f"  Profit Factor:        {pf:.2f}")
            print(f"  Expectancy:           {expectancy:+.2f} bp")
            print()

    # Save to JSON
    out_path = Path("/home/azureuser/antigravity/data/mm_research/tf2b11_3_state_economics.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(report, f, indent=2)
    print(f"Report saved to {out_path}")

if __name__ == "__main__":
    main()
