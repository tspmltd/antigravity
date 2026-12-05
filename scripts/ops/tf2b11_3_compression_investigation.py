#!/usr/bin/env python3
"""
TF2B11.3 Compression Investigation Engine
==========================================
State B (High Imbalance + High Bid Depth) の特徴量冗長性・圧縮可能性の検証スクリプト。
"""

from __future__ import annotations
import json
import math
import sys
import statistics
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path("/home/azureuser/antigravity")
sys.path.insert(0, str(ROOT / "scripts/ops"))

from tf2b10_mfe_state import bisect_left, parse_trades
from tf2b11_market_state import load_observations, pct, tercile, mean
from tf2b10_execution_feasibility import COST

JOIN_SEC = 20.0
MIN_PATH = 8
MIN_SPAN_S = 90.0
MFE_THRESHOLD_BP = 5.0
TOTAL_COST_BP = COST  # 1.84 bp

def median(xs: list[float]) -> float | None:
    return float(np.median(xs)) if xs else None

def get_metrics(matched: list[dict]) -> dict:
    n = len(matched)
    if n == 0:
        return {
            "n": 0, "hit_rate": 0.0, "ret60": 0.0, "ret120": 0.0, "ret240": 0.0,
            "median_ret120": 0.0, "mfe": 0.0, "mae": 0.0,
        }
    hits = sum(1 for r in matched if r["hit"])
    return {
        "n": n,
        "hit_rate": hits / n * 100.0,
        "ret60": mean([r["ret60"] for r in matched]),
        "ret120": mean([r["ret120"] for r in matched]),
        "ret240": mean([r["ret240"] for r in matched]),
        "median_ret120": median([r["ret120"] for r in matched]),
        "mfe": mean([r["mfe"] for r in matched]),
        "mae": mean([r["mae"] for r in matched]),
    }

def main():
    obs = load_observations()
    times = [row["ts"] for row in obs]
    mids = [(row["ts"], row["mid"]) for row in obs]
    trades = parse_trades()

    labeled = []
    for trade in trades:
        idx = bisect_left(times, trade["entry_ts"] + 1e-6) - 1
        if idx < 0 or trade["entry_ts"] - times[idx] > JOIN_SEC:
            continue
        entry_ts = trade["entry_ts"]
        entry_px = trade["entry_px"]

        w60 = [(ts, m) for ts, m in mids if entry_ts < ts <= entry_ts + 60.0]
        w120 = [(ts, m) for ts, m in mids if entry_ts < ts <= entry_ts + 120.0]
        w240 = [(ts, m) for ts, m in mids if entry_ts < ts <= entry_ts + 240.0]

        if len(w120) < MIN_PATH or w120[-1][0] - entry_ts < MIN_SPAN_S:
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
    n_total = len(labeled)
    half = n_total // 2
    early, late = labeled[:half], labeled[half:]

    # Discoveryセットで三分位カットを固定
    cuts = {}
    for feat in ["bid_depth", "imb", "ask_depth"]:
        usable = [row[feat] for row in early if row.get(feat) is not None]
        cuts[feat] = {
            "low": pct(usable, 1/3),
            "high": pct(usable, 2/3),
        }

    def get_tercile(r, feat):
        v = r.get(feat)
        if v is None:
            return None
        c = cuts[feat]
        if v <= c["low"]:
            return "low"
        elif v >= c["high"]:
            return "high"
        return "mid"

    for r in labeled:
        r["imb_tier"] = get_tercile(r, "imb")
        r["bid_depth_tier"] = get_tercile(r, "bid_depth")
        r["ask_depth_tier"] = get_tercile(r, "ask_depth")

    print(f"Total labeled trades: {n_total} (Discovery: {len(early)}, Validation: {len(late)})")
    print(f"Cuts fixed from Discovery: {cuts}\n")

    # =========================================================================
    # 1. State B 完全分解
    # =========================================================================
    cond_full = lambda r: r["imb_tier"] == "high" and r["bid_depth_tier"] == "high"
    cond_imb_only = lambda r: r["imb_tier"] == "high"
    cond_bid_only = lambda r: r["bid_depth_tier"] == "high"
    cond_baseline = lambda r: True

    models = [
        ("Full (State B: High Imb + High BidDepth)", cond_full),
        ("Imb only (High Imbalance)", cond_imb_only),
        ("Bid only (High Bid Depth)", cond_bid_only),
        ("Baseline (All Trades)", cond_baseline),
    ]

    decomp_results = {}
    print("=" * 100)
    print("1. STATE B 完全分解 (Discovery / Validation / All)")
    print("=" * 100)
    for split_name, ds in [("Discovery", early), ("Validation", late), ("All", labeled)]:
        print(f"\n--- Split: {split_name} (N={len(ds)}) ---")
        print(f"{'Model':<42} | {'N':>4} | {'Hit%':>6} | {'Ret60':>7} | {'Ret120':>7} | {'Ret240':>7} | {'Median':>7} | {'MFE':>6} | {'MAE':>6}")
        print("-" * 105)
        decomp_results[split_name] = {}
        for m_name, cond in models:
            matched = [r for r in ds if cond(r)]
            met = get_metrics(matched)
            decomp_results[split_name][m_name] = met
            print(f"{m_name:<42} | {met['n']:>4} | {met['hit_rate']:>5.1f}% | {met['ret60']:>+6.2f} | {met['ret120']:>+6.2f} | {met['ret240']:>+6.2f} | {met['median_ret120']:>+6.2f} | {met['mfe']:>+5.2f} | {met['mae']:>+5.2f}")

    # =========================================================================
    # 2. Feature Redundancy (相関・情報量・バケット)
    # =========================================================================
    print("\n" + "=" * 100)
    print("2. FEATURE REDUNDANCY (Bid Depth vs Imbalance)")
    print("=" * 100)
    bids = [r["bid_depth"] for r in labeled if r.get("bid_depth") is not None and r.get("imb") is not None]
    imbs = [r["imb"] for r in labeled if r.get("bid_depth") is not None and r.get("imb") is not None]
    s_bids = pd.Series(bids)
    s_imbs = pd.Series(imbs)
    p_corr = float(s_bids.corr(s_imbs, method="pearson"))
    s_corr = float(s_bids.rank().corr(s_imbs.rank(), method="pearson"))

    # Mutual Information (離散化 tercile ベース)
    # I(X; Y) = sum p(x, y) log (p(x, y) / (p(x) * p(y)))
    tier_pairs = [(r["bid_depth_tier"], r["imb_tier"]) for r in labeled if r["bid_depth_tier"] and r["imb_tier"]]
    total_pairs = len(tier_pairs)
    pair_counts = {}
    x_counts = {}
    y_counts = {}
    for x, y in tier_pairs:
        pair_counts[(x, y)] = pair_counts.get((x, y), 0) + 1
        x_counts[x] = x_counts.get(x, 0) + 1
        y_counts[y] = y_counts.get(y, 0) + 1

    mi = 0.0
    for (x, y), cnt in pair_counts.items():
        p_xy = cnt / total_pairs
        p_x = x_counts[x] / total_pairs
        p_y = y_counts[y] / total_pairs
        mi += p_xy * math.log2(p_xy / (p_x * p_y))

    print(f"Pearson Correlation:  {p_corr:+.4f}")
    print(f"Spearman Rank Corr:   {s_corr:+.4f}")
    print(f"Mutual Information:   {mi:.4f} bits")

    print("\n[Cross-Bucket Table (All Trades: Imbalance vs Bid Depth)]")
    print(f"{'Imbalance':<10} | {'Bid Depth':<10} | {'N':>4} | {'Hit%':>6} | {'Ret60':>7} | {'Ret120':>7} | {'Ret240':>7} | {'Median':>7}")
    print("-" * 75)
    bucket_table = {}
    for imb_t in ["high", "mid", "low"]:
        for bid_t in ["high", "mid", "low"]:
            sub = [r for r in labeled if r["imb_tier"] == imb_t and r["bid_depth_tier"] == bid_t]
            met = get_metrics(sub)
            bucket_table[(imb_t, bid_t)] = met
            print(f"{imb_t:<10} | {bid_t:<10} | {met['n']:>4} | {met['hit_rate']:>5.1f}% | {met['ret60']:>+6.2f} | {met['ret120']:>+6.2f} | {met['ret240']:>+6.2f} | {met['median_ret120']:>+6.2f}")

    # =========================================================================
    # 3. Conditional Effect (条件付き効果)
    # =========================================================================
    print("\n" + "=" * 100)
    print("3. CONDITIONAL EFFECT")
    print("=" * 100)
    print("A) Within High Imbalance (N=87): Effect of Bid Depth")
    high_imb_trades = [r for r in labeled if r["imb_tier"] == "high"]
    hi_imb_bid_hi = [r for r in high_imb_trades if r["bid_depth_tier"] == "high"]
    hi_imb_bid_mid = [r for r in high_imb_trades if r["bid_depth_tier"] == "mid"]
    hi_imb_bid_low = [r for r in high_imb_trades if r["bid_depth_tier"] == "low"]
    hi_imb_bid_not_hi = [r for r in high_imb_trades if r["bid_depth_tier"] != "high"]

    for lbl, subset in [
        ("High Imb + BidDepth High (=State B)", hi_imb_bid_hi),
        ("High Imb + BidDepth Mid", hi_imb_bid_mid),
        ("High Imb + BidDepth Low", hi_imb_bid_low),
        ("High Imb + BidDepth Non-High (Mid+Low)", hi_imb_bid_not_hi),
    ]:
        met = get_metrics(subset)
        print(f"  {lbl:<40}: N={met['n']:>3}, Hit={met['hit_rate']:>5.1f}%, Ret120={met['ret120']:>+6.2f}bp, Ret240={met['ret240']:>+6.2f}bp, Median={met['median_ret120']:>+6.2f}bp")

    print("\nB) Within High Bid Depth (N=153): Effect of Imbalance")
    high_bid_trades = [r for r in labeled if r["bid_depth_tier"] == "high"]
    hi_bid_imb_hi = [r for r in high_bid_trades if r["imb_tier"] == "high"]
    hi_bid_imb_mid = [r for r in high_bid_trades if r["imb_tier"] == "mid"]
    hi_bid_imb_low = [r for r in high_bid_trades if r["imb_tier"] == "low"]
    hi_bid_imb_not_hi = [r for r in high_bid_trades if r["imb_tier"] != "high"]

    for lbl, subset in [
        ("High BidDepth + Imb High (=State B)", hi_bid_imb_hi),
        ("High BidDepth + Imb Mid", hi_bid_imb_mid),
        ("High BidDepth + Imb Low", hi_bid_imb_low),
        ("High BidDepth + Imb Non-High (Mid+Low)", hi_bid_imb_not_hi),
    ]:
        met = get_metrics(subset)
        print(f"  {lbl:<40}: N={met['n']:>3}, Hit={met['hit_rate']:>5.1f}%, Ret120={met['ret120']:>+6.2f}bp, Ret240={met['ret240']:>+6.2f}bp, Median={met['median_ret120']:>+6.2f}bp")

    # =========================================================================
    # 4. Incremental Value (追加価値測定)
    # =========================================================================
    print("\n" + "=" * 100)
    print("4. INCREMENTAL VALUE (Imbalance only -> State B Full [Imb + BidDepth])")
    print("=" * 100)
    for split_name, ds in [("Discovery", early), ("Validation", late), ("All", labeled)]:
        m_imb = get_metrics([r for r in ds if cond_imb_only(r)])
        m_full = get_metrics([r for r in ds if cond_full(r)])
        d_n = m_full["n"] - m_imb["n"]
        d_hit = m_full["hit_rate"] - m_imb["hit_rate"]
        d_r60 = m_full["ret60"] - m_imb["ret60"]
        d_r120 = m_full["ret120"] - m_imb["ret120"]
        d_r240 = m_full["ret240"] - m_imb["ret240"]
        d_med = m_full["median_ret120"] - m_imb["median_ret120"]
        print(f"[{split_name}]")
        print(f"  Imb only:  N={m_imb['n']}, Hit={m_imb['hit_rate']:.1f}%, Ret120={m_imb['ret120']:+.2f}bp, Ret240={m_imb['ret240']:+.2f}bp, Median={m_imb['median_ret120']:+.2f}bp")
        print(f"  Full B:    N={m_full['n']}, Hit={m_full['hit_rate']:.1f}%, Ret120={m_full['ret120']:+.2f}bp, Ret240={m_full['ret240']:+.2f}bp, Median={m_full['median_ret120']:+.2f}bp")
        print(f"  Delta (Δ): N={d_n:+d}, Hit={d_hit:+.1f}%pt, Ret120={d_r120:+.2f}bp, Ret240={d_r240:+.2f}bp, Median={d_med:+.2f}bp\n")

    # =========================================================================
    # 5. Stability (3期間分割: Early, Middle, Late)
    # =========================================================================
    print("=" * 100)
    print("5. STABILITY (3期間分割: Early / Middle / Late)")
    print("=" * 100)
    t3 = n_total // 3
    p1 = labeled[:t3]
    p2 = labeled[t3:2*t3]
    p3 = labeled[2*t3:]

    print(f"{'Model':<35} | {'Period':<8} | {'N':>4} | {'Hit%':>6} | {'Ret60':>7} | {'Ret120':>7} | {'Ret240':>7} | {'Median':>7}")
    print("-" * 95)
    for p_name, p_data in [("Early", p1), ("Middle", p2), ("Late", p3)]:
        for m_name, cond in [
            ("State B Full (Imb+Bid)", cond_full),
            ("Imb only", cond_imb_only),
            ("Bid only", cond_bid_only),
            ("Baseline", cond_baseline),
        ]:
            sub = [r for r in p_data if cond(r)]
            met = get_metrics(sub)
            print(f"{m_name:<35} | {p_name:<8} | {met['n']:>4} | {met['hit_rate']:>5.1f}% | {met['ret60']:>+6.2f} | {met['ret120']:>+6.2f} | {met['ret240']:>+6.2f} | {met['median_ret120']:>+6.2f}")
        print("-" * 95)

    # =========================================================================
    # 6. State B 再設計案比較
    # =========================================================================
    print("\n" + "=" * 100)
    print("6. STATE B 再設計案比較 (案A / 案B / 案C)")
    print("=" * 100)
    # 案A: State B = Imbalance only
    plan_a = lambda r: r["imb_tier"] == "high"
    # 案B: State B = Imbalance + High Bid Depth (現行)
    plan_b = lambda r: r["imb_tier"] == "high" and r["bid_depth_tier"] == "high"
    # 案C: State B = Imbalance + 条件付きBidDepth (BidDepthがLowでないこと: mid or high)
    plan_c = lambda r: r["imb_tier"] == "high" and r["bid_depth_tier"] != "low"

    design_plans = [
        ("案A: Imbalance only (圧縮モデル)", plan_a),
        ("案B: Imbalance + High BidDepth (現行モデル)", plan_b),
        ("案C: Imbalance + Non-Low BidDepth (緩和条件付き)", plan_c),
    ]

    for split_name, ds in [("Discovery", early), ("Validation", late), ("All", labeled)]:
        print(f"\n[{split_name}]")
        print(f"{'設計案':<45} | {'N':>4} | {'Hit%':>6} | {'Ret60':>7} | {'Ret120':>7} | {'Ret240':>7} | {'Median':>7}")
        print("-" * 95)
        for p_name, cond in design_plans:
            met = get_metrics([r for r in ds if cond(r)])
            print(f"{p_name:<45} | {met['n']:>4} | {met['hit_rate']:>5.1f}% | {met['ret60']:>+6.2f} | {met['ret120']:>+6.2f} | {met['ret240']:>+6.2f} | {met['median_ret120']:>+6.2f}")

    # =========================================================================
    # 8. State A 状態記録 (保留)
    # =========================================================================
    print("\n" + "=" * 100)
    print("8. STATE A 状態記録 (N=2 保留)")
    print("=" * 100)
    cond_state_a = lambda r: r["bid_depth_tier"] == "high" and r["imb_tier"] == "high" and r["ask_depth_tier"] == "low"
    for split_name, ds in [("Discovery", early), ("Validation", late), ("All", labeled)]:
        met = get_metrics([r for r in ds if cond_state_a(r)])
        print(f"State A [{split_name}]: N={met['n']}, Hit={met['hit_rate']:.1f}%, Ret120={met['ret120']:+.2f}bp, Ret240={met['ret240']:+.2f}bp, Median={met['median_ret120']:+.2f}bp")

if __name__ == "__main__":
    main()
