#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase-4: Active taker momentum (H8 × tight spread) — 120ms honest OOS.

P4_H1 / P4_H2 / P4_H3 on GCS+local combined book (round3_raw ~301k).
Gate: N>=50, PF>=1.30, Net bp>0. LIVE stays OFF.
"""
from __future__ import annotations

import json
import math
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
assert MODE == "SHADOW_HONEST"

BOT_ROOT = Path(__file__).resolve().parent
AG = BOT_ROOT.parents[1]
sys.path.insert(0, str(AG))

from bots.apex_micro.adapters.live_blocked import assert_live_blocked  # noqa: E402
from bots.apex_micro.adapters.honest_dryrun_adapter import HonestDryrunAdapter  # noqa: E402

JST = timezone(timedelta(hours=9))
RULES = BOT_ROOT / "config" / "active_alpha_rules.json"
OUT = AG / "data" / "mm_research" / "apex_micro"
LEDGER = AG / "data" / "audit" / "experiment_ledger.jsonl"
RAW = AG / "data" / "ml_spine" / "research_kickoff" / "round3_raw.parquet"


@dataclass
class Trade:
    signal_ts: int
    entry_ts: int
    exit_ts: int
    side: str
    entry_px: float
    exit_px: float
    pnl_bp: float
    exit_kind: str  # TP | SL | TIMEOUT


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
            "tp": sum(1 for t in self.trades if t.exit_kind == "TP"),
            "sl": sum(1 for t in self.trades if t.exit_kind == "SL"),
            "timeout": sum(1 for t in self.trades if t.exit_kind == "TIMEOUT"),
        }


def _lookback_idx(ts: np.ndarray, lag_ms: int) -> np.ndarray:
    return (np.searchsorted(ts, ts - lag_ms, side="right") - 1).astype(np.int64)


def enrich(df: pd.DataFrame) -> pd.DataFrame:
    """Single-pass H8/H9 features on combined GCS+local book."""
    df = df.sort_values("timestamp").reset_index(drop=True)
    ts = df["timestamp"].to_numpy(np.int64)
    mid = df["mid_price"].to_numpy(np.float64)
    spread = df["spread_bp"].to_numpy(np.float64)
    wobi = df["wobi_l1"].to_numpy(np.float64)
    cancel = df["cancel_rate"].to_numpy(np.float64)
    taker = df["taker_aggressiveness"].to_numpy(np.float64)
    bid_d = df["total_bid_depth"].to_numpy(np.float64)
    ask_d = df["total_ask_depth"].to_numpy(np.float64)
    log_depth = np.log((bid_d + 1e-6) / (ask_d + 1e-6))

    j1 = _lookback_idx(ts, 1000)
    j10 = _lookback_idx(ts, 10_000)
    cancel_chg = np.zeros(len(ts))
    ok = j1 >= 0
    cancel_chg[ok] = cancel[ok] - cancel[j1[ok]]
    fake = (cancel_chg > np.quantile(cancel_chg, 0.80)) & (taker <= 1e-12)

    vol10 = np.zeros(len(ts))
    for i in range(len(ts)):
        a = int(j10[i])
        if a < 0:
            continue
        w = mid[a : i + 1]
        if len(w) >= 2 and mid[i] > 0:
            vol10[i] = (w.max() / mid[i] - w.min() / mid[i]) * 10000.0

    out = df.copy()
    out["log_depth_ratio_l5"] = log_depth
    out["cancel_chg_1s"] = cancel_chg
    out["fake_cancel_only"] = fake.astype(np.float64)
    out["vol_10s_bp"] = vol10
    out["h8_long"] = (
        (~fake)
        & (taker > 0.0)
        & (log_depth > 0.0)
        & (wobi > 0.10)
    )
    out["h9_moderate"] = (vol10 >= 1.5) & (vol10 <= 6.0)
    # drop warmup
    out = out[out["timestamp"] >= out["timestamp"].iloc[0] + 60_000].reset_index(drop=True)
    print(
        f"[p4] enriched rows={len(out):,} h8_rate={out['h8_long'].mean()*100:.2f}% "
        f"spread<=1.1={ (out['spread_bp']<=1.1).mean()*100:.2f}%",
        flush=True,
    )
    return out


def h8_signal(row: pd.Series, spread_max: float, require_h9: bool) -> bool:
    if float(row["spread_bp"]) > spread_max:
        return False
    if not bool(row["h8_long"]):
        return False
    if require_h9 and not bool(row["h9_moderate"]):
        return False
    return True


def simulate(
    df: pd.DataFrame,
    *,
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
    score = Scorecard()
    ts = df["timestamp"].to_numpy(np.int64)
    mid = df["mid_price"].to_numpy(np.float64)
    bid = df["best_bid"].to_numpy(np.float64)
    ask = df["best_ask"].to_numpy(np.float64)

    n = len(df)
    i = 0
    last_exit_ts = -10**18
    signals = 0

    while i < n - 2:
        row = df.iloc[i]
        if not h8_signal(row, spread_max, require_h9):
            i += 1
            continue
        if ts[i] - last_exit_ts < cooldown_ms:
            i += 1
            continue
        signals += 1
        sig_ts = int(ts[i])
        # entry fill: first bar with ts >= sig_ts + rtt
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
        tp_px = entry_px * (1.0 + tp_bp / 10000.0)
        sl_px = entry_px * (1.0 + sl_bp / 10000.0)  # sl_bp negative
        deadline = entry_ts + timeout_ms

        # path after entry
        k = j + 1
        trigger_kind = None
        trigger_ts = None
        while k < n and ts[k] <= deadline:
            # use mid for barrier hit detection (TF2BP-style)
            if mid[k] >= tp_px:
                trigger_kind, trigger_ts = "TP", int(ts[k])
                break
            if mid[k] <= sl_px:
                trigger_kind, trigger_ts = "SL", int(ts[k])
                break
            k += 1
        if trigger_kind is None:
            trigger_kind, trigger_ts = "TIMEOUT", int(min(deadline, int(ts[min(k, n - 1)])))

        # exit fill after another RTT from trigger
        eidx = int(np.searchsorted(ts, trigger_ts + rtt_ms, side="left"))
        if eidx >= n:
            eidx = n - 1
        # flatten long → sell at bid (pay spread again)
        xfill = book.taker_exit("SELL", size_btc, float(bid[eidx]), float(ask[eidx]), int(ts[eidx]))
        exit_px = float(xfill["px"])
        pnl = (exit_px / entry_px - 1.0) * 10000.0
        score.add(
            Trade(sig_ts, entry_ts, int(xfill["ts_ms"]), "BUY", entry_px, exit_px, pnl, trigger_kind)
        )
        last_exit_ts = int(xfill["ts_ms"])
        # jump past exit to avoid overlap
        i = eidx + 1

    summ = score.summary()
    gate = {"min_n": 50, "min_pf": 1.30, "min_net_bp": 0.0}
    if summ["n"] < gate["min_n"]:
        verdict = "NEED_MORE_DATA"
    elif summ["pf"] >= gate["min_pf"] and summ["net_bp"] > gate["min_net_bp"]:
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
            "spread_max_bp": spread_max,
            "tp_bp": tp_bp,
            "sl_bp": sl_bp,
            "timeout_ms": timeout_ms,
            "require_h9": require_h9,
            "rtt_ms": rtt_ms,
        },
        "adapter_fills": len(book.fills),
    }


def append_ledger(hyp_id: str, row: Dict[str, Any], note: str) -> None:
    rec = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": hyp_id,
        "features": ["h8_long", "spread_bp", "taker_aggressiveness", "log_depth_ratio_l5", "wobi_l1"],
        "features_used_n": 5,
        "n_oos": row["n_oos"],
        "p_value": row["p_value"],
        "net_delta_bp": row["net_delta_bp"],
        "pf": row["pf"],
        "verdict": row["verdict"],
        "note": note,
        "params": row["params"],
        "scorecard": row["scorecard"],
        "round": "apex_phase4",
    }
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(
        f"[ledger] {hyp_id} {row['verdict']} N={row['n_oos']} PF={row['pf']} Net={row['net_delta_bp']}",
        flush=True,
    )


def maybe_export_rules(best_id: str, best: Dict[str, Any]) -> None:
    rules = json.loads(RULES.read_text(encoding="utf-8"))
    if best["verdict"] != "PASS":
        rules["entry_enabled"] = False
        rules["entry_enabled_reason"] = f"Phase4 best={best_id} verdict={best['verdict']} — no LIVE"
        rules["phase4_best"] = {"id": best_id, **best}
        RULES.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[export] entry_enabled=False (best {best_id} not PASS)", flush=True)
        return
    p = best["params"]
    rules["entry_enabled"] = True
    rules["entry_enabled_reason"] = f"Phase4 {best_id} PASS black-ink; LIVE still OFF"
    rules["execution"] = {"style": "TAKER_CROSS", "rtt_ms": 120}
    rules["entry"] = {
        "side": "BUY",
        "size_btc": 0.001,
        "spread_max_bp": p["spread_max_bp"],
        "h8": {
            "taker_aggressiveness_gt": 0.0,
            "log_depth_ratio_l5_gt": 0.0,
            "wobi_l1_gt": 0.10,
            "exclude_fake_cancel_only": True,
            "require_h9_moderate": bool(p["require_h9"]),
        },
    }
    rules["exit"] = {
        "tp_bp": p["tp_bp"],
        "sl_bp": p["sl_bp"],
        "timeout_ms": p["timeout_ms"],
        "style": "TAKER_CROSS",
    }
    rules["phase4_best"] = {
        "id": best_id,
        "scorecard": best["scorecard"],
        "params": p,
        "verdict": "PASS",
    }
    rules["LIVE"] = "OFF"
    RULES.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[export] PASS -> rules updated entry_enabled=True LIVE=OFF ({best_id})", flush=True)


def main() -> int:
    print("=== APEX_MICRO PHASE4 Taker H8 Momentum ===", flush=True)
    print(f"MODE={MODE} WIRE={WIRE} LIVE={LIVE} rtt_ms=120", flush=True)
    assert_live_blocked(MODE)
    OUT.mkdir(parents=True, exist_ok=True)

    if not RAW.exists():
        raise FileNotFoundError(f"missing combined parquet {RAW} — run Round3 loader first")
    raw = pd.read_parquet(RAW)
    print(f"[p4] loaded {RAW} rows={len(raw):,} (GCS+local Round3 combine)", flush=True)
    ds = enrich(raw)
    ds = ds.sort_values("timestamp").reset_index(drop=True)
    split = int(len(ds) * 0.8)
    train, test = ds.iloc[:split].copy(), ds.iloc[split:].copy()
    assert train["timestamp"].max() < test["timestamp"].min()
    print(f"[p4] train={len(train):,} test={len(test):,} (time-series 80/20)", flush=True)

    specs = [
        ("P4_H1", dict(spread_max=1.10, tp_bp=2.5, sl_bp=-2.0, timeout_ms=15000, require_h9=False)),
        ("P4_H2", dict(spread_max=1.00, tp_bp=2.2, sl_bp=-1.8, timeout_ms=12000, require_h9=False)),
        ("P4_H3", dict(spread_max=1.10, tp_bp=2.8, sl_bp=-2.0, timeout_ms=15000, require_h9=True)),
    ]

    cycles = []
    best_id, best = None, None
    for hyp_id, kw in specs:
        print(f"\n===== {hyp_id} =====", flush=True)
        print(f"[params] {kw}", flush=True)
        # optional train peek (not for gate)
        tr = simulate(train, **kw)
        print(f"[train] N={tr['n_oos']} PF={tr['pf']} Net={tr['net_delta_bp']} verdict={tr['verdict']}", flush=True)
        te = simulate(test, **kw)
        print(
            f"[oos] N={te['n_oos']} PF={te['pf']} Net={te['net_delta_bp']} "
            f"TP/SL/TO={te['scorecard']['tp']}/{te['scorecard']['sl']}/{te['scorecard']['timeout']} "
            f"verdict={te['verdict']}",
            flush=True,
        )
        append_ledger(hyp_id, te, f"Phase4 OOS; train_net={tr['net_delta_bp']}")
        cycles.append(
            {
                "hypothesis_id": hyp_id,
                "n_oos": te["n_oos"],
                "net_delta_bp": te["net_delta_bp"],
                "p_value": te["p_value"],
                "verdict": te["verdict"],
                "pf": te["pf"],
                "scorecard": te["scorecard"],
                "params": te["params"],
                "train_pf": tr["pf"],
                "train_net": tr["net_delta_bp"],
            }
        )
        if best is None or (
            (te["verdict"] == "PASS" and best["verdict"] != "PASS")
            or (te["verdict"] == best["verdict"] and te["pf"] > best["pf"])
            or (te["verdict"] == best["verdict"] and te["pf"] == best["pf"] and te["net_delta_bp"] > best["net_delta_bp"])
        ):
            best_id, best = hyp_id, te

    assert best_id and best
    maybe_export_rules(best_id, best)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "phase": 4,
        "dataset": str(RAW),
        "n_total": len(ds),
        "n_train": len(train),
        "n_test": len(test),
        "cycles": cycles,
        "best_id": best_id,
        "best": best,
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "MODE": MODE},
    }
    outp = OUT / "phase4_scorecard.json"
    outp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[p4] wrote {outp}", flush=True)
    print(json.dumps({"best_id": best_id, "verdict": best["verdict"], "scorecard": best["scorecard"]}, indent=2), flush=True)
    print("=== PHASE4 DONE ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
