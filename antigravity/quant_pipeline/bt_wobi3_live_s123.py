#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Replay Stage 1–3 on historical TF2B_WOBI3 LIVE data. WIRE=NO. No orders.

Stage 1: same LIVE entries, exit on first harvest / adverse print instead of VENUE_FLAT.
Stage 2: cancelled BUY posts that a later public SELL would have filled if held.
Stage 3: hourly bp vs 30–50 paper-match and 100 target.

No L2: wall-eaten / EXTEND_HOLD is not replayed. Harvest uses price path only.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

AG = Path("/home/azureuser/antigravity")
AUDIT = AG / "data" / "mm_research" / "tf2b_wobi3_live" / "audit.jsonl"
LEDGER = AG / "data" / "mm_research" / "tf2b_wobi3_live" / "paired_ledger.jsonl"
EXECS = AG / "data" / "market_feeder" / "executions.jsonl"
OUT = AG / "data" / "mm_research" / "tf2b_wobi3_live" / "bt_s123.json"

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 10, 28, 3, 9, 16, tzinfo=JST).timestamp()
T1 = datetime(2026, 10, 30, 8, 10, 20, tzinfo=JST).timestamp()
UPTIME_H = 46.64
ARTIFACT_TS = 1793315417.2674127
HARVEST_BP = 1.2
ADVERSE_BP = -1.8
GIVEBACK_PEAK = 2.5
GIVEBACK_DROP = 0.5
HOLD_EXTRAS = (5.0, 15.0, 30.0)
MIN_QUOTE_LIFE = 20.0


def parse_jst(s: str) -> float:
    s = str(s).replace(" JST", "")
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST).timestamp()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, JST).strftime("%Y-%m-%d %H:%M:%S")


def bp(exit_px: float, entry_px: float) -> float:
    if entry_px <= 0:
        return 0.0
    return (exit_px / entry_px - 1.0) * 1e4


def load_audit() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for line in AUDIT.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        try:
            r["_ts"] = parse_jst(r["ts"])
        except Exception:
            continue
        if T0 - 5 <= r["_ts"] <= T1 + 5:
            rows.append(r)
    rows.sort(key=lambda x: x["_ts"])
    return rows


def load_execs(t0: float, t1: float) -> List[Tuple[float, float, str]]:
    path: List[Tuple[float, float, str]] = []
    t0_ms = (t0 - 5) * 1000.0
    t1_ms = (t1 + 5) * 1000.0
    with EXECS.open(encoding="utf-8") as fp:
        for line in fp:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            wall = float(rec.get("wall_ms") or 0.0)
            if wall and (wall < t0_ms - 60_000 or wall > t1_ms + 60_000):
                continue
            for item in rec.get("rows") or []:
                px = float(item.get("price") or 0.0)
                if px <= 0:
                    continue
                ed = str(item.get("exec_date") or "")
                ts = wall / 1000.0 if wall else 0.0
                if ed:
                    try:
                        ts = datetime.fromisoformat(ed.replace("Z", "+00:00")).timestamp()
                    except ValueError:
                        pass
                if ts < t0 - 2 or ts > t1 + 2:
                    continue
                path.append((ts, px, str(item.get("side") or "").upper()))
    path.sort(key=lambda x: x[0])
    return path


def slice_path(
    path: List[Tuple[float, float, str]], t0: float, t1: float
) -> List[Tuple[float, float, str]]:
    out: List[Tuple[float, float, str]] = []
    for ts, px, side in path:
        if ts < t0:
            continue
        if ts > t1:
            break
        out.append((ts, px, side))
    return out


def replay_exit(
    entry_px: float,
    path: List[Tuple[float, float, str]],
    fallback_ts: float,
    fallback_px: float,
    conservative: bool,
) -> Dict[str, Any]:
    peak = 0.0
    for ts, px, side in path:
        u = bp(px, entry_px)
        if u > peak:
            peak = u
        harvest_ok = (not conservative) or side == "BUY"
        adverse_ok = (not conservative) or side == "SELL"
        if u <= ADVERSE_BP and adverse_ok:
            return {"tag": "ADVERSE_CUT", "ts": ts, "px": px, "pnl_bp": round(u, 2), "early": True}
        if u >= HARVEST_BP and harvest_ok:
            return {"tag": "FAST_HARVEST", "ts": ts, "px": px, "pnl_bp": round(u, 2), "early": True}
        if peak >= GIVEBACK_PEAK and (peak - u) >= GIVEBACK_DROP and harvest_ok:
            return {"tag": "PEAK_GIVEBACK", "ts": ts, "px": px, "pnl_bp": round(u, 2), "early": True}
    u = bp(fallback_px, entry_px)
    return {
        "tag": "ACTUAL_EXIT",
        "ts": fallback_ts,
        "px": fallback_px,
        "pnl_bp": round(u, 2),
        "early": False,
    }


def reconstruct_trades(audit: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    trades: List[Dict[str, Any]] = []
    open_buy: Optional[Dict[str, Any]] = None
    for r in audit:
        if r.get("event") != "FILL":
            continue
        side = str(r.get("side") or "").upper()
        if side == "BUY":
            open_buy = r
        elif side == "SELL" and open_buy is not None:
            trades.append(
                {
                    "entry_ts": float(open_buy["_ts"]),
                    "entry_px": float(open_buy.get("px") or 0.0),
                    "exit_ts": float(r["_ts"]),
                    "exit_px": float(r.get("px") or 0.0),
                    "entry_id": open_buy.get("id"),
                    "exit_id": r.get("id"),
                    "artifact": False,
                }
            )
            open_buy = None
    return [t for t in trades if t["entry_px"] > 0 and t["exit_px"] > 0]


def stats(pnls: List[float]) -> Dict[str, float]:
    n = len(pnls)
    if n == 0:
        return {"n": 0, "wins": 0, "win_pct": 0.0, "pnl_bp": 0.0, "ev_bp": 0.0, "bp_per_h": 0.0}
    wins = sum(1 for x in pnls if x > 0)
    s = sum(pnls)
    return {
        "n": n,
        "wins": wins,
        "win_pct": round(100.0 * wins / n, 1),
        "pnl_bp": round(s, 2),
        "ev_bp": round(s / n, 3),
        "bp_per_h": round(s / UPTIME_H, 2),
    }


def occupied(trades: List[Dict[str, Any]], ts: float) -> bool:
    for t in trades:
        if t["entry_ts"] <= ts <= t["exit_ts"]:
            return True
    return False


def main() -> int:
    audit = load_audit()
    trades = reconstruct_trades(audit)
    print(f"audit={len(audit)} live_fill_pairs={len(trades)}")
    path = load_execs(T0, T1)
    print(f"execs in window={len(path)}")

    baseline_pnls = [bp(t["exit_px"], t["entry_px"]) for t in trades]
    s1_opt: List[Dict[str, Any]] = []
    s1_con: List[Dict[str, Any]] = []
    for t in trades:
        seg = slice_path(path, t["entry_ts"], t["exit_ts"])
        s1_opt.append(replay_exit(t["entry_px"], seg, t["exit_ts"], t["exit_px"], False))
        s1_con.append(replay_exit(t["entry_px"], seg, t["exit_ts"], t["exit_px"], True))

    s1_opt_pnls = [x["pnl_bp"] for x in s1_opt]
    s1_con_pnls = [x["pnl_bp"] for x in s1_con]
    s1_opt_early = sum(1 for x in s1_opt if x["early"])
    s1_con_early = sum(1 for x in s1_con if x["early"])
    s1_opt_tags: Dict[str, int] = defaultdict(int)
    for x in s1_opt:
        s1_opt_tags[x["tag"]] += 1
    s1_con_tags: Dict[str, int] = defaultdict(int)
    for x in s1_con:
        s1_con_tags[x["tag"]] += 1

    # Stage 2: cancelled BUY posts
    posts: Dict[str, Dict[str, Any]] = {}
    cancels: Dict[str, Dict[str, Any]] = {}
    filled_ids = set()
    last_cancel_all = 0.0
    for r in audit:
        ev = r.get("event")
        oid = str(r.get("id") or "")
        if ev == "ORDER_POSTED" and str(r.get("side") or "").upper() == "BUY" and oid:
            posts[oid] = r
        elif ev == "CANCEL" and oid:
            cancels[oid] = r
        elif ev == "CANCEL_ALL":
            last_cancel_all = float(r["_ts"])
            for pid, p in posts.items():
                if pid not in cancels and pid not in filled_ids and float(p["_ts"]) <= last_cancel_all:
                    cancels[pid] = {"_ts": last_cancel_all, "where": "cancel_all", "id": pid}
        elif ev == "FILL" and oid:
            filled_ids.add(oid)

    cancelled_buys = []
    for oid, p in posts.items():
        if oid in filled_ids:
            continue
        c = cancels.get(oid)
        if not c:
            continue
        cancelled_buys.append(
            {
                "id": oid,
                "post_ts": float(p["_ts"]),
                "cancel_ts": float(c["_ts"]),
                "px": float(p.get("px") or 0.0),
                "where": str(c.get("where") or ""),
                "life": float(c["_ts"]) - float(p["_ts"]),
            }
        )

    def extra_fills(extra_sec: float, use_min_life: bool) -> List[Dict[str, Any]]:
        extras: List[Dict[str, Any]] = []
        busy: List[Tuple[float, float]] = [(t["entry_ts"], t["exit_ts"]) for t in trades]
        for q in cancelled_buys:
            if q["px"] <= 0:
                continue
            start = q["cancel_ts"]
            end = q["cancel_ts"] + extra_sec
            if use_min_life:
                end = max(end, q["post_ts"] + MIN_QUOTE_LIFE)
            if end <= start:
                continue
            if any(a <= start <= b or a <= end <= b or (start <= a and end >= b) for a, b in busy):
                continue
            hit = None
            for ts, px, side in slice_path(path, start, end):
                if side == "SELL" and px <= q["px"] + 1e-9:
                    hit = (ts, px)
                    break
            if hit is None:
                continue
            fill_ts, fill_px = hit
            # exit window: up to 3 minutes or next live occupancy
            exit_limit = fill_ts + 180.0
            for a, _b in busy:
                if a > fill_ts:
                    exit_limit = min(exit_limit, a)
                    break
            seg = slice_path(path, fill_ts, exit_limit)
            ex = replay_exit(fill_px, seg, exit_limit, seg[-1][1] if seg else fill_px, True)
            extras.append(
                {
                    "entry_ts": fill_ts,
                    "entry_px": fill_px,
                    "exit_ts": ex["ts"],
                    "pnl_bp": ex["pnl_bp"],
                    "tag": ex["tag"],
                    "where": q["where"],
                    "quote_px": q["px"],
                }
            )
            busy.append((fill_ts, float(ex["ts"])))
            busy.sort()
        return extras

    s2 = {}
    for extra in HOLD_EXTRAS:
        rows = extra_fills(extra, use_min_life=False)
        s2[f"hold+{int(extra)}s"] = {
            "fills": len(rows),
            "stats": stats([r["pnl_bp"] for r in rows]),
            "tags": dict(defaultdict(int, {k: sum(1 for r in rows if r["tag"] == k) for k in {x["tag"] for x in rows}})),
        }
    minlife_rows = extra_fills(0.0, use_min_life=True)
    s2["min_quote_20s"] = {
        "fills": len(minlife_rows),
        "stats": stats([r["pnl_bp"] for r in minlife_rows]),
    }

    # Combined: S1 conservative on live entries + min-quote extras
    s1s2_pnls = list(s1_con_pnls) + [r["pnl_bp"] for r in minlife_rows]
    s1s2_opt = extra_fills(15.0, use_min_life=True)
    s1s2_opt_pnls = list(s1_opt_pnls) + [r["pnl_bp"] for r in s1s2_opt]

    # cancel where mix
    where_c: Dict[str, int] = defaultdict(int)
    for q in cancelled_buys:
        where_c[q["where"] or "unknown"] += 1
    life_lt20 = sum(1 for q in cancelled_buys if q["life"] < MIN_QUOTE_LIFE)

    out = {
        "window": "2026-10-28 03:09 – 2026-10-30 08:10 JST",
        "uptime_h": UPTIME_H,
        "assumptions": {
            "harvest_bp": HARVEST_BP,
            "adverse_bp": ADVERSE_BP,
            "no_l2_extend_hold": True,
            "conservative_fill": "BUY print to harvest / SELL print to cut or to fill a resting bid",
            "optimistic_fill": "any print through the threshold",
            "one_lot": True,
            "artifact_excluded": True,
        },
        "coverage": {
            "audit_events": len(audit),
            "public_prints": len(path),
            "live_fill_pairs": len(trades),
            "cancelled_buy_posts": len(cancelled_buys),
            "cancels_life_lt_20s": life_lt20,
            "cancel_where": dict(where_c),
        },
        "baseline_live": stats(baseline_pnls),
        "stage1_optimistic": {**stats(s1_opt_pnls), "early": s1_opt_early, "tags": dict(s1_opt_tags)},
        "stage1_conservative": {**stats(s1_con_pnls), "early": s1_con_early, "tags": dict(s1_con_tags)},
        "stage2": s2,
        "stage1_plus_2_conservative_minlife": stats(s1s2_pnls),
        "stage1_plus_2_optimistic_plus15s": stats(s1s2_opt_pnls),
        "targets": {"paper_match_lo": 30.0, "paper_match_hi": 50.0, "stretch": 100.0},
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
