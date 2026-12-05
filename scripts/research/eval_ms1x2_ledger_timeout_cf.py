#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ledger counterfactual for MS1x2_PROT(_MLB) age>=90 TP bypass.

Read-only: unified_ledger + tape mids. No Go/LIVE/ledger writes.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.prot_normal_paired import leave_top_k_net_bp  # noqa: E402

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
SLIP = -1.5
LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
TAPE = ROOT / "data" / "mm_research" / "liveparity_tape"


def parse(s: str) -> datetime:
    dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return dt.astimezone(JST)


def score(
    rets: List[float], holds: List[float], slip0: List[float]
) -> Dict[str, Any]:
    if not rets:
        return {
            "N": 0,
            "median_bp": 0.0,
            "leave_top3_net_bp": 0.0,
            "PF": 0.0,
            "maxDD": 0.0,
            "sum_bp": 0.0,
            "avg_hold_s": 0.0,
            "slip0_rate": 0.0,
        }
    arr = np.array(rets, dtype=float)
    wins = float(arr[arr > 0].sum())
    losses = float(-arr[arr < 0].sum())
    pf = wins / losses if losses > 0 else (999.0 if wins > 0 else 0.0)
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min())
    return {
        "N": int(len(rets)),
        "median_bp": round(float(np.median(arr)), 4),
        "leave_top3_net_bp": round(float(leave_top_k_net_bp(rets, 3)), 4),
        "PF": round(float(pf), 4),
        "maxDD": round(dd, 4),
        "sum_bp": round(float(arr.sum()), 4),
        "avg_hold_s": round(float(np.mean(holds)), 4),
        "slip0_rate": round(float(np.mean(slip0)), 4),
    }


def oos_pass(m: Dict[str, Any]) -> bool:
    return (
        int(m["N"]) >= 30
        and float(m["leave_top3_net_bp"]) > 0
        and float(m["PF"]) > 1.2
    )


def build_mid_index(since_epoch: float) -> Dict[int, float]:
    mid_by_sec: Dict[int, float] = {}
    for fp in sorted(TAPE.rglob("*.jsonl")):
        with fp.open("r", encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                o = json.loads(line)
                ts = o.get("ts_jst")
                mid = float(o.get("mid") or 0.0)
                if not ts or mid <= 0:
                    continue
                t = parse(ts).timestamp()
                if t < since_epoch:
                    continue
                mid_by_sec[int(t)] = mid
    return mid_by_sec


def mid_at(mid_by_sec: Dict[int, float], epoch: float) -> Optional[float]:
    k = int(epoch)
    for d in range(0, 8):
        if k + d in mid_by_sec:
            return mid_by_sec[k + d]
        if k - d in mid_by_sec:
            return mid_by_sec[k - d]
    return None


def pnl(side: str, entry: float, exit_px: float) -> float:
    if side == "BUY":
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


def cross_px_for_close(pos_side: str, mid: float) -> float:
    # Match unified dryrun: slip_bp negative; SELL fill *= (1+slip/1e4); BUY *= (1-slip/1e4)
    if pos_side == "BUY":
        return mid * (1.0 + SLIP / 1e4)
    return mid * (1.0 - SLIP / 1e4)


def load_trades(strat: str, hours: Optional[float]) -> List[Dict[str, Any]]:
    now = datetime.now(JST)
    rows: List[Dict[str, Any]] = []
    with LEDGER.open("r", encoding="utf-8") as f:
        for line in f:
            o = json.loads(line)
            if o.get("sim_model") != "liveparity_v1" or o.get("strategy") != strat:
                continue
            ts = parse(o.get("time") or o.get("exit_time"))
            if hours is not None and ts < now - timedelta(hours=hours):
                continue
            rows.append(o)
    rows.sort(key=lambda o: parse(o.get("time") or o.get("exit_time")))
    return rows


def as_is(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    rets = [float(o["ret_bp"]) for o in rows]
    holds = [float(o.get("hold_s") or 0) for o in rows]
    slip0 = [
        1.0 if abs(float(o.get("exit_slip_bp") or 0)) < 1e-12 else 0.0 for o in rows
    ]
    return score(rets, holds, slip0)


def cf_strict90(
    rows: List[Dict[str, Any]], mid_by_sec: Dict[int, float]
) -> Tuple[Dict[str, Any], int, float]:
    rets: List[float] = []
    holds: List[float] = []
    slip0: List[float] = []
    n_cut = 0
    delta = 0.0
    for o in rows:
        side = str(o["side"])
        entry = float(o["entry_px"])
        hold = float(o.get("hold_s") or 0)
        orig = float(o["ret_bp"])
        et = parse(o["entry_time"]).timestamp()
        if hold > 90.0 + 1e-6:
            m = mid_at(mid_by_sec, et + 90.0)
            if m is None:
                rets.append(orig)
                holds.append(hold)
                slip0.append(
                    1.0 if abs(float(o.get("exit_slip_bp") or 0)) < 1e-12 else 0.0
                )
                continue
            xp = cross_px_for_close(side, m)
            new = pnl(side, entry, xp)
            rets.append(new)
            holds.append(90.0)
            slip0.append(0.0)
            n_cut += 1
            delta += new - orig
        else:
            rets.append(orig)
            holds.append(hold)
            slip0.append(
                1.0 if abs(float(o.get("exit_slip_bp") or 0)) < 1e-12 else 0.0
            )
    return score(rets, holds, slip0), n_cut, delta


def cf_trail(
    rows: List[Dict[str, Any]],
    mid_by_sec: Dict[int, float],
    arm: float,
    give: float,
) -> Dict[str, Any]:
    """For soft long TP (hold>90, slip0): realize trail floor via cross at exit time;
    compare to strict-90 cross and take the LIVE-feasible path.
    """
    rets: List[float] = []
    holds: List[float] = []
    slip0: List[float] = []
    for o in rows:
        side = str(o["side"])
        entry = float(o["entry_px"])
        hold = float(o.get("hold_s") or 0)
        orig = float(o["ret_bp"])
        mfe = float(o.get("mfe_bp") or orig)
        tag = str(o.get("exit_tag") or "")
        et = parse(o["entry_time"]).timestamp()
        soft_tp = (
            hold > 90.0
            and tag.startswith("TP")
            and abs(float(o.get("exit_slip_bp") or 0)) < 1e-12
        )
        if soft_tp:
            m90 = mid_at(mid_by_sec, et + 90.0)
            xt = parse(o.get("exit_time") or o["time"]).timestamp()
            mex = mid_at(mid_by_sec, xt) or m90
            if m90 is None or mex is None:
                rets.append(orig)
                holds.append(hold)
                slip0.append(1.0)
                continue
            floor = max(arm * 0.5, mfe - give)
            if side == "BUY":
                target = entry * (1.0 + floor / 1e4)
                xp = target * (1.0 + SLIP / 1e4)
            else:
                target = entry * (1.0 - floor / 1e4)
                xp = target * (1.0 - SLIP / 1e4)
            r_trail = pnl(side, entry, xp)
            r90 = pnl(side, entry, cross_px_for_close(side, m90))
            new = r_trail if r_trail > r90 else r90
            rets.append(new)
            holds.append(min(hold, 210.0))
            slip0.append(0.0)
        else:
            rets.append(orig)
            holds.append(hold)
            slip0.append(
                1.0 if abs(float(o.get("exit_slip_bp") or 0)) < 1e-12 else 0.0
            )
    return score(rets, holds, slip0)


def fmt(m: Dict[str, Any]) -> str:
    return (
        f"N={m['N']} med={m['median_bp']:+.3f} L3={m['leave_top3_net_bp']:+.2f} "
        f"PF={m['PF']:.3f} DD={m['maxDD']:+.2f} sum={m['sum_bp']:+.2f} "
        f"hold={m['avg_hold_s']:.1f} slip0={m['slip0_rate']:.2f}"
    )


def main() -> int:
    os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")
    now = datetime.now(JST)
    print("[mid-index] building 72h…", flush=True)
    mid_by_sec = build_mid_index(now.timestamp() - 72 * 3600)
    print(f"[mid-index] secs={len(mid_by_sec)}", flush=True)

    report: Dict[str, Any] = {
        "ts_jst": now.isoformat(),
        "method": "ledger_counterfactual_plus_tape_mid",
        "results": [],
    }

    for hours, lab in ((36.0, "36h"), (None, "all")):
        for strat in ("MS1x2_PROT_MLB", "MS1x2_PROT"):
            rows = load_trades(strat, hours)
            mid = len(rows) // 2
            splits = (("IS", rows[:mid]), ("OOS", rows[mid:]), ("ALL", rows))
            for split, sub in splits:
                a = as_is(sub)
                b, ncut, delta = cf_strict90(sub, mid_by_sec)
                c15 = cf_trail(sub, mid_by_sec, 1.5, 0.5)
                c25 = cf_trail(sub, mid_by_sec, 2.5, 1.0)
                rec = {
                    "strat": strat,
                    "window": lab,
                    "split": split,
                    "A_as_is": a,
                    "B_strict90": b,
                    "B_cut_n": ncut,
                    "B_delta_sum": round(delta, 4),
                    "C_trail_1.5_0.5": c15,
                    "C_trail_2.5_1.0": c25,
                }
                if split == "OOS":
                    rec["OOS_pass"] = {
                        "A": oos_pass(a),
                        "B": oos_pass(b),
                        "C15": oos_pass(c15),
                        "C25": oos_pass(c25),
                    }
                report["results"].append(rec)
                print(f"\n{strat} {lab} {split}", flush=True)
                print(f"  A_as_is        {fmt(a)}", flush=True)
                print(
                    f"  B_strict90     {fmt(b)}  cut_n={ncut} delta_sum={delta:+.2f}",
                    flush=True,
                )
                print(f"  C_trail1.5/0.5 {fmt(c15)}", flush=True)
                print(f"  C_trail2.5/1.0 {fmt(c25)}", flush=True)
                if split == "OOS":
                    print(f"  OOS_pass {rec['OOS_pass']}", flush=True)

    out = (
        ROOT
        / "data"
        / "mm_research"
        / "zerobase_entry_hypotheses"
        / "ms1x2_ledger_timeout_cf.json"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"OUT={out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
