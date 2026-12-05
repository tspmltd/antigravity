#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Position EV 1h CF — 3 exit profiles from trajectory + ledger finals. SHADOW only.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

from scripts.research.position_ev_evaluator import (  # noqa: E402
    ACTION_HOLD,
    EXIT_PROF_TF_REVERSAL,
    EXIT_PROF_TF_TREND,
    EXIT_PROF_UNIFIED_MM,
    HARDSTOP_BP,
    TRAJ_PATH,
    flatten_px,
    pnl_at_px,
)

JST = timezone(timedelta(hours=9))
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"
EVAL_LOG = ROOT / "data" / "audit" / "position_ev_shadow_eval.jsonl"

PROFILES = (EXIT_PROF_UNIFIED_MM, EXIT_PROF_TF_TREND, EXIT_PROF_TF_REVERSAL)
ALIAS = {
    EXIT_PROF_UNIFIED_MM: "PosEV_Exit1_UnifiedMM",
    EXIT_PROF_TF_TREND: "PosEV_Exit2_TFTrend",
    EXIT_PROF_TF_REVERSAL: "PosEV_Exit3_TFReversal",
}


def hour_aligned_bounds(now: Optional[datetime] = None) -> Tuple[datetime, datetime]:
    n = now or datetime.now(JST)
    end = n.replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=1)
    return start, end


def _parse_ts(v: Any) -> Optional[datetime]:
    if v is None:
        return None
    try:
        if isinstance(v, (int, float)):
            return datetime.fromtimestamp(float(v), JST)
        dt = datetime.fromisoformat(str(v))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.astimezone(JST)
    except Exception:
        return None


def load_traj_window(start: datetime, end: datetime, path: Path = TRAJ_PATH) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for p in (path, path.with_suffix(path.suffix + ".1")):
        if not p.exists():
            continue
        with p.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                if o.get("event") != "POS_EV_TICK":
                    continue
                ts = _parse_ts(o.get("ts_jst") or o.get("ts_unix"))
                if ts is None or not (start <= ts < end):
                    continue
                rows.append(o)
    return rows


def load_finals() -> Dict[str, float]:
    """Map source|strategy_id|approx entry -> final pnl (best-effort from ledgers)."""
    out: Dict[str, List[Tuple[float, float]]] = {}
    def add(src: str, sid: str, entry_ms: float, pnl: float) -> None:
        k = f"{src}|{sid}"
        out.setdefault(k, []).append((entry_ms, pnl))

    if UNIFIED_LEDGER.exists():
        with UNIFIED_LEDGER.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                if o.get("ret_bp") is None:
                    continue
                et = o.get("entry_time") or o.get("entry_ts")
                try:
                    if isinstance(et, (int, float)):
                        ems = float(et) * (1000.0 if float(et) < 1e12 else 1.0)
                        if ems < 1e12:
                            ems *= 1000.0
                    else:
                        dt = datetime.fromisoformat(str(et))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=JST)
                        ems = dt.timestamp() * 1000.0
                except Exception:
                    continue
                add("UNIFIED", str(o.get("strategy") or ""), ems, float(o["ret_bp"]))
    if TF_LEDGER.exists():
        with TF_LEDGER.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                if o.get("pnl_bp") is None:
                    continue
                et = o.get("entry_time") or o.get("entry_ts")
                try:
                    if isinstance(et, (int, float)):
                        ems = float(et)
                        if ems < 1e12:
                            ems *= 1000.0
                    else:
                        dt = datetime.fromisoformat(str(et))
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=JST)
                        ems = dt.timestamp() * 1000.0
                except Exception:
                    continue
                add("TF", str(o.get("strategy_id") or ""), ems, float(o["pnl_bp"]))
    return out  # type: ignore


def match_final(
    finals: Dict[str, List[Tuple[float, float]]], source: str, sid: str, entry_unix: float
) -> Optional[float]:
    k = f"{source}|{sid}"
    cands = finals.get(k) or []
    if not cands:
        # try alternate source label
        alt = "UNIFIED" if source != "UNIFIED" else "TF"
        cands = finals.get(f"{alt}|{sid}") or []
    if not cands:
        return None
    target = entry_unix * 1000.0
    best = None
    best_d = 1e18
    for ems, pnl in cands:
        d = abs(ems - target)
        if d < best_d and d <= 120_000:  # 2 min
            best_d = d
            best = pnl
    return best


def run_cf(
    *,
    hour_start: datetime,
    hour_end: datetime,
    traj_path: Path = TRAJ_PATH,
) -> Dict[str, Any]:
    ticks = load_traj_window(hour_start, hour_end, traj_path)
    finals = load_finals()

    # group ticks by position key, detect first fire per profile
    by_pos: Dict[str, List[Dict[str, Any]]] = {}
    for t in ticks:
        pk = f"{t.get('source')}|{t.get('strategy_id')}|{t.get('entry_px')}|{t.get('side')}"
        by_pos.setdefault(pk, []).append(t)

    profile_stats: Dict[str, Dict[str, Any]] = {}
    for prof in PROFILES:
        trig = 0
        good = bad = 0.0
        remaining = 0.0
        n_pos = 0
        bad_exit_n = 0
        for pk, series in by_pos.items():
            series = sorted(series, key=lambda x: float(x.get("ts_unix") or 0.0))
            if not series:
                continue
            first = series[0]
            last = series[-1]
            source = str(first.get("source") or "")
            sid = str(first.get("strategy_id") or "")
            entry_px = float(first.get("entry_px") or 0.0)
            side = str(first.get("side") or "BUY")
            entry_unix = float(first.get("ts_unix") or 0.0) - float(first.get("hold_sec") or 0.0)
            final = match_final(finals, source, sid, entry_unix)
            if final is None:
                # fallback: last unrealized as proxy if closed in window (rough)
                final = float(last.get("unrealized_pnl_bp") or 0.0)
            n_pos += 1
            fire = None
            for tick in series:
                dec = (tick.get("decisions") or {}).get(prof) or ACTION_HOLD
                if dec != ACTION_HOLD:
                    mid = float(tick.get("mid") or 0.0)
                    # reconstruct bb/ba from mid±half spread if absent
                    sp = abs(float(tick.get("spread_bp") or 1.0))
                    half = mid * (sp / 1e4) / 2.0 if mid > 0 else 0.0
                    bb = mid - half
                    ba = mid + half
                    px = flatten_px(side, bb, ba, dec)
                    early = pnl_at_px(side, entry_px, px) if entry_px > 0 else float(tick.get("unrealized_pnl_bp") or 0.0)
                    fire = {"early": early, "action": dec}
                    break
            if fire is None:
                remaining += float(final)
                continue
            trig += 1
            early = float(fire["early"])
            remaining += early
            if float(final) < early:
                good += early - float(final)
            elif float(final) > early:
                bad += float(final) - early
                bad_exit_n += 1
        profile_stats[prof] = {
            "alias": ALIAS[prof],
            "rule_id": prof,
            "Pos_N": n_pos,
            "Trig_N": trig,
            "GoodExit_bp": round(good, 6),
            "BadExit_bp": round(bad, 6),
            "Net_Delta_bp": round(good - bad, 6),
            "Remaining_Net_bp": round(remaining, 6),
            "BadExit_pct": round(100.0 * bad_exit_n / max(1, trig), 4) if trig else 0.0,
            "Saved_bp": round(good, 6),
        }

    return {
        "window_start_jst": hour_start.isoformat(),
        "window_end_jst": hour_end.isoformat(),
        "n_ticks": len(ticks),
        "n_positions": len(by_pos),
        "profiles": profile_stats,
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
    }


def format_digest_lines(cf: Dict[str, Any]) -> List[str]:
    lines = []
    for prof in PROFILES:
        m = (cf.get("profiles") or {}).get(prof) or {}
        lines.append(
            f"**{ALIAS[prof]}**: Trig={m.get('Trig_N', 0)} | "
            f"Net_Delta_bp={float(m.get('Net_Delta_bp') or 0.0):+.2f} | "
            f"BadExit%={float(m.get('BadExit_pct') or 0.0):.1f} | "
            f"Remaining={float(m.get('Remaining_Net_bp') or 0.0):+.2f}"
        )
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Position EV 1h CF 3-exit")
    ap.add_argument("--traj", type=Path, default=TRAJ_PATH)
    ap.add_argument("--eval-log", type=Path, default=EVAL_LOG)
    ap.add_argument("--no-append", action="store_true")
    args = ap.parse_args(argv)

    start, end = hour_aligned_bounds()
    cf = run_cf(hour_start=start, hour_end=end, traj_path=args.traj)
    if not args.no_append:
        args.eval_log.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(cf)
        payload["ts_jst"] = datetime.now(JST).isoformat()
        with args.eval_log.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(payload, ensure_ascii=False) + "\n")
    for line in format_digest_lines(cf):
        print(f"[pos_ev_cf] {line}", flush=True)
    print(
        f"[pos_ev_cf] window={cf['window_start_jst']}..{cf['window_end_jst']} "
        f"ticks={cf['n_ticks']} positions={cf['n_positions']}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
