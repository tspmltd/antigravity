#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline join: Alpha SHADOW settled RTs ↔ Runtime100 settled RTs (bp).

Governance:
  WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY=OFF AUTO_APPLY_LIVE=False
  ledger_append=False (USER_LOCK)
  Does NOT touch feeder / RT100 / Alpha PIDs
  Does NOT modify LUTs / PEG_v3|v4

Purpose (ALPHA-METRIC-INV-001 follow-through):
  Same calendar window, strategy-level settled round-trips only.
  Not Discord comparison_valid; not fixed-lot hour dump.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"
assert AUTO_APPLY_LIVE is False

ROOT = Path(__file__).resolve().parents[2]
ALPHA_RES = Path("/home/azureuser/gapcore-platform-alpha/logs/shadow/resident")
RT_LB = ROOT / "data" / "live" / "unified_shadow" / "lane_b_events.jsonl"
RT_TF = ROOT / "data" / "live" / "unified_shadow" / "runtime100_intents.jsonl"
OUT = ROOT / "data" / "research" / "signal_interaction"

JST = timezone(timedelta(hours=9))
LOT_BTC = 0.001
JOIN_TOL_S = 120.0  # exit-time match tolerance
LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")

# Strategies to compare (Alpha portfolio ↔ RT100 sleeves where present)
COMPARE_SIDS = [
    "P1_MS1_CSR521",
    "P2_VR1_3STATE",
    "TF_OVERHEAT_STALL_900",
    "TF_BREAKOUT_FLOW_EV_900",
    "TF_TAKER_TREND_VR20_IMB85_120",
    "MS1x2_PROT_MODEL_D",
]


def assert_no_leak(cols: Sequence[str]) -> None:
    for c in cols:
        for p in LEAK_PREFIXES:
            assert not str(c).lower().startswith(p), f"LEAK:{c}"


def parse_ts(s: Any) -> Optional[datetime]:
    if s is None:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(JST)
    except Exception:
        return None


def jpy_delta_to_bp(delta_jpy: float, ref_px: float, qty_btc: float = LOT_BTC) -> float:
    notional = float(ref_px) * float(qty_btc)
    if notional <= 0:
        return float("nan")
    return float(delta_jpy) / notional * 1e4


def px_pnl_bp(side: str, entry: float, exit_px: float) -> float:
    if entry <= 0 or exit_px <= 0:
        return float("nan")
    if side.upper() in ("BUY", "LONG", "+"):
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


@dataclass
class SettledRT:
    source: str  # alpha | rt100_lb | rt100_tf
    strategy_id: str
    side: str
    entry_ts: float
    exit_ts: float
    entry_px: float
    exit_px: float
    pnl_bp: float
    qty_btc: float = LOT_BTC
    exit_reason: str = ""
    session_id: str = ""
    hold_s: float = 0.0
    match_key: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


def load_alpha_settled(since: Optional[datetime] = None, until: Optional[datetime] = None) -> List[SettledRT]:
    """Rebuild settled RTs from virtual_fill position state machine."""
    fills: List[dict] = []
    for f in sorted(ALPHA_RES.glob("events.jsonl*"), key=lambda p: p.stat().st_mtime):
        for line in f.open():
            try:
                e = json.loads(line)
            except Exception:
                continue
            if e.get("event") != "virtual_fill" or e.get("applied") is False:
                continue
            fills.append(e)
    fills.sort(key=lambda e: e.get("ts") or "")

    open_pos: Dict[str, Dict[str, Any]] = {}
    out: List[SettledRT] = []
    for e in fills:
        ts = parse_ts(e.get("ts"))
        if ts is None:
            continue
        if since and ts < since:
            continue
        if until and ts > until:
            continue
        sid = str(e.get("strategy_id") or "")
        if not sid:
            continue
        actual = int(e.get("actual") or 0)
        px = float(e.get("fill_price") or 0)
        qty_lots = abs(int(e.get("qty_lots") or 1))
        qty = qty_lots * LOT_BTC
        tsf = ts.timestamp()
        cum = float(e.get("realized_pnl_jpy_virtual") or 0.0)
        sess = str(e.get("session_id") or "")

        st = open_pos.get(sid)
        if st is None:
            if actual == 0:
                continue
            open_pos[sid] = {
                "side": "BUY" if actual > 0 else "SELL",
                "entry_ts": tsf,
                "entry_px": px,
                "entry_cum": cum,
                "signed": actual,
                "session_id": sess,
            }
            continue

        # still open / increased
        if actual != 0 and (actual > 0) == (st["signed"] > 0):
            # same direction — update entry px as VWAP-ish last (lot=1 typical)
            st["signed"] = actual
            continue

        # flatten or flip → close prior
        side = st["side"]
        entry_px = float(st["entry_px"])
        # Prefer price-path bp; also record JPY cum delta
        bp_px = px_pnl_bp(side, entry_px, px)
        delta_jpy = cum - float(st["entry_cum"])
        bp_jpy = jpy_delta_to_bp(delta_jpy, px if px > 0 else entry_px, qty)
        # Use price-path when finite; else JPY conversion
        bp = bp_px if bp_px == bp_px else bp_jpy
        out.append(
            SettledRT(
                source="alpha",
                strategy_id=sid,
                side=side,
                entry_ts=float(st["entry_ts"]),
                exit_ts=tsf,
                entry_px=entry_px,
                exit_px=px,
                pnl_bp=float(bp),
                qty_btc=qty,
                exit_reason="POS_FLAT_OR_FLIP",
                session_id=str(st.get("session_id") or sess),
                hold_s=tsf - float(st["entry_ts"]),
            )
        )
        if actual == 0:
            open_pos.pop(sid, None)
        else:
            open_pos[sid] = {
                "side": "BUY" if actual > 0 else "SELL",
                "entry_ts": tsf,
                "entry_px": px,
                "entry_cum": cum,
                "signed": actual,
                "session_id": sess,
            }
    return out


def load_rt100_lane_b(since: Optional[datetime] = None, until: Optional[datetime] = None) -> List[SettledRT]:
    out: List[SettledRT] = []
    if not RT_LB.exists():
        return out
    for line in RT_LB.open():
        try:
            e = json.loads(line)
        except Exception:
            continue
        if e.get("event") != "FILL_EXIT":
            continue
        ts = parse_ts(e.get("ts_jst"))
        if ts is None:
            continue
        if since and ts < since:
            continue
        if until and ts > until:
            continue
        sid = str(e.get("strategy_id") or "")
        side = str(e.get("side") or "")
        exit_ts = ts.timestamp()
        hold = float(e.get("hold_sec") or 0)
        raw_entry = float(e.get("entry_ts") or 0)
        # Prefer hold-derived entry; raw entry_ts may be sock-local / non-unix
        if hold > 0:
            entry_ts = exit_ts - hold
        elif 1e9 < raw_entry < 1e12:
            entry_ts = raw_entry
        else:
            entry_ts = exit_ts
        out.append(
            SettledRT(
                source="rt100_lb",
                strategy_id=sid,
                side=side,
                entry_ts=entry_ts,
                exit_ts=exit_ts,
                entry_px=float(e.get("entry_px") or 0),
                exit_px=float(e.get("exit_px") or 0),
                pnl_bp=float(e.get("pnl_bp") or 0),
                exit_reason=str(e.get("exit_reason") or ""),
                hold_s=hold,
            )
        )
    return out


def load_rt100_tf(since: Optional[datetime] = None, until: Optional[datetime] = None) -> List[SettledRT]:
    """Reconstruct TF settled RTs from runtime100_intents per_strategy flat transitions."""
    if not RT_TF.exists():
        return []
    sid_set = {s for s in COMPARE_SIDS if s.startswith("TF_")}
    open_ep: Dict[str, Dict[str, Any]] = {}
    out: List[SettledRT] = []
    with RT_TF.open() as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except Exception:
                continue
            ts = parse_ts(r.get("ts_jst"))
            if ts is None:
                continue
            if since and ts < since:
                continue
            if until and ts > until:
                continue
            tsf = ts.timestamp()
            ps = r.get("per_strategy") or {}
            intents = r.get("intents") or []
            for sid in sid_set:
                v = float(ps.get(sid) or 0.0)
                if abs(v) > 5e-4:
                    if sid not in open_ep:
                        side = "BUY" if v > 0 else "SELL"
                        px = None
                        for it in intents:
                            if it.get("strategy_id") == sid:
                                if it.get("side"):
                                    side = str(it.get("side"))
                                if it.get("limit_price") is not None:
                                    px = float(it.get("limit_price"))
                        open_ep[sid] = {
                            "side": side,
                            "entry_ts": tsf,
                            "entry_px": px,
                            "last_px": px,
                        }
                    else:
                        for it in intents:
                            if it.get("strategy_id") == sid and it.get("limit_price") is not None:
                                open_ep[sid]["last_px"] = float(it.get("limit_price"))
                elif sid in open_ep:
                    ep = open_ep.pop(sid)
                    exr = ""
                    exit_px = None
                    for it in intents:
                        if it.get("strategy_id") == sid and str(it.get("reason", "")).startswith("EXIT"):
                            exr = str(it.get("reason"))
                            if it.get("limit_price") is not None:
                                exit_px = float(it.get("limit_price"))
                    e_px = float(ep.get("entry_px") or ep.get("last_px") or 0)
                    x_px = float(exit_px or ep.get("last_px") or 0)
                    bp = px_pnl_bp(ep["side"], e_px, x_px)
                    out.append(
                        SettledRT(
                            source="rt100_tf",
                            strategy_id=sid,
                            side=str(ep["side"]),
                            entry_ts=float(ep["entry_ts"]),
                            exit_ts=tsf,
                            entry_px=e_px,
                            exit_px=x_px,
                            pnl_bp=float(bp) if bp == bp else 0.0,
                            exit_reason=exr or "FLAT_TRANSITION",
                            hold_s=tsf - float(ep["entry_ts"]),
                        )
                    )
    return out


def join_trades(
    alpha: List[SettledRT],
    rt: List[SettledRT],
    *,
    tol_s: float = JOIN_TOL_S,
) -> Dict[str, Any]:
    """Greedy match by strategy_id + side + nearest exit_ts within tol."""
    rt_by: Dict[Tuple[str, str], List[SettledRT]] = defaultdict(list)
    for r in rt:
        rt_by[(r.strategy_id, r.side.upper())].append(r)
    for k in rt_by:
        rt_by[k].sort(key=lambda x: x.exit_ts)

    used = set()
    matched = []
    unmatched_alpha = []
    for a in sorted(alpha, key=lambda x: x.exit_ts):
        key = (a.strategy_id, a.side.upper())
        cands = rt_by.get(key) or []
        best_i = None
        best_dt = 1e18
        for i, r in enumerate(cands):
            if id(r) in used:
                continue
            dt = abs(r.exit_ts - a.exit_ts)
            if dt < best_dt:
                best_dt = dt
                best_i = i
        if best_i is None or best_dt > tol_s:
            unmatched_alpha.append(a)
            continue
        r = cands[best_i]
        used.add(id(r))
        matched.append(
            {
                "strategy_id": a.strategy_id,
                "side": a.side,
                "alpha_exit_ts": a.exit_ts,
                "rt_exit_ts": r.exit_ts,
                "dt_exit_s": round(best_dt, 3),
                "alpha_pnl_bp": round(a.pnl_bp, 4),
                "rt_pnl_bp": round(r.pnl_bp, 4),
                "delta_bp": round(a.pnl_bp - r.pnl_bp, 4),
                "alpha_entry_px": a.entry_px,
                "rt_entry_px": r.entry_px,
                "alpha_exit_px": a.exit_px,
                "rt_exit_px": r.exit_px,
                "rt_source": r.source,
                "alpha_hold_s": round(a.hold_s, 3),
                "rt_hold_s": round(r.hold_s, 3),
                "rt_exit_reason": r.exit_reason,
            }
        )

    unmatched_rt = [r for r in rt if id(r) not in used]
    return {
        "matched": matched,
        "unmatched_alpha_n": len(unmatched_alpha),
        "unmatched_rt_n": len(unmatched_rt),
        "unmatched_alpha": [x.as_dict() for x in unmatched_alpha[:50]],
        "unmatched_rt": [x.as_dict() for x in unmatched_rt[:50]],
    }


def nearest_exit_dt_s(alpha: List[SettledRT], rt: List[SettledRT], *, same_side: bool) -> Optional[float]:
    """Min |exit_a - exit_r| across pairs (optionally same side). Diagnostic only."""
    best: Optional[float] = None
    for a in alpha:
        for r in rt:
            if same_side and a.side.upper() != r.side.upper():
                continue
            dt = abs(a.exit_ts - r.exit_ts)
            if best is None or dt < best:
                best = dt
    return best


def summarize(joined: Dict[str, Any], alpha: List[SettledRT], rt: List[SettledRT]) -> Dict[str, Any]:
    by_sid: Dict[str, Any] = {}
    for sid in COMPARE_SIDS:
        a_rows = [x for x in alpha if x.strategy_id == sid]
        r_rows = [x for x in rt if x.strategy_id == sid]
        a_n = len(a_rows)
        r_n = len(r_rows)
        m = [x for x in joined["matched"] if x["strategy_id"] == sid]
        deltas = [float(x["delta_bp"]) for x in m]
        by_sid[sid] = {
            "alpha_n": a_n,
            "rt_n": r_n,
            "matched_n": len(m),
            "match_rate_alpha": round(len(m) / a_n, 4) if a_n else None,
            "sum_alpha_bp": round(sum(x.pnl_bp for x in a_rows), 4),
            "sum_rt_bp": round(sum(x.pnl_bp for x in r_rows), 4),
            "sum_delta_bp_matched": round(sum(deltas), 4) if deltas else None,
            "median_delta_bp": round(float(sorted(deltas)[len(deltas) // 2]), 4) if deltas else None,
            "min_exit_dt_same_side_s": (
                round(nearest_exit_dt_s(a_rows, r_rows, same_side=True), 3)
                if a_rows and r_rows
                else None
            ),
            "min_exit_dt_any_side_s": (
                round(nearest_exit_dt_s(a_rows, r_rows, same_side=False), 3)
                if a_rows and r_rows
                else None
            ),
            "verdict": (
                "NEED_MORE_DATA"
                if a_n < 5 and r_n < 5
                else (
                    "INSUFFICIENT_OVERLAP"
                    if len(m) < 5
                    else ("ALIGNED_TIGHT" if deltas and abs(sum(deltas)) < 5.0 else "GAP_PRESENT")
                )
            ),
        }
    return by_sid


def main() -> int:
    t0 = time.time()
    assert_no_leak(["micro_dev"])
    until = datetime.now(JST)
    since = until - timedelta(hours=48)

    alpha = [x for x in load_alpha_settled(since, until) if x.strategy_id in COMPARE_SIDS]
    lb = load_rt100_lane_b(since, until)
    tf = load_rt100_tf(since, until)
    rt = [x for x in (lb + tf) if x.strategy_id in COMPARE_SIDS]

    joined = join_trades(alpha, rt, tol_s=JOIN_TOL_S)
    by_sid = summarize(joined, alpha, rt)

    cov = {
        "window_jst": {"since": since.isoformat(), "until": until.isoformat()},
        "alpha_path": str(ALPHA_RES),
        "rt_lane_b_path": str(RT_LB),
        "rt_tf_path": str(RT_TF),
        "alpha_n": len(alpha),
        "rt_n": len(rt),
        "rt_lb_n": len(lb),
        "rt_tf_n": len(tf),
        "join_tol_s": JOIN_TOL_S,
        "note": (
            "Alpha uses dryrun feeder sock; RT100 uses shadow sock — feeds may differ. "
            "ModelD may be Alpha-only (INSUFFICIENT RT counterpart). "
            "TF RT PnL reconstructed from intent flat transitions (limit px proxy)."
        ),
        "alpha_by_sid": dict(Counter(x.strategy_id for x in alpha)),
        "rt_by_sid": dict(Counter(x.strategy_id for x in rt)),
    }

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "ledger_append": False,
            "services_untouched": True,
        },
        "coverage": cov,
        "by_strategy": by_sid,
        "matched_n": len(joined["matched"]),
        "unmatched_alpha_n": joined["unmatched_alpha_n"],
        "unmatched_rt_n": joined["unmatched_rt_n"],
        "matched_sample": joined["matched"][:30],
        "summary": {
            "overall": (
                "NEED_MORE_DATA"
                if len(joined["matched"]) < 5
                else (
                    "GAP_PRESENT"
                    if any(v.get("verdict") == "GAP_PRESENT" for v in by_sid.values())
                    else "PARTIAL_ALIGN"
                )
            ),
            "matched_n": len(joined["matched"]),
            "sum_delta_bp_matched": round(sum(float(x["delta_bp"]) for x in joined["matched"]), 4)
            if joined["matched"]
            else None,
        },
        "elapsed_s": round(time.time() - t0, 3),
    }

    OUT.mkdir(parents=True, exist_ok=True)
    stem = "alpha_rt100_settled_trade_join"
    jp = OUT / f"{stem}.json"
    mp = OUT / f"{stem}.md"
    jp.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    lines = [
        "# Alpha ↔ RT100 Settled Trade Join (bp)\n\n",
        f"- ts_jst: `{report['ts_jst']}`\n",
        f"- window: `{cov['window_jst']}`\n",
        f"- alpha_n={cov['alpha_n']} rt_n={cov['rt_n']} (lb={cov['rt_lb_n']} tf={cov['rt_tf_n']}) matched={report['matched_n']}\n",
        f"- note: {cov['note']}\n",
        "\n## By strategy\n\n",
        "| sid | alpha_n | rt_n | matched | match_rate_a | sum_a_bp | sum_rt_bp | sum_Δbp | median_Δbp | verdict |\n",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|\n",
    ]
    for sid, s in by_sid.items():
        lines.append(
            f"| {sid} | {s['alpha_n']} | {s['rt_n']} | {s['matched_n']} | {s['match_rate_alpha']} | "
            f"{s['sum_alpha_bp']} | {s['sum_rt_bp']} | {s['sum_delta_bp_matched']} | {s['median_delta_bp']} | {s['verdict']} |\n"
        )
    lines.append(f"\n## Summary\n\n```\n{json.dumps(report['summary'], ensure_ascii=False, indent=2)}\n```\n")
    mp.write_text("".join(lines))
    sha = hashlib.sha256(jp.read_bytes()).hexdigest()
    with mp.open("a") as fh:
        fh.write(f"\nSHA256(json)={sha}\nSHA256[:8]={sha[:8]}\n")

    print("REPORT_JSON", jp)
    print("REPORT_MD", mp)
    print("SHA256_8", sha[:8])
    print("COVERAGE", json.dumps({k: cov[k] for k in ("alpha_n", "rt_n", "rt_lb_n", "rt_tf_n", "alpha_by_sid", "rt_by_sid")}, ensure_ascii=False))
    print("SUMMARY", json.dumps(report["summary"], ensure_ascii=False))
    for sid, s in by_sid.items():
        print("SID", sid, json.dumps(s, ensure_ascii=False))
    print("ELAPSED_S", report["elapsed_s"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
