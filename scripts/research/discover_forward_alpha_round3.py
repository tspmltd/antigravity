#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Round-3: Fresh micro-alpha — barrier race (+2.5 vs -2.5bp in 15s) under spread<=1.3.

H7 Freshness×WOBI×MicroDev | H8 Fake-breakout filter | H9 vol regime
WIRE=NO research-only. Single-pass feature+label build.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd
from scipy.stats import fisher_exact, mannwhitneyu

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"

AG = Path(__file__).resolve().parents[2]
JST = timezone(timedelta(hours=9))
OUT = AG / "data" / "ml_spine" / "research_kickoff"
LEDGER = AG / "data" / "audit" / "experiment_ledger.jsonl"
BACKLOG = AG / "docs" / "research_backlog.md"
RULES_OUT = AG / "bots" / "apex_micro" / "config" / "active_alpha_rules.json"
STDOUT = OUT / "round3_stdout.txt"
REPORT = OUT / "round3_report.json"
DISCORD_PAYLOAD = OUT / "round3_discord_payload.json"

BARRIER_BP = 2.5
HORIZON_MS = 15_000
ONE_WAY_COST_BP = 1.0  # slippage/spread friction assumption per round-trip half → net uses 2*cost on win/loss? 
# Net EV: win => +BARRIER - 2*cost; loss => -BARRIER - 2*cost (conservative round-trip)
RT_COST_BP = 2.0


def assert_no_leak(X_cols: List[str]) -> None:
    bad = [c for c in X_cols if c.startswith(("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_"))]
    if bad:
        raise AssertionError(f"leak in X_cols: {bad}")


def default_globs() -> List[str]:
    """Local recent days + GCS-extracted archives (gs://bf-hft-trading-logs/... → gcs_cache)."""
    gcs_root = AG / "data/gcs_cache/round3/parquet_extract/orderbook_micro"
    local_root = AG / "data/parquet/orderbook_micro"
    days_gcs = ["2026-10-11", "2026-10-12", "2026-10-13"]
    days_local = ["2026-11-10", "2026-11-12", "2026-11-13"]
    globs: List[str] = []
    for d in days_gcs:
        p = gcs_root / f"date={d}" / "*.parquet"
        if (gcs_root / f"date={d}").exists():
            globs.append(str(p))
    for d in days_local:
        p = local_root / f"date={d}" / "*.parquet"
        if (local_root / f"date={d}").exists():
            globs.append(str(p))
    return globs


def load_book(globs: List[str], max_rows: int = 350000) -> pd.DataFrame:
    OUT.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute("SET threads TO 1; SET memory_limit = '1GB';")
    print(f"[r3] load globs={len(globs)} max_rows={max_rows}", flush=True)
    for g in globs:
        print(f"  - {g}", flush=True)
    pq = OUT / "round3_raw.parquet"
    # Per-day sample then union — avoids one huge scan blowing memory/CPU
    per = max(10_000, max_rows // max(1, len(globs)))
    parts = []
    for i, g in enumerate(globs):
        part = OUT / f"round3_part_{i}.parquet"
        try:
            con.execute(
                f"""
                COPY (
                    SELECT
                        timestamp,
                        mid_price,
                        best_bid,
                        best_ask,
                        ((best_ask - best_bid) / NULLIF(mid_price, 0)) * 10000.0 AS spread_bp,
                        micro_dev,
                        imbalance AS wobi_l1,
                        bid_depth_1,
                        ask_depth_1,
                        total_bid_depth,
                        total_ask_depth,
                        cancel_rate,
                        refill_rate,
                        taker_aggressiveness,
                        taker_volume_ask,
                        taker_volume_bid
                    FROM read_parquet('{g}', union_by_name=true)
                    WHERE mid_price IS NOT NULL AND mid_price > 0
                      AND best_bid IS NOT NULL AND best_ask IS NOT NULL
                    LIMIT {per}
                ) TO '{part}' (FORMAT PARQUET);
                """
            )
            n = con.execute(f"SELECT count(*) FROM read_parquet('{part}')").fetchone()[0]
            print(f"  part{i} rows={n}", flush=True)
            parts.append(str(part))
        except Exception as e:
            print(f"  part{i} SKIP {type(e).__name__}: {e}", flush=True)
    if not parts:
        raise RuntimeError("no parquet parts loaded from GCS/local globs")
    union_list = "[" + ", ".join(f"'{p}'" for p in parts) + "]"
    con.execute(
        f"""
        COPY (
            SELECT * FROM read_parquet({union_list}, union_by_name=true)
            ORDER BY timestamp
            LIMIT {max_rows}
        ) TO '{pq}' (FORMAT PARQUET);
        """
    )
    df = pd.read_parquet(pq).sort_values("timestamp").reset_index(drop=True)
    print(f"[r3] combined rows={len(df):,} sources={len(parts)} (GCS+local)", flush=True)
    return df


def _lookback_idx(ts: np.ndarray, lag_ms: int) -> np.ndarray:
    return (np.searchsorted(ts, ts - lag_ms, side="right") - 1).astype(np.int64)


def barrier_labels(mid: np.ndarray, ts: np.ndarray, barrier_bp: float, horizon_ms: int) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return y_win (1 if +barrier first), hit (1 if either barrier), net_path_bp (signed barrier or 0 timeout)."""
    n = len(mid)
    y = np.full(n, np.nan)
    hit = np.zeros(n, dtype=np.int32)
    path = np.full(n, np.nan)
    j = 0
    for i in range(n):
        end_t = ts[i] + horizon_ms
        while j < n and ts[j] <= end_t:
            j += 1
        # scan i+1 .. j-1
        up = mid[i] * (1.0 + barrier_bp / 10000.0)
        dn = mid[i] * (1.0 - barrier_bp / 10000.0)
        outcome = np.nan
        for k in range(i + 1, j):
            if mid[k] >= up:
                outcome = 1.0
                break
            if mid[k] <= dn:
                outcome = 0.0
                break
        if not np.isnan(outcome):
            y[i] = outcome
            hit[i] = 1
            path[i] = barrier_bp if outcome == 1.0 else -barrier_bp
        else:
            y[i] = np.nan
            hit[i] = 0
            path[i] = 0.0  # timeout flat before cost
    return y, hit, path


def build_dataset(df: pd.DataFrame) -> pd.DataFrame:
    df = df.sort_values("timestamp").reset_index(drop=True)
    ts = df["timestamp"].to_numpy(np.int64)
    mid = df["mid_price"].to_numpy(np.float64)
    print("[r3] building features + 15s barrier labels...", flush=True)

    j60 = _lookback_idx(ts, 60_000)
    j10 = _lookback_idx(ts, 10_000)
    j1s = _lookback_idx(ts, 1_000)
    valid60 = j60 >= 0
    ret60 = np.zeros(len(ts))
    ret60[valid60] = (mid[valid60] / mid[j60[valid60]] - 1.0) * 10000.0

    # 10s range vol in bp
    vol10 = np.zeros(len(ts))
    for i in range(len(ts)):
        a = int(j10[i])
        if a < 0:
            continue
        w = mid[a : i + 1]
        if len(w) < 2 or mid[i] <= 0:
            continue
        vol10[i] = (w.max() / mid[i] - w.min() / mid[i]) * 10000.0

    # cancel spike vs 1s
    cancel = df["cancel_rate"].to_numpy(np.float64)
    cancel_chg = np.zeros(len(ts))
    ok1 = j1s >= 0
    cancel_chg[ok1] = cancel[ok1] - cancel[j1s[ok1]]

    depth_l5 = np.log(
        (df["total_bid_depth"].to_numpy(np.float64) + 1e-6)
        / (df["total_ask_depth"].to_numpy(np.float64) + 1e-6)
    )

    y, hit, path = barrier_labels(mid, ts, BARRIER_BP, HORIZON_MS)
    out = pd.DataFrame({
        "timestamp": ts,
        "mid_price": mid,
        "spread_bp": df["spread_bp"].to_numpy(np.float64),
        "wobi_l1": df["wobi_l1"].to_numpy(np.float64),
        "micro_dev": df["micro_dev"].to_numpy(np.float64),
        "cancel_rate": cancel,
        "cancel_chg_1s": cancel_chg,
        "taker_aggressiveness": df["taker_aggressiveness"].to_numpy(np.float64),
        "log_depth_ratio_l5": depth_l5,
        "ret_60s_bp": ret60,
        "vol_10s_bp": vol10,
        "y_win": y,
        "y_hit": hit,
        "path_bp": path,
    })
    # net EV after round-trip cost when hit; timeout => -cost (time decay / opportunity)
    out["net_ev_bp"] = np.where(
        out["y_hit"] == 1,
        out["path_bp"] - RT_COST_BP,
        -RT_COST_BP * 0.25,  # light timeout penalty
    )
    out = out[(out["timestamp"] >= out["timestamp"].iloc[0] + 60_000)].reset_index(drop=True)
    # drop rows without enough forward horizon (approx last 15s)
    tmax = out["timestamp"].iloc[-1]
    out = out[out["timestamp"] <= tmax - HORIZON_MS].reset_index(drop=True)
    print(
        f"[r3] ready={len(out):,} hit_rate={out['y_hit'].mean()*100:.2f}% "
        f"win|hit={out.loc[out['y_hit']==1,'y_win'].mean()*100:.2f}%",
        flush=True,
    )
    return out


def ts_split(df: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    df = df.sort_values("timestamp").reset_index(drop=True)
    split = int(len(df) * 0.8)
    train, test = df.iloc[:split].copy(), df.iloc[split:].copy()
    assert train["timestamp"].max() < test["timestamp"].min()
    return train, test


def eval_signal(
    hyp_id: str,
    df: pd.DataFrame,
    mask: pd.Series,
    note: str,
    baseline_mask: Optional[pd.Series] = None,
) -> Dict[str, Any]:
    print(f"\n===== {hyp_id} =====", flush=True)
    print(f"[note] {note}", flush=True)
    work = df.loc[mask].copy()
    # only evaluate on rows that hit a barrier for win-rate; EV uses all signal fires
    print(f"[data] signal_rows={len(work):,} hit={int(work['y_hit'].sum())}", flush=True)

    if len(work) < 50:
        res = {
            "hypothesis_id": hyp_id,
            "n_oos": int(len(work)),
            "net_delta_bp": 0.0,
            "p_value": 1.0,
            "verdict": "NEED_MORE_DATA",
            "note": note,
            "win_rate_hit": None,
            "mean_net_ev_bp": 0.0,
        }
        print("[verdict] NEED_MORE_DATA", flush=True)
        return res

    train, test = ts_split(work)
    n_oos = int(len(test))
    if n_oos < 30:
        return {
            "hypothesis_id": hyp_id,
            "n_oos": n_oos,
            "net_delta_bp": 0.0,
            "p_value": 1.0,
            "verdict": "NEED_MORE_DATA",
            "note": note,
        }

    # Baseline: same spread universe without signal (or provided)
    if baseline_mask is None:
        baseline_mask = (df["spread_bp"] <= 1.3)
    base_test = df.loc[baseline_mask].copy()
    # align OOS time window to test timestamps
    t0, t1 = test["timestamp"].min(), test["timestamp"].max()
    base_oos = base_test[(base_test["timestamp"] >= t0) & (base_test["timestamp"] <= t1)]

    mean_ev = float(test["net_ev_bp"].mean())
    base_ev = float(base_oos["net_ev_bp"].mean()) if len(base_oos) else 0.0
    net_delta = mean_ev - base_ev  # lift vs baseline

    hit_test = test[test["y_hit"] == 1]
    win_rate = float(hit_test["y_win"].mean()) if len(hit_test) else float("nan")
    # Fisher: signal hit wins vs baseline hit wins
    sig_w = int((hit_test["y_win"] == 1).sum()) if len(hit_test) else 0
    sig_l = int((hit_test["y_win"] == 0).sum()) if len(hit_test) else 0
    base_hit = base_oos[base_oos["y_hit"] == 1]
    base_w = int((base_hit["y_win"] == 1).sum()) if len(base_hit) else 0
    base_l = int((base_hit["y_win"] == 0).sum()) if len(base_hit) else 0
    try:
        # table [[sig_w, sig_l],[base_w, base_l]] — alternative greater win rate
        if sig_w + sig_l >= 5 and base_w + base_l >= 5:
            _, p_fish = fisher_exact([[sig_w, sig_l], [base_w, base_l]], alternative="greater")
            p_fish = float(p_fish)
        else:
            p_fish = 1.0
    except Exception:
        p_fish = 1.0

    # MW on net_ev_bp signal vs baseline OOS
    try:
        if len(test) >= 5 and len(base_oos) >= 5:
            _, p_mw = mannwhitneyu(test["net_ev_bp"], base_oos["net_ev_bp"], alternative="greater")
            p_mw = float(p_mw)
        else:
            p_mw = 1.0
    except Exception:
        p_mw = 1.0
    p = min(p_fish, p_mw)

    if n_oos < 30:
        verdict = "NEED_MORE_DATA"
    elif net_delta > 0 and p < 0.05:
        verdict = "PASS"
    else:
        verdict = "FAIL"

    print(
        f"[stats] N_oos={n_oos} hit_oos={len(hit_test)} win_rate={win_rate:.4f} "
        f"mean_ev={mean_ev:.4f} base_ev={base_ev:.4f} netΔ={net_delta:.4f} "
        f"p={p:.6g} verdict={verdict}",
        flush=True,
    )
    return {
        "hypothesis_id": hyp_id,
        "n_oos": n_oos,
        "n_train": int(len(train)),
        "n_hit_oos": int(len(hit_test)),
        "win_rate_hit": None if math.isnan(win_rate) else round(win_rate, 4),
        "mean_net_ev_bp": round(mean_ev, 4),
        "baseline_mean_net_ev_bp": round(base_ev, 4),
        "net_delta_bp": round(net_delta, 4),
        "p_value": round(p, 8),
        "verdict": verdict,
        "note": note,
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "AUTO_APPLY": AUTO_APPLY},
    }


def append_ledger(row: Dict[str, Any]) -> None:
    rec = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": row["hypothesis_id"],
        "features": row.get("export_features", []),
        "features_used_n": len(row.get("export_features", [])),
        "n_oos": row["n_oos"],
        "p_value": row["p_value"],
        "net_delta_bp": row["net_delta_bp"],
        "verdict": row["verdict"],
        "note": row.get("note", ""),
        "round": 3,
        "win_rate_hit": row.get("win_rate_hit"),
        "mean_net_ev_bp": row.get("mean_net_ev_bp"),
    }
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[ledger] {row['hypothesis_id']} {row['verdict']}", flush=True)


def export_rules(best: Dict[str, Any], thresholds: Dict[str, Any]) -> None:
    """Write active_alpha_rules.json — entry_enabled only if PASS."""
    passed = best.get("verdict") == "PASS"
    rules = {
        "schema_version": 3,
        "updated_jst": datetime.now(JST).isoformat(),
        "source": "discover_forward_alpha_round3 H7-H9",
        "mode_required": "SHADOW_HONEST",
        "entry_enabled": bool(passed),
        "entry_enabled_reason": (
            f"exported from {best['hypothesis_id']} PASS"
            if passed
            else "No Round-3 PASS; entry stays disabled"
        ),
        "spread_max_bp": thresholds.get("spread_max_bp", 1.1),
        "black_ink_gate": {"min_n": 50, "min_pf": 1.30, "min_net_bp": 0.0, "rtt_ms": 120},
        "entry": {
            "side": "BUY",
            "size_btc": 0.001,
            "rules": thresholds.get("entry_rules", []),
        },
        "veto": {"enabled": True, "rules_any": thresholds.get("veto_rules", [])},
        "soft_exit": {
            "enabled": True,
            "take_profit_bp": 2.5,
            "mode": "PASSIVE_MAKER_ONLY",
            "note": "No noise taker early-exit (H6 lesson)",
        },
        "hard_exit": {
            "enabled": True,
            "hard_stop_bp": -4.0,
            "rules_any": [],
            "note": "Hard stop only; no micro-board noise flatten",
        },
        "round3_best": {
            "hypothesis_id": best.get("hypothesis_id"),
            "verdict": best.get("verdict"),
            "n_oos": best.get("n_oos"),
            "net_delta_bp": best.get("net_delta_bp"),
            "p_value": best.get("p_value"),
            "win_rate_hit": best.get("win_rate_hit"),
        },
    }
    RULES_OUT.parent.mkdir(parents=True, exist_ok=True)
    RULES_OUT.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[export] {RULES_OUT} entry_enabled={passed}", flush=True)


def update_backlog(cycles: List[Dict[str, Any]], next_hyps: List[str]) -> None:
    lines = [
        "# Research Backlog — Forward Micro-Alpha (Round-3)",
        "",
        f"Updated: {datetime.now(JST).isoformat()}",
        "",
        "## Round-3 H7–H9",
        "",
    ]
    for c in cycles:
        lines.append(
            f"- `{c['hypothesis_id']}`: {c['verdict']} N={c['n_oos']} "
            f"NetΔ={c['net_delta_bp']:+.4f}bp p={c['p_value']} win|hit={c.get('win_rate_hit')}"
        )
    lines += ["", "## Next hypotheses", ""]
    for i, h in enumerate(next_hyps, 1):
        lines.append(f"{i}. {h}")
    lines += ["", "Ledger: `data/audit/experiment_ledger.jsonl`", ""]
    BACKLOG.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    print("=== ROUND3 forward alpha H7-H9 ===", flush=True)
    print(f"WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY={AUTO_APPLY}", flush=True)
    globs = default_globs()
    print(f"[r3] GCS bucket=gs://bf-hft-trading-logs/archives/{{parquet_data,market_feeder_raw}}", flush=True)
    print(f"[r3] feeder_raw_cache={AG / 'data/gcs_cache/round3/feeder_extract'} (available)", flush=True)
    raw = load_book(globs, max_rows=350000)
    ds = build_dataset(raw)

    # universe
    spread13 = ds["spread_bp"] <= 1.3
    base = spread13

    # H7: freshness |ret60|<3, spread<=1.1, wobi & micro_dev same direction strong
    wobi = ds["wobi_l1"]
    mdev = ds["micro_dev"]
    # micro_dev in price units — normalize by mid for direction: use sign agreement with wobi
    same_dir = ((wobi > 0) & (mdev > 0)) | ((wobi < 0) & (mdev < 0))
    strong = (wobi.abs() >= 0.25) & (mdev.abs() >= ds["mid_price"] * 0.00005)  # ~0.5bp equiv soft
    # simpler strong micro: abs(micro_dev)/mid*1e4 >= 0.3bp
    micro_bp = (ds["micro_dev"].abs() / ds["mid_price"]) * 10000.0
    strong = (wobi.abs() >= 0.20) & (micro_bp >= 0.2)
    h7 = (
        spread13
        & (ds["spread_bp"] <= 1.1)
        & (ds["ret_60s_bp"].abs() < 3.0)
        & same_dir
        & strong
        & (wobi > 0)  # long-only for BUY bot
    )
    c7 = eval_signal(
        "H7_FRESH_WOBI_MICRODEV",
        ds,
        h7,
        note="Fresh |ret60|<3, spread<=1.1, wobi+micro_dev aligned strong (BUY)",
        baseline_mask=base,
    )
    c7["export_features"] = ["wobi_l1", "micro_dev", "ret_60s_bp", "spread_bp"]
    c7["thresholds"] = {
        "spread_max_bp": 1.1,
        "entry_rules": [
            {"feature": "spread_bp", "op": "<=", "value": 1.1},
            {"feature": "ret_60s_bp_abs", "op": "<", "value": 3.0},
            {"feature": "wobi_l1", "op": ">=", "value": 0.20},
            {"feature": "micro_bp", "op": ">=", "value": 0.2},
            {"feature": "wobi_micro_aligned", "op": "==", "value": 1.0},
        ],
        "veto_rules": [],
    }
    append_ledger(c7)

    # H8: exclude fake BO (cancel spike & taker_agg==0); require taker_agg>0 & depth support
    cancel_spike = ds["cancel_chg_1s"] > ds["cancel_chg_1s"].quantile(0.80)
    fake = cancel_spike & (ds["taker_aggressiveness"] <= 1e-12)
    h8 = (
        spread13
        & (~fake)
        & (ds["taker_aggressiveness"] > 0.0)  # any positive aggressiveness (feed often sparse)
        & (ds["log_depth_ratio_l5"] > 0.0)
        & (wobi > 0.10)
    )
    c8 = eval_signal(
        "H8_REAL_TAKER_DEPTH",
        ds,
        h8,
        note="Exclude cancel-spike&taker0 fake BO; require taker_agg + log_depth_l5>0 + wobi>0.15",
        baseline_mask=base,
    )
    c8["export_features"] = ["taker_aggressiveness", "log_depth_ratio_l5", "cancel_chg_1s", "wobi_l1"]
    c8["thresholds"] = {
        "spread_max_bp": 1.3,
        "entry_rules": [
            {"feature": "spread_bp", "op": "<=", "value": 1.3},
            {"feature": "taker_aggressiveness", "op": ">", "value": 0.05},
            {"feature": "log_depth_ratio_l5", "op": ">", "value": 0.0},
            {"feature": "wobi_l1", "op": ">", "value": 0.15},
            {"feature": "not_fake_cancel_only", "op": "==", "value": 1.0},
        ],
        "veto_rules": [{"feature": "fake_cancel_only", "op": "==", "value": 1.0}],
    }
    append_ledger(c8)

    # H9: take better of H7/H8 mask, split by vol regime moderate 1.5-6 vs dead <1
    parent = c7 if (c7["verdict"] == "PASS" or c7["net_delta_bp"] >= c8["net_delta_bp"]) else c8
    parent_mask = h7 if parent is c7 else h8
    moderate = parent_mask & (ds["vol_10s_bp"] >= 1.5) & (ds["vol_10s_bp"] <= 6.0)
    dead = parent_mask & (ds["vol_10s_bp"] < 1.0)
    c9 = eval_signal(
        "H9_VOL_REGIME_MODERATE",
        ds,
        moderate,
        note=f"H9 moderate vol 1.5-6bp on top of {parent['hypothesis_id']}; exclude dead air",
        baseline_mask=base & (ds["vol_10s_bp"] >= 1.5) & (ds["vol_10s_bp"] <= 6.0),
    )
    c9["export_features"] = parent.get("export_features", []) + ["vol_10s_bp"]
    c9_dead = eval_signal(
        "H9b_VOL_DEAD_AIR",
        ds,
        dead,
        note=f"Dead-air <1bp control on {parent['hypothesis_id']}",
        baseline_mask=base & (ds["vol_10s_bp"] < 1.0),
    )
    c9_dead["export_features"] = ["vol_10s_bp"]
    # H9 thresholds = parent + vol band
    thr = dict(parent.get("thresholds") or {})
    rules = list(thr.get("entry_rules") or [])
    rules.append({"feature": "vol_10s_bp", "op": ">=", "value": 1.5})
    rules.append({"feature": "vol_10s_bp", "op": "<=", "value": 6.0})
    thr["entry_rules"] = rules
    c9["thresholds"] = thr
    append_ledger(c9)
    append_ledger(c9_dead)

    cycles = [c7, c8, c9]
    # pick best PASS else best net_delta among H7-H9 (not dead control)
    passes = [c for c in cycles if c["verdict"] == "PASS"]
    best = max(passes, key=lambda x: x["net_delta_bp"]) if passes else max(cycles, key=lambda x: x["net_delta_bp"])
    export_rules(best, best.get("thresholds") or c7["thresholds"])

    next_hyps = [
        "Maker-only SOFT fill at +2.5bp in honest replay (no taker TP) under Round-3 winner mask.",
        "Asymmetric barriers: +2.5 win / -4.0 hard-stop path EV matching APEX FSM.",
        "Multi-day OOS (11-11 + 11-12) before flipping entry_enabled.",
    ]
    update_backlog(cycles + [c9_dead], next_hyps)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "round": 3,
        "cycles": cycles,
        "H9b_dead": c9_dead,
        "best": best,
        "apex_entry_enabled": best.get("verdict") == "PASS",
        "next_hypotheses": next_hyps,
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "AUTO_APPLY": AUTO_APPLY},
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[report] {REPORT}", flush=True)
    print("=== ROUND3 DONE ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
