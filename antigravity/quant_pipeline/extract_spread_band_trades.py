#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Extract HONEST trades by entry_spread_bp band (esp. 2–3bp losers).

Instrument for causal review: spread width is NOT assumed toxic (CSR-662).
Use this to pull the actual fills that lose inside a band and inspect confounders.

WIRE=NO. Observation only.
"""
from __future__ import annotations

import argparse
import bisect
import json
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

AG = Path(__file__).resolve().parents[2]
JST = timezone(timedelta(hours=9))
OUT_DIR = AG / "data" / "mm_research" / "spread_band_trades"
GATE_PROXY = AG / "data" / "mm_research" / "tf1a_wobi_honest_dryrun" / "gate_ticks.jsonl"

LANES = {
    "TF1A": AG / "data" / "mm_research" / "tf1a_wobi_honest_dryrun" / "paired_ledger.jsonl",
    "MS1": AG / "data" / "mm_research" / "ms1_wobi_honest_dryrun" / "paired_ledger.jsonl",
    "MS1X2": AG / "data" / "mm_research" / "ms1x2_wobi_honest_dryrun" / "paired_ledger.jsonl",
    "WOBIMM4": AG / "data" / "mm_research" / "wobimm4_honest_dryrun" / "paired_ledger.jsonl",
    "WOBIMM4X2": AG / "data" / "mm_research" / "wobimm4x2_honest_dryrun" / "paired_ledger.jsonl",
}


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _pnl(row: Dict[str, Any]) -> Optional[float]:
    v = row.get("pnl_bp")
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _entry_spread(row: Dict[str, Any]) -> Optional[float]:
    for k in ("entry_spread_bp", "spread_bp", "entry_spread"):
        if row.get(k) is not None:
            try:
                sp = float(row[k])
            except (TypeError, ValueError):
                continue
            if sp > 0:
                return sp
    return None


def _bucket(sp: float) -> str:
    if sp < 1.5:
        return "<1.5"
    if sp < 2.0:
        return "1.5-2.0"
    if sp < 2.5:
        return "2.0-2.5"
    if sp < 3.0:
        return "2.5-3.0"
    return ">=3.0"


def _stat(xs: List[float]) -> Dict[str, Any]:
    n = len(xs)
    if not n:
        return {"n": 0}
    m = sum(xs) / n
    se = statistics.stdev(xs) / (n**0.5) if n > 1 else 0.0
    return {
        "n": n,
        "ev_bp": round(m, 3),
        "se_bp": round(se, 3),
        "sum_bp": round(sum(xs), 2),
        "hit": round(sum(1 for x in xs if x > 0) / n, 3),
        "med": round(sorted(xs)[n // 2], 3),
    }


def _load_gate_proxy() -> Tuple[List[float], List[Dict[str, Any]]]:
    rows = _load_jsonl(GATE_PROXY)
    ts = [float(r.get("ts") or 0.0) for r in rows]
    return ts, rows


def _proxy_spread(
    fill_ts: float,
    gate_ts: List[float],
    gates: List[Dict[str, Any]],
    hold_s: Optional[float],
) -> Tuple[Optional[float], str]:
    """Nearest prior gate tick around estimated entry (exit_ts - hold)."""
    if not gate_ts:
        return None, "no_gate"
    entry_ts = fill_ts - float(hold_s or 30.0)
    j = bisect.bisect_right(gate_ts, entry_ts + 0.5) - 1
    if j < 0:
        return None, "before_gate"
    best = None
    best_dt = 1e9
    for k in range(max(0, j - 40), j + 1):
        dt = entry_ts - gate_ts[k]
        if dt < -1.0 or dt > 180.0:
            continue
        sp = gates[k].get("spread_bp")
        if sp is None:
            continue
        if dt < best_dt:
            best_dt = dt
            best = float(sp)
    if best is None:
        return None, "no_spread_near"
    return best, "gate_proxy"


def normalize_trade(lane: str, row: Dict[str, Any], gate_ts, gates) -> Optional[Dict[str, Any]]:
    pnl = _pnl(row)
    if pnl is None:
        return None
    ts = float(row.get("ts") or 0.0)
    sp = _entry_spread(row)
    src = "ledger"
    if sp is None:
        hold = row.get("hold_s")
        sp, src = _proxy_spread(ts, gate_ts, gates, float(hold) if hold is not None else None)
    if sp is None:
        return None
    return {
        "lane": lane,
        "ts": ts,
        "ts_jst": datetime.fromtimestamp(ts, JST).strftime("%Y-%m-%d %H:%M:%S JST") if ts else None,
        "pnl_bp": pnl,
        "entry_spread_bp": round(sp, 3),
        "spread_bucket": _bucket(sp),
        "spread_source": src,
        "is_loss": pnl < 0,
        "exit_side": row.get("exit_side") or row.get("action"),
        "exit_reason": row.get("exit_reason"),
        "hold_s": row.get("hold_s"),
        "mfe_bp": row.get("mfe_bp"),
        "mae_bp": row.get("mae_bp"),
        "entry_ret60_bp": row.get("entry_ret60_bp"),
        "entry_wobi": row.get("entry_wobi"),
        "entry_ofi": row.get("entry_ofi"),
        "fill_price": row.get("fill_price") or row.get("price"),
        "lots": row.get("lots"),
    }


def extract(
    *,
    lanes: Iterable[str],
    lo: float,
    hi: float,
    losers_only: bool,
    native_only: bool,
) -> List[Dict[str, Any]]:
    gate_ts, gates = ([], []) if native_only else _load_gate_proxy()
    out: List[Dict[str, Any]] = []
    for lane in lanes:
        path = LANES.get(lane)
        if not path:
            continue
        for row in _load_jsonl(path):
            if lane.startswith("MS1") and row.get("lane") and "MS1" not in str(row.get("lane")) and "MS1" in lane:
                # keep MS1 lane rows only when tagged
                if row.get("lane") not in {"MS1_WOBI_HONEST", "MS1X2_WOBI_HONEST"} and lane == "MS1":
                    if row.get("lane") != "MS1_WOBI_HONEST":
                        continue
            tr = normalize_trade(lane, row, gate_ts, gates)
            if not tr:
                continue
            if native_only and tr["spread_source"] != "ledger":
                continue
            sp = float(tr["entry_spread_bp"])
            if not (lo <= sp < hi):
                continue
            if losers_only and not tr["is_loss"]:
                continue
            out.append(tr)
    out.sort(key=lambda r: float(r.get("ts") or 0.0))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Extract HONEST trades by entry spread band")
    ap.add_argument("--lanes", default="TF1A,MS1,MS1X2,WOBIMM4,WOBIMM4X2")
    ap.add_argument("--lo", type=float, default=2.0, help="entry_spread_bp inclusive low")
    ap.add_argument("--hi", type=float, default=3.0, help="entry_spread_bp exclusive high")
    ap.add_argument("--losers-only", action="store_true", help="pnl_bp < 0 only")
    ap.add_argument("--native-only", action="store_true", help="require ledger entry_spread_bp (no gate proxy)")
    ap.add_argument("--limit", type=int, default=0, help="print at most N rows (0=all)")
    ap.add_argument("--write", action="store_true", help="write jsonl+summary under spread_band_trades/")
    args = ap.parse_args()

    lanes = [x.strip() for x in args.lanes.split(",") if x.strip()]
    rows = extract(
        lanes=lanes,
        lo=args.lo,
        hi=args.hi,
        losers_only=args.losers_only,
        native_only=args.native_only,
    )

    by_lane: Dict[str, List[float]] = {}
    by_src: Dict[str, int] = {}
    for r in rows:
        by_lane.setdefault(r["lane"], []).append(float(r["pnl_bp"]))
        by_src[r["spread_source"]] = by_src.get(r["spread_source"], 0) + 1

    print(f"band=[{args.lo},{args.hi}) losers_only={args.losers_only} native_only={args.native_only}")
    print(f"n={len(rows)} sources={by_src}")
    print("ALL", _stat([float(r["pnl_bp"]) for r in rows]))
    for lane, xs in sorted(by_lane.items()):
        print(f"  {lane}: {_stat(xs)}")

    show = rows if args.limit <= 0 else rows[-args.limit :]
    print("\n--- trades ---")
    for r in show:
        print(
            f"{r.get('ts_jst')} {r['lane']:10s} sp={r['entry_spread_bp']:.2f} "
            f"pnl={r['pnl_bp']:+.2f} src={r['spread_source']} "
            f"exit={r.get('exit_side')} hold={r.get('hold_s')} "
            f"mfe={r.get('mfe_bp')} mae={r.get('mae_bp')} "
            f"{(r.get('exit_reason') or '')[:80]}"
        )

    if args.write:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        tag = f"{args.lo:g}_{args.hi:g}"
        if args.losers_only:
            tag += "_losers"
        stamp = datetime.now(tz=JST).strftime("%Y%m%d_%H%M%S")
        out_path = OUT_DIR / f"band_{tag}_{stamp}.jsonl"
        sum_path = OUT_DIR / f"band_{tag}_{stamp}_summary.json"
        with out_path.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        summary = {
            "ts_jst": datetime.now(tz=JST).strftime("%Y-%m-%d %H:%M:%S JST"),
            "band": [args.lo, args.hi],
            "losers_only": args.losers_only,
            "native_only": args.native_only,
            "n": len(rows),
            "sources": by_src,
            "all": _stat([float(r["pnl_bp"]) for r in rows]),
            "by_lane": {k: _stat(v) for k, v in by_lane.items()},
            "path": str(out_path),
            "note": "CSR-662: band losses need confound review; spread≠automatic block",
        }
        sum_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nwrote {out_path}")
        print(f"wrote {sum_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
