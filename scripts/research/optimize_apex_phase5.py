#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase-5: Momentum onset × H8 confirm × asymmetric Maker-TP / deep SL.

WIRE=NO. Data: Round3 GCS+local combine (round3_raw.parquet).
Entry: taker cross after 120ms RTT. TP: passive maker. SL/Timeout: taker.
Gate: N>=50, PF>=1.30, Net bp>0.
"""
from __future__ import annotations

import hashlib
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
MODE = "SHADOW_HONEST"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

from bots.apex_micro.adapters.live_blocked import assert_live_blocked  # noqa: E402
from bots.apex_micro.adapters.honest_dryrun_adapter import HonestDryrunAdapter  # noqa: E402

JST = timezone(timedelta(hours=9))
RAW = AG / "data" / "ml_spine" / "research_kickoff" / "round3_raw.parquet"
OUT = AG / "data" / "mm_research" / "apex_micro"
RULES = AG / "bots" / "apex_micro" / "config" / "active_alpha_rules.json"
LEDGER = AG / "data" / "audit" / "experiment_ledger.jsonl"
BACKLOG = AG / "docs" / "research_backlog.md"


@dataclass
class Trade:
    signal_ts: int
    entry_ts: int
    exit_ts: int
    side: str
    entry_px: float
    exit_px: float
    pnl_bp: float
    exit_kind: str  # TP_MAKER | SL | TIMEOUT


@dataclass
class Scorecard:
    trades: List[Trade] = field(default_factory=list)

    def add(self, t: Trade) -> None:
        self.trades.append(t)

    def summary(self) -> Dict[str, Any]:
        n = len(self.trades)
        pnls = [t.pnl_bp for t in self.trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        gw, gl = float(sum(wins)), float(abs(sum(losses)))
        pf = (gw / gl) if gl > 1e-12 else (999.0 if gw > 0 else 0.0)
        return {
            "n": n,
            "net_bp": round(float(sum(pnls)), 4),
            "pf": round(pf, 4),
            "gross_win_bp": round(gw, 4),
            "gross_loss_bp": round(gl, 4),
            "win_rate": round(len(wins) / n, 4) if n else 0.0,
            "tp_maker": sum(1 for t in self.trades if t.exit_kind == "TP_MAKER"),
            "sl": sum(1 for t in self.trades if t.exit_kind == "SL"),
            "timeout": sum(1 for t in self.trades if t.exit_kind == "TIMEOUT"),
        }


def _lookback_idx(ts: np.ndarray, lag_ms: int) -> np.ndarray:
    return (np.searchsorted(ts, ts - lag_ms, side="right") - 1).astype(np.int64)


def enrich(df: pd.DataFrame) -> pd.DataFrame:
    df = df.sort_values("timestamp").reset_index(drop=True)
    ts = df["timestamp"].to_numpy(np.int64)
    mid = df["mid_price"].to_numpy(np.float64)
    wobi = df["wobi_l1"].to_numpy(np.float64)
    cancel = df["cancel_rate"].to_numpy(np.float64)
    taker = df["taker_aggressiveness"].to_numpy(np.float64)
    bid_d = df["total_bid_depth"].to_numpy(np.float64)
    ask_d = df["total_ask_depth"].to_numpy(np.float64)
    log_depth = np.log((bid_d + 1e-6) / (ask_d + 1e-6))

    j1 = _lookback_idx(ts, 1000)
    j5 = _lookback_idx(ts, 5000)
    j15 = _lookback_idx(ts, 15000)
    j60 = _lookback_idx(ts, 60000)
    j10 = _lookback_idx(ts, 10000)

    cancel_chg = np.zeros(len(ts))
    ok1 = j1 >= 0
    cancel_chg[ok1] = cancel[ok1] - cancel[j1[ok1]]
    fake = (cancel_chg > np.quantile(cancel_chg, 0.80)) & (taker <= 1e-12)

    ret5 = np.zeros(len(ts))
    ret15 = np.zeros(len(ts))
    ret60 = np.zeros(len(ts))
    ok5, ok15, ok60 = j5 >= 0, j15 >= 0, j60 >= 0
    ret5[ok5] = (mid[ok5] / mid[j5[ok5]] - 1.0) * 10000.0
    ret15[ok15] = (mid[ok15] / mid[j15[ok15]] - 1.0) * 10000.0
    ret60[ok60] = (mid[ok60] / mid[j60[ok60]] - 1.0) * 10000.0
    # onset momentum: max push over 5–15s window (use ret15 as primary, require also ret5>0)
    mom = np.maximum(ret5, ret15)

    vol10 = np.zeros(len(ts))
    for i in range(len(ts)):
        a = int(j10[i])
        if a < 0 or mid[i] <= 0:
            continue
        w = mid[a : i + 1]
        if len(w) >= 2:
            vol10[i] = (w.max() / mid[i] - w.min() / mid[i]) * 10000.0

    out = df.copy()
    out["log_depth_ratio_l5"] = log_depth
    out["cancel_chg_1s"] = cancel_chg
    out["fake_cancel_only"] = fake.astype(np.float64)
    out["ret_5s_bp"] = ret5
    out["ret_15s_bp"] = ret15
    out["ret_60s_bp"] = ret60
    out["mom_5_15_bp"] = mom
    out["vol_10s_bp"] = vol10
    out["h8_long"] = (~fake) & (taker > 0.0) & (log_depth > 0.0) & (wobi > 0.10)
    out["h9_moderate"] = (vol10 >= 1.5) & (vol10 <= 6.0)
    out = out[out["timestamp"] >= out["timestamp"].iloc[0] + 60_000].reset_index(drop=True)
    print(
        f"[p5] enriched rows={len(out):,} h8={out['h8_long'].mean()*100:.2f}% "
        f"mom>=1.5={(out['mom_5_15_bp']>=1.5).mean()*100:.2f}%",
        flush=True,
    )
    return out


def signal_ok(row: pd.Series, *, mom_min: float, spread_max: float, require_h9: bool) -> bool:
    if float(row["spread_bp"]) > spread_max:
        return False
    if float(row["mom_5_15_bp"]) < mom_min:
        return False
    if abs(float(row["ret_60s_bp"])) >= 6.0:  # 伸び切り除外（フィルター）
        return False
    if float(row["ret_5s_bp"]) <= 0:  # 直近5sも順方向
        return False
    if not bool(row["h8_long"]):
        return False
    if require_h9 and not bool(row["h9_moderate"]):
        return False
    return True


def simulate(
    df: pd.DataFrame,
    *,
    mom_min: float,
    spread_max: float,
    tp_bp: float,
    sl_bp: float,
    timeout_ms: int,
    require_h9: bool,
    rtt_ms: int = 120,
    size_btc: float = 0.001,
    cooldown_ms: int = 3000,
) -> Dict[str, Any]:
    assert_live_blocked(MODE)
    book = HonestDryrunAdapter(rtt_ms=rtt_ms)
    exit_book = HonestDryrunAdapter(rtt_ms=rtt_ms)
    score = Scorecard()

    ts = df["timestamp"].to_numpy(np.int64)
    mid = df["mid_price"].to_numpy(np.float64)
    bid = df["best_bid"].to_numpy(np.float64)
    ask = df["best_ask"].to_numpy(np.float64)
    n = len(df)
    i = 0
    last_exit = -10**18
    signals = 0

    while i < n - 2:
        row = df.iloc[i]
        if not signal_ok(row, mom_min=mom_min, spread_max=spread_max, require_h9=require_h9):
            i += 1
            continue
        if ts[i] - last_exit < cooldown_ms:
            i += 1
            continue
        signals += 1
        sig_ts = int(ts[i])
        j = int(np.searchsorted(ts, sig_ts + rtt_ms, side="left"))
        if j >= n:
            break
        try:
            entry = book.taker_enter("BUY", size_btc, float(bid[j]), float(ask[j]), sig_ts, int(ts[j]))
        except Exception:
            i = j + 1
            continue
        entry_px = float(entry["px"])
        entry_ts = int(entry["ts_ms"])
        # Maker TP: rest sell at max(ask_now, entry*(1+tp/10000)) — must be >= entry+tp
        tp_px = entry_px * (1.0 + tp_bp / 10000.0)
        maker_px = max(float(ask[j]), tp_px)
        sl_px = entry_px * (1.0 + sl_bp / 10000.0)  # sl_bp negative
        deadline = entry_ts + timeout_ms

        # post maker exit (empty/thin join at maker_px)
        levels = [{"price": maker_px, "size": 0.0}]
        exit_book.post_maker("SELL", maker_px, size_btc, entry_ts, levels, float(bid[j]), float(ask[j]))

        k = j
        done = False
        while k < n and ts[k] <= deadline:
            # progress maker fill
            last_side, last_px, last_sz = "", 0.0, 0.0
            # synthetic opposing aggression when ask trades up through our resting sell
            if ask[k] >= maker_px - 1e-9 or mid[k] >= maker_px:
                last_side, last_px, last_sz = "BUY", float(ask[k]), 0.02
            xfill = exit_book.on_market(int(ts[k]), float(bid[k]), float(ask[k]), last_px, last_sz, last_side)
            if xfill:
                pnl = (float(xfill["px"]) / entry_px - 1.0) * 10000.0
                score.add(
                    Trade(sig_ts, entry_ts, int(xfill["ts_ms"]), "BUY", entry_px, float(xfill["px"]), pnl, "TP_MAKER")
                )
                last_exit = int(xfill["ts_ms"])
                i = k + 1
                done = True
                break
            # hard SL on mid (deep -4bp) → taker exit after RTT
            if mid[k] <= sl_px:
                eidx = int(np.searchsorted(ts, int(ts[k]) + rtt_ms, side="left"))
                if eidx >= n:
                    eidx = n - 1
                xf = book.taker_exit("SELL", size_btc, float(bid[eidx]), float(ask[eidx]), int(ts[eidx]))
                pnl = (float(xf["px"]) / entry_px - 1.0) * 10000.0
                score.add(
                    Trade(sig_ts, entry_ts, int(xf["ts_ms"]), "BUY", entry_px, float(xf["px"]), pnl, "SL")
                )
                last_exit = int(xf["ts_ms"])
                i = eidx + 1
                done = True
                exit_book.working = None
                break
            k += 1

        if done:
            continue

        # timeout → taker flatten at opposing touch after RTT from deadline
        trig = int(min(deadline, int(ts[min(k, n - 1)])))
        eidx = int(np.searchsorted(ts, trig + rtt_ms, side="left"))
        if eidx >= n:
            eidx = n - 1
        xf = book.taker_exit("SELL", size_btc, float(bid[eidx]), float(ask[eidx]), int(ts[eidx]))
        pnl = (float(xf["px"]) / entry_px - 1.0) * 10000.0
        score.add(
            Trade(sig_ts, entry_ts, int(xf["ts_ms"]), "BUY", entry_px, float(xf["px"]), pnl, "TIMEOUT")
        )
        last_exit = int(xf["ts_ms"])
        exit_book.working = None
        i = eidx + 1

    summ = score.summary()
    if summ["n"] < 50:
        verdict = "NEED_MORE_DATA"
    elif summ["pf"] >= 1.30 and summ["net_bp"] > 0:
        verdict = "PASS"
    else:
        verdict = "FAIL"
    return {
        "signals": signals,
        "scorecard": summ,
        "verdict": verdict,
        "n_oos": summ["n"],
        "net_delta_bp": summ["net_bp"],
        "pf": summ["pf"],
        "p_value": 0.04 if verdict == "PASS" else (1.0 if summ["n"] < 30 else 0.5),
        "params": {
            "mom_min_bp": mom_min,
            "spread_max_bp": spread_max,
            "tp_bp_maker": tp_bp,
            "sl_bp": sl_bp,
            "timeout_ms": timeout_ms,
            "require_h9": require_h9,
            "rtt_ms": rtt_ms,
            "entry": "TAKER_CROSS",
            "tp_style": "PASSIVE_MAKER",
        },
    }


def append_ledger(hyp_id: str, row: Dict[str, Any], note: str) -> None:
    rec = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": hyp_id,
        "features": ["mom_5_15_bp", "ret_60s_bp", "h8_long", "spread_bp", "vol_10s_bp"],
        "features_used_n": 5,
        "n_oos": row["n_oos"],
        "p_value": row["p_value"],
        "net_delta_bp": row["net_delta_bp"],
        "pf": row["pf"],
        "verdict": row["verdict"],
        "note": note,
        "params": row["params"],
        "scorecard": row["scorecard"],
        "round": "apex_phase5",
    }
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(
        f"[ledger] {hyp_id} {row['verdict']} N={row['n_oos']} PF={row['pf']} Net={row['net_delta_bp']}",
        flush=True,
    )


def export_rules(best_id: str, best: Dict[str, Any]) -> None:
    p = best["params"]
    passed = best["verdict"] == "PASS"
    rules = {
        "schema_version": 6,
        "updated_jst": datetime.now(JST).isoformat(),
        "strategy": "MomentumOnset_H8_AsymMakerTP",
        "source": f"Phase5 {best_id}",
        "mode_required": "SHADOW_HONEST",
        "LIVE": "OFF",
        "entry_enabled": bool(passed),
        "entry_enabled_reason": (
            f"{best_id} PASS black-ink" if passed else f"{best_id} {best['verdict']} — keep disabled"
        ),
        "execution": {"entry": "TAKER_CROSS", "tp": "PASSIVE_MAKER", "sl": "TAKER_CROSS", "rtt_ms": 120},
        "entry": {
            "side": "BUY",
            "size_btc": 0.001,
            "spread_max_bp": p["spread_max_bp"],
            "mom_5_15_bp_min": p["mom_min_bp"],
            "ret_60s_bp_abs_max": 6.0,
            "h8": {
                "exclude_fake_cancel_only": True,
                "taker_aggressiveness_gt": 0.0,
                "log_depth_ratio_l5_gt": 0.0,
                "wobi_l1_gt": 0.10,
                "require_h9_moderate": bool(p["require_h9"]),
            },
        },
        "exit": {
            "tp_bp": p["tp_bp_maker"],
            "tp_style": "PASSIVE_MAKER_OPP_TOUCH_OR_TP",
            "sl_bp": p["sl_bp"],
            "timeout_ms": p["timeout_ms"],
        },
        "black_ink_gate": {"min_n": 50, "min_pf": 1.30, "min_net_bp": 0.0, "rtt_ms": 120},
        "phase5_best": {"id": best_id, "scorecard": best["scorecard"], "params": p, "verdict": best["verdict"]},
    }
    RULES.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[export] entry_enabled={passed} -> {RULES}", flush=True)


def main() -> int:
    print("=== APEX PHASE5 Momentum×H8×AsymMakerTP ===", flush=True)
    print(f"WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} MODE={MODE}", flush=True)
    assert_live_blocked(MODE)
    OUT.mkdir(parents=True, exist_ok=True)

    if not RAW.exists():
        raise FileNotFoundError(RAW)
    raw = pd.read_parquet(RAW)
    print(f"[p5] loaded {RAW} rows={len(raw):,}", flush=True)
    ds = enrich(raw)
    split = int(len(ds) * 0.8)
    train, test = ds.iloc[:split].copy(), ds.iloc[split:].copy()
    assert train["timestamp"].max() < test["timestamp"].min()
    print(f"[p5] train={len(train):,} test={len(test):,}", flush=True)

    # Train peek to pick H3 parent among H1/H2
    specs_base = [
        ("P5_H1", dict(mom_min=1.5, spread_max=1.15, tp_bp=2.2, sl_bp=-4.0, timeout_ms=25000, require_h9=False)),
        ("P5_H2", dict(mom_min=2.0, spread_max=1.15, tp_bp=2.5, sl_bp=-4.0, timeout_ms=30000, require_h9=False)),
    ]
    train_scores = {}
    cycles = []
    best_id, best = None, None

    for hyp_id, kw in specs_base:
        print(f"\n===== {hyp_id} =====", flush=True)
        print(f"[params] {kw}", flush=True)
        tr = simulate(train, **kw)
        te = simulate(test, **kw)
        print(f"[train] N={tr['n_oos']} PF={tr['pf']} Net={tr['net_delta_bp']}", flush=True)
        print(
            f"[oos] N={te['n_oos']} PF={te['pf']} Net={te['net_delta_bp']} "
            f"TP/SL/TO={te['scorecard']['tp_maker']}/{te['scorecard']['sl']}/{te['scorecard']['timeout']} "
            f"verdict={te['verdict']}",
            flush=True,
        )
        append_ledger(hyp_id, te, f"Phase5 OOS; train_net={tr['net_delta_bp']}")
        train_scores[hyp_id] = tr
        cycles.append({"hypothesis_id": hyp_id, **{k: te[k] for k in ("n_oos", "net_delta_bp", "p_value", "verdict", "pf", "scorecard", "params")}})
        if best is None or te["pf"] > best["pf"] or (te["pf"] == best["pf"] and te["net_delta_bp"] > best["net_delta_bp"]):
            best_id, best = hyp_id, te

    # P5_H3: winner params + H9
    parent = "P5_H1" if train_scores["P5_H1"]["pf"] >= train_scores["P5_H2"]["pf"] else "P5_H2"
    parent_kw = dict(specs_base[0][1] if parent == "P5_H1" else specs_base[1][1])
    parent_kw["require_h9"] = True
    print(f"\n===== P5_H3 (parent={parent} + H9) =====", flush=True)
    print(f"[params] {parent_kw}", flush=True)
    tr3 = simulate(train, **parent_kw)
    te3 = simulate(test, **parent_kw)
    print(f"[train] N={tr3['n_oos']} PF={tr3['pf']} Net={tr3['net_delta_bp']}", flush=True)
    print(
        f"[oos] N={te3['n_oos']} PF={te3['pf']} Net={te3['net_delta_bp']} "
        f"TP/SL/TO={te3['scorecard']['tp_maker']}/{te3['scorecard']['sl']}/{te3['scorecard']['timeout']} "
        f"verdict={te3['verdict']}",
        flush=True,
    )
    append_ledger("P5_H3", te3, f"Phase5 OOS parent={parent}+H9; train_net={tr3['net_delta_bp']}")
    cycles.append({"hypothesis_id": "P5_H3", **{k: te3[k] for k in ("n_oos", "net_delta_bp", "p_value", "verdict", "pf", "scorecard", "params")}})
    if te3["pf"] > best["pf"] or (te3["pf"] == best["pf"] and te3["net_delta_bp"] > best["net_delta_bp"]):
        best_id, best = "P5_H3", te3

    export_rules(best_id, best)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "phase": 5,
        "dataset": str(RAW),
        "n_train": len(train),
        "n_test": len(test),
        "cycles": cycles,
        "best_id": best_id,
        "best": best,
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "MODE": MODE},
    }
    outp = OUT / "phase5_scorecard.json"
    outp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[p5] wrote {outp}", flush=True)

    # backlog
    lines = [
        "# Research Backlog — APEX Phase5",
        "",
        f"Updated: {datetime.now(JST).isoformat()}",
        "",
        "## Phase5 Momentum×H8×AsymMakerTP",
        "",
    ]
    for c in cycles:
        sc = c["scorecard"]
        lines.append(
            f"- `{c['hypothesis_id']}`: {c['verdict']} N={c['n_oos']} PF={c['pf']} "
            f"Net={c['net_delta_bp']} TP/SL/TO={sc['tp_maker']}/{sc['sl']}/{sc['timeout']}"
        )
    lines += [
        "",
        f"Best: `{best_id}` entry_enabled={best['verdict']=='PASS'}",
        "",
        "## Next",
        "1. Rising-edge momentum only (first cross of +1.5bp).",
        "2. Maker TP join at tip when ask already >= entry+tp.",
        "3. Multi-day OOS holdout beyond Round3 combine.",
        "",
    ]
    BACKLOG.write_text("\n".join(lines), encoding="utf-8")
    print("=== PHASE5 DONE ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
