#!/usr/bin/env python3
"""
PEG_v3 Failure Investigation Engine (Date-Batch Fast DuckDB Reader)
===================================================================
- 全4,000+件の監査ログ (exec_audit_peg_v3.jsonl) をパース
- 日付ごとに DuckDB で orderbook_micro を1回だけ一括ロード
- NumPy searchsorted で瞬時に +30s, +60s, +120s, +180s, +300s を計算
- 全16要件の定量集計を瞬時に完了
"""
from __future__ import annotations
import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from collections import defaultdict
import duckdb
import numpy as np
import pandas as pd

ROOT = Path("/home/azureuser/antigravity")
AUDIT_PATH = ROOT / "data" / "mm_research" / "exec_audit_peg_v3.jsonl"
PARQUET_MICRO = ROOT / "data" / "parquet" / "orderbook_micro"
JST = timezone(timedelta(hours=9))

def parse_ts(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return dt.astimezone(JST)

def load_all_audit_trades():
    print("Loading audit trades...")
    trades = []
    with open(AUDIT_PATH, "r", encoding="utf-8") as f:
        for idx, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:
                continue
            pl = row.get("position_lifecycle")
            if not pl:
                continue
            ts = parse_ts(row.get("timestamp"))
            hold_sec = float(pl.get("hold_duration_sec") or 3.0)
            entry_ts = ts - timedelta(seconds=hold_sec)
            sig = row.get("signal") or {}
            exe = row.get("execution") or {}
            cf = row.get("counterfactual") or {}
            
            trade = {
                "trade_id": f"trade_{idx}",
                "date_str": ts.strftime("%Y-%m-%d"),
                "exit_ts": ts,
                "entry_ts": entry_ts,
                "exit_epoch": ts.timestamp(),
                "entry_epoch": entry_ts.timestamp(),
                "side": (sig.get("side") or "BUY").upper(),
                "exit_reason": str(pl.get("exit_reason") or "UNKNOWN"),
                "aging_exit_triggered": bool(pl.get("aging_exit_triggered")),
                "realized_pnl_bp": float(pl.get("realized_pnl_bp") or 0.0),
                "hold_sec": hold_sec,
                "mfe_bp": float(pl["mfe_bp"]) if pl.get("mfe_bp") is not None else 0.0,
                "mae_bp": float(pl["mae_bp"]) if pl.get("mae_bp") is not None else 0.0,
                "be_armed": bool(pl.get("be_armed")),
                "regime": str(exe.get("regime") or "unknown"),
                "trigger_imbalance": float(sig["trigger_imbalance"]) if sig.get("trigger_imbalance") is not None else 0.0,
                "spread_bp": float(sig["spread_bp"]) if sig.get("spread_bp") is not None else 0.0,
                "maker_offset_ratio": float(exe["maker_offset_ratio"]) if exe.get("maker_offset_ratio") is not None else 0.0,
                "cf_audit_10s": float(cf["pnl_if_hold_10s"]) if cf.get("pnl_if_hold_10s") is not None else None,
                "cf_audit_30s": float(cf["pnl_if_hold_30s"]) if cf.get("pnl_if_hold_30s") is not None else None,
            }
            trades.append(trade)
    print(f"Loaded {len(trades)} trades with position_lifecycle.")
    return trades

def run():
    trades = load_all_audit_trades()
    trades_by_date = defaultdict(list)
    for t in trades:
        trades_by_date[t["date_str"]].append(t)
        
    horizons = [30.0, 60.0, 120.0, 180.0, 300.0]
    con = duckdb.connect()

    enriched_trades = []
    
    print(f"\nProcessing {len(trades_by_date)} dates with batch parquet reader...")
    for d_str, day_trades in sorted(trades_by_date.items()):
        p_dir = PARQUET_MICRO / f"date={d_str}"
        if not p_dir.exists():
            print(f"[{d_str}] Parquet dir not found, using audit fallback.")
            for t in day_trades:
                t["exit_mid"] = None
                t["entry_mid"] = None
                for h in horizons:
                    t[f"drift_{int(h)}s_bp"] = None
                    t[f"cf_hold_{int(h)}s_bp"] = t["cf_audit_30s"] if h == 30.0 else None
                enriched_trades.append(t)
            continue
            
        t0 = time.time()
        print(f"[{d_str}] Loading micro parquet for {len(day_trades)} trades...", end="", flush=True)
        try:
            # Load only timestamp and mid_price
            query = f"SELECT CAST(timestamp AS DOUBLE) as t, mid_price as mid FROM read_parquet('{str(p_dir)}/*.parquet') WHERE mid_price IS NOT NULL ORDER BY 1"
            rows = con.execute(query).fetchall()
            ts_arr = np.array([r[0] / 1000.0 if r[0] > 1e11 else r[0] for r in rows])
            mid_arr = np.array([float(r[1]) for r in rows])
            print(f" ({len(ts_arr):,} rows in {time.time()-t0:.1f}s)", flush=True)
            
            def get_asof(t_val):
                if len(ts_arr) == 0:
                    return None
                idx = np.searchsorted(ts_arr, t_val, side="right") - 1
                if idx < 0:
                    idx = 0
                if idx >= len(ts_arr):
                    idx = len(ts_arr) - 1
                if abs(ts_arr[idx] - t_val) <= 20.0:
                    return mid_arr[idx]
                return None
                
            for t in day_trades:
                exit_t = t["exit_epoch"]
                entry_t = t["entry_epoch"]
                side = t["side"]
                
                exit_mid = get_asof(exit_t)
                entry_mid = get_asof(entry_t)
                t["exit_mid"] = exit_mid
                t["entry_mid"] = entry_mid
                
                for h in horizons:
                    fut_mid = get_asof(exit_t + h)
                    if exit_mid and fut_mid and exit_mid > 0:
                        drift = (fut_mid - exit_mid) / exit_mid * 10000.0 if side == "BUY" else (exit_mid - fut_mid) / exit_mid * 10000.0
                        t[f"drift_{int(h)}s_bp"] = drift
                    else:
                        t[f"drift_{int(h)}s_bp"] = None
                        
                    fut_hold_mid = get_asof(entry_t + h)
                    if entry_mid and fut_hold_mid and entry_mid > 0:
                        cf_pnl = (fut_hold_mid - entry_mid) / entry_mid * 10000.0 if side == "BUY" else (entry_mid - fut_hold_mid) / entry_mid * 10000.0
                        t[f"cf_hold_{int(h)}s_bp"] = cf_pnl
                    else:
                        t[f"cf_hold_{int(h)}s_bp"] = t["cf_audit_30s"] if h == 30.0 else None
                enriched_trades.append(t)
                
        except Exception as e:
            print(f" Err: {e}")
            for t in day_trades:
                t["exit_mid"] = None
                t["entry_mid"] = None
                for h in horizons:
                    t[f"drift_{int(h)}s_bp"] = None
                    t[f"cf_hold_{int(h)}s_bp"] = t["cf_audit_30s"] if h == 30.0 else None
                enriched_trades.append(t)

    df = pd.DataFrame(enriched_trades)
    print("\n" + "="*80)
    print("CALCULATING FINAL AGGREGATION METRICS...")
    print("="*80)
    
    total_trades = len(df)
    total_pnl = df["realized_pnl_bp"].sum()
    
    by_reason = df.groupby("exit_reason").agg(
        count=("realized_pnl_bp", "count"),
        sum_pnl=("realized_pnl_bp", "sum"),
        mean_pnl=("realized_pnl_bp", "mean"),
        median_pnl=("realized_pnl_bp", "median"),
        win_rate=("realized_pnl_bp", lambda x: (x > 0).mean() * 100)
    ).reset_index()
    by_reason["loss_share_pct"] = by_reason["sum_pnl"] / total_pnl * 100
    print("\n[Exit Reason Breakdown]")
    print(by_reason.to_string(index=False))
    
    aging_df = df[df["exit_reason"] == "AGING_GUARD"].copy()
    n_aging = len(aging_df)
    aging_sum_pnl = aging_df["realized_pnl_bp"].sum()
    aging_mean_pnl = aging_df["realized_pnl_bp"].mean()
    aging_median_pnl = aging_df["realized_pnl_bp"].median()
    aging_win_rate = (aging_df["realized_pnl_bp"] > 0).mean() * 100
    
    print("\n[AgingGuard Summary]")
    print(f"Count: {n_aging} ({n_aging / total_trades * 100:.1f}%)")
    print(f"Sum PnL: {aging_sum_pnl:.2f} bp (Loss Share: {aging_sum_pnl / total_pnl * 100:.1f}%)")
    print(f"Mean PnL: {aging_mean_pnl:.2f} bp, Median PnL: {aging_median_pnl:.2f} bp, Win Rate: {aging_win_rate:.1f}%")
    
    # Drift
    print("\n[Exit後ドリフト推移 (+30s, +60s, +120s, +180s, +300s)]")
    drift_metrics = {}
    for h in horizons:
        col = f"drift_{int(h)}s_bp"
        valid = aging_df[col].dropna()
        if len(valid) == 0:
            continue
        total_v = len(valid)
        a_cnt = (valid < -1.0).sum()
        b_cnt = ((valid >= -1.0) & (valid <= 1.0)).sum()
        c_cnt = ((valid > 1.0) & (valid <= 5.0)).sum()
        d_cnt = (valid > 5.0).sum()
        
        p_up = (valid > 0).mean() * 100
        p_down = (valid < 0).mean() * 100
        mean_d = valid.mean()
        med_d = valid.median()
        
        drift_metrics[int(h)] = {
            "n": int(total_v),
            "A_worse_pct": round(float(a_cnt / total_v * 100), 1),
            "B_flat_pct": round(float(b_cnt / total_v * 100), 1),
            "C_recover_pct": round(float(c_cnt / total_v * 100), 1),
            "D_big_recover_pct": round(float(d_cnt / total_v * 100), 1),
            "recover_total_pct": round(float((c_cnt + d_cnt) / total_v * 100), 1),
            "P_up": round(float(p_up), 1),
            "P_down": round(float(p_down), 1),
            "mean_drift_bp": round(float(mean_d), 2),
            "median_drift_bp": round(float(med_d), 2),
        }
        print(f"Horizon +{int(h)}s (n={total_v}):")
        print(f"  A(悪化<-1bp): {a_cnt/total_v*100:.1f}%, B(横ばい): {b_cnt/total_v*100:.1f}%, C(回復 1-5bp): {c_cnt/total_v*100:.1f}%, D(大幅回復>5bp): {d_cnt/total_v*100:.1f}%")
        print(f"  回復合計(C+D): {(c_cnt+d_cnt)/total_v*100:.1f}% | P(up): {p_up:.1f}%, P(down): {p_down:.1f}%")
        print(f"  Mean Drift: {mean_d:+.2f} bp, Median Drift: {med_d:+.2f} bp")
        
    # Counterfactual
    print("\n[Counterfactual: AgingGuard 無効化時のホールド成績]")
    cf_metrics = {}
    for h in horizons:
        col = f"cf_hold_{int(h)}s_bp"
        valid = aging_df.dropna(subset=[col, "realized_pnl_bp"])
        if len(valid) == 0:
            continue
        act_pnl = valid["realized_pnl_bp"]
        cf_pnl = valid[col]
        diff = cf_pnl - act_pnl
        
        fp_mask = (act_pnl < 0.5) & (cf_pnl > 0.5)
        fp_df = valid[fp_mask]
        
        fn_mask = cf_pnl < act_pnl
        fn_df = valid[fn_mask]
        
        cf_metrics[int(h)] = {
            "n": int(len(valid)),
            "act_sum": round(float(act_pnl.sum()), 2),
            "cf_sum": round(float(cf_pnl.sum()), 2),
            "net_improvement": round(float(diff.sum()), 2),
            "mean_improvement": round(float(diff.mean()), 2),
            "median_improvement": round(float(diff.median()), 2),
            "fp_count": int(len(fp_df)),
            "fp_pct": round(float(len(fp_df) / len(valid) * 100), 1),
            "fp_damage": round(float((fp_df[col] - fp_df["realized_pnl_bp"]).sum()), 2),
            "fn_count": int(len(fn_df)),
            "fn_pct": round(float(len(fn_df) / len(valid) * 100), 1),
            "fn_saved": round(float((fn_df["realized_pnl_bp"] - fn_df[col]).sum()), 2),
        }
        print(f"Horizon +{int(h)}s Hold:")
        print(f"  Actual: {act_pnl.sum():.2f} bp -> CF Hold: {cf_pnl.sum():.2f} bp | Net Improvement: {diff.sum():+.2f} bp (Mean: {diff.mean():+.2f} bp)")
        print(f"  False Positive (本来利益): {len(fp_df)}件 ({len(fp_df)/len(valid)*100:.1f}%), 逸失利益: {(fp_df[col]-fp_df['realized_pnl_bp']).sum():+.2f} bp")
        print(f"  False Negative (切って正解): {len(fn_df)}件 ({len(fn_df)/len(valid)*100:.1f}%), 回避損失: {(fn_df['realized_pnl_bp']-fn_df[col]).sum():+.2f} bp")

    # State / Regime
    print("\n[State / Regime Breakdown (AgingExit)]")
    reg_df = aging_df.groupby("regime").agg(
        count=("realized_pnl_bp", "count"),
        sum_pnl=("realized_pnl_bp", "sum"),
        mean_pnl=("realized_pnl_bp", "mean"),
        median_pnl=("realized_pnl_bp", "median"),
        win_rate=("realized_pnl_bp", lambda x: (x > 0).mean() * 100),
    ).reset_index()
    print(reg_df.to_string(index=False))

    # Top 20 Damage
    aging_df["damage_60s_bp"] = aging_df["cf_hold_60s_bp"] - aging_df["realized_pnl_bp"]
    top_damage = aging_df.dropna(subset=["damage_60s_bp"]).sort_values("damage_60s_bp", ascending=False).head(20)
    damage_rows = []
    print("\n[Top 20 Win Trade Damage (Baseline/Hold 60s なら大勝ちだったトレード)]")
    for idx, r in top_damage.iterrows():
        damage_rows.append({
            "ts": r['exit_ts'].strftime('%Y-%m-%d %H:%M:%S'),
            "side": r['side'],
            "actual_pnl_bp": round(float(r['realized_pnl_bp']), 2),
            "cf_60s_bp": round(float(r['cf_hold_60s_bp']), 2),
            "damage_bp": round(float(r['damage_60s_bp']), 2),
            "regime": r['regime'],
        })
        print(f"[{r['exit_ts'].strftime('%m-%d %H:%M:%S')}] {r['side']} | Actual: {r['realized_pnl_bp']:+.2f}bp | CF 60s: {r['cf_hold_60s_bp']:+.2f}bp | Damage: {r['damage_60s_bp']:+.2f}bp | Regime: {r['regime']}")

    # Top 20 Saved
    top_saved = aging_df.dropna(subset=["damage_60s_bp"]).sort_values("damage_60s_bp", ascending=True).head(20)
    saved_rows = []
    print("\n[Top 20 Loss Trade Improvement (AgingGuard で救われたトレード)]")
    for idx, r in top_saved.iterrows():
        saved_bp = -r["damage_60s_bp"]
        saved_rows.append({
            "ts": r['exit_ts'].strftime('%Y-%m-%d %H:%M:%S'),
            "side": r['side'],
            "actual_pnl_bp": round(float(r['realized_pnl_bp']), 2),
            "cf_60s_bp": round(float(r['cf_hold_60s_bp']), 2),
            "saved_bp": round(float(saved_bp), 2),
            "regime": r['regime'],
        })
        print(f"[{r['exit_ts'].strftime('%m-%d %H:%M:%S')}] {r['side']} | Actual: {r['realized_pnl_bp']:+.2f}bp | CF 60s: {r['cf_hold_60s_bp']:+.2f}bp | Saved: {saved_bp:+.2f}bp | Regime: {r['regime']}")

    results = {
        "summary": {
            "total_trades": int(total_trades),
            "total_pnl_bp": round(float(total_pnl), 2),
            "aging_count": int(n_aging),
            "aging_pnl_bp": round(float(aging_sum_pnl), 2),
            "aging_loss_share_pct": round(float(aging_sum_pnl / total_pnl * 100), 2),
            "trail_count": int(by_reason[by_reason["exit_reason"]=="TRAIL"]["count"].values[0]) if "TRAIL" in by_reason["exit_reason"].values else 0,
            "trail_pnl_bp": round(float(by_reason[by_reason["exit_reason"]=="TRAIL"]["sum_pnl"].values[0]), 2) if "TRAIL" in by_reason["exit_reason"].values else 0,
            "tp_count": int(by_reason[by_reason["exit_reason"]=="TP"]["count"].values[0]) if "TP" in by_reason["exit_reason"].values else 0,
            "tp_pnl_bp": round(float(by_reason[by_reason["exit_reason"]=="TP"]["sum_pnl"].values[0]), 2) if "TP" in by_reason["exit_reason"].values else 0,
            "be_count": int(by_reason[by_reason["exit_reason"]=="BE_TRIGGERED"]["count"].values[0]) if "BE_TRIGGERED" in by_reason["exit_reason"].values else 0,
            "be_pnl_bp": round(float(by_reason[by_reason["exit_reason"]=="BE_TRIGGERED"]["sum_pnl"].values[0]), 2) if "BE_TRIGGERED" in by_reason["exit_reason"].values else 0,
        },
        "by_reason": by_reason.to_dict(orient="records"),
        "drift_metrics": drift_metrics,
        "cf_metrics": cf_metrics,
        "regime_breakdown": reg_df.to_dict(orient="records"),
        "top_damage": damage_rows,
        "top_saved": saved_rows,
    }
    with open(ROOT / "data" / "mm_research" / "peg_v3_investigation_results.json", "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print("\n✅ Results successfully exported to peg_v3_investigation_results.json!")

if __name__ == "__main__":
    run()
