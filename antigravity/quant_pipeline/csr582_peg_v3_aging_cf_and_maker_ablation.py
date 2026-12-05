#!/usr/bin/env python3
"""CSR-582 — PEG_v3 Aging CF + Maker Entry ablation (parallel P0/P1).

Run boundary: 2026-10-05T15:49 JST restart → run_id=run_20261005_1549
WIRE=NO · ENFORCE=0 · AUTO_APPLY=OFF · Optimization CLOSED · no param search.

Aging CF:
  actual_exit_bp vs CF +1/+3/+5/+10/+30s (orderbook_micro mid path)
  baseline_exit_cf when a TF2BP exit can be paired
  aging_incremental_bp = actual_exit_bp - baseline_exit_cf  (bp only)

Maker Entry ablation:
  CTRL = Baseline Entry + Baseline Exit (TF2BP)
  ARM  = Maker Entry + Baseline Exit (PEG fill price, exit at paired baseline exit mid/px)
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
AUDIT = ROOT / "data" / "mm_research" / "exec_audit_peg_v3.jsonl"
DRYLOG = ROOT / "logs" / "dryrun_umm_tf2bp_24h.log"
OUT = ROOT / "data" / "mm_research" / "daily"
PARQUET_MICRO = ROOT / "data" / "parquet" / "orderbook_micro"
JST = timezone(timedelta(hours=9))

RUN_BOUNDARY = datetime(2026, 10, 5, 15, 49, 0, tzinfo=JST)
RUN_ID = "run_20261005_1549"
CF_HORIZONS = (1.0, 3.0, 5.0, 10.0, 30.0)


def _parse_ts(s: str) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.astimezone(JST)
    except Exception:
        return None


def _bp(side: str, entry: float, exit_px: float) -> Optional[float]:
    if entry <= 0 or exit_px <= 0:
        return None
    if side.upper() in ("BUY", "LONG"):
        return (exit_px - entry) / entry * 10_000.0
    return (entry - exit_px) / entry * 10_000.0


def _load_micro_mids(dates: List[str]) -> Tuple[List[float], List[float]]:
    """Return parallel arrays (epoch_sec, mid) sorted."""
    try:
        import duckdb
    except ImportError:
        return [], []
    globs = []
    for d in dates:
        p = PARQUET_MICRO / f"date={d}"
        if p.exists():
            globs.append(str(p / "*.parquet"))
    if not globs:
        return [], []
    con = duckdb.connect()
    union = " UNION ALL ".join(
        [
            f"SELECT CAST(timestamp AS DOUBLE) AS t, mid_price AS mid "
            f"FROM read_parquet('{g}')"
            for g in globs
        ]
    )
    # timestamp may be epoch ms/sec or timestamp type — normalize
    rows = con.execute(
        f"""
        SELECT
          CASE WHEN t > 1e12 THEN t/1000.0 WHEN t > 1e10 THEN t/1000.0 ELSE t END AS t,
          mid
        FROM ({union})
        WHERE mid IS NOT NULL
        ORDER BY 1
        """
    ).fetchall()
    ts = [float(r[0]) for r in rows]
    mid = [float(r[1]) for r in rows]
    return ts, mid


def _asof_mid(ts_arr: List[float], mid_arr: List[float], t: float) -> Optional[float]:
    if not ts_arr:
        return None
    # binary search last ts <= t
    lo, hi = 0, len(ts_arr) - 1
    if t < ts_arr[0]:
        return mid_arr[0]
    if t >= ts_arr[-1]:
        return mid_arr[-1]
    while lo <= hi:
        mid = (lo + hi) // 2
        if ts_arr[mid] <= t:
            lo = mid + 1
        else:
            hi = mid - 1
    return mid_arr[hi]


@dataclass
class AgingRow:
    ts: datetime
    side: str
    actual_exit_bp: float
    hold_sec: float
    entry_ts: datetime
    mfe_bp: Optional[float]
    mae_bp: Optional[float]
    cf_audit_10: Optional[float]
    cf_audit_30: Optional[float]


def load_aging_rows(since: datetime) -> List[AgingRow]:
    rows: List[AgingRow] = []
    if not AUDIT.is_file():
        return rows
    with AUDIT.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            pl = r.get("position_lifecycle") or {}
            if not (
                pl.get("aging_exit_triggered")
                or str(pl.get("exit_reason", "")).upper().startswith("AGING")
            ):
                continue
            ts = _parse_ts(str(r.get("timestamp") or ""))
            if ts is None or ts < since:
                continue
            hold = float(pl.get("hold_duration_sec") or 3.0)
            side = str((r.get("signal") or {}).get("side") or "BUY")
            cf = r.get("counterfactual") or {}
            rows.append(
                AgingRow(
                    ts=ts,
                    side=side,
                    actual_exit_bp=float(pl.get("realized_pnl_bp") or 0.0),
                    hold_sec=hold,
                    entry_ts=ts - timedelta(seconds=hold),
                    mfe_bp=(float(pl["mfe_bp"]) if pl.get("mfe_bp") is not None else None),
                    mae_bp=(float(pl["mae_bp"]) if pl.get("mae_bp") is not None else None),
                    cf_audit_10=(
                        float(cf["pnl_if_hold_10s"])
                        if cf.get("pnl_if_hold_10s") is not None
                        else None
                    ),
                    cf_audit_30=(
                        float(cf["pnl_if_hold_30s"])
                        if cf.get("pnl_if_hold_30s") is not None
                        else None
                    ),
                )
            )
    return rows


def compute_aging_cf(rows: List[AgingRow]) -> Dict[str, Any]:
    dates = sorted({r.ts.strftime("%Y-%m-%d") for r in rows} | {RUN_BOUNDARY.strftime("%Y-%m-%d")})
    ts_arr, mid_arr = _load_micro_mids(dates)

    per_trade: List[Dict[str, Any]] = []
    horizon_deltas: Dict[str, List[float]] = {f"cf_plus_{int(h)}s": [] for h in CF_HORIZONS}
    aging_vs_baseline: List[float] = []

    for i, r in enumerate(rows):
        entry_epoch = r.entry_ts.timestamp()
        entry_mid = _asof_mid(ts_arr, mid_arr, entry_epoch)
        row_out: Dict[str, Any] = {
            "candidate_id": f"{RUN_ID}:aging:{i}",
            "run_id": RUN_ID,
            "ts_jst": r.ts.isoformat(timespec="seconds"),
            "side": r.side,
            "actual_exit_bp": round(r.actual_exit_bp, 4),
            "hold_sec": r.hold_sec,
            "mfe_bp": r.mfe_bp,
            "mae_bp": r.mae_bp,
            "failure_class": "AGING_EXIT",
            "cf_audit_10s": r.cf_audit_10,
            "cf_audit_30s": r.cf_audit_30,
        }
        if entry_mid and entry_mid > 0:
            for h in CF_HORIZONS:
                mid_h = _asof_mid(ts_arr, mid_arr, entry_epoch + h)
                cf_bp = _bp(r.side, entry_mid, mid_h) if mid_h else None
                key = f"cf_plus_{int(h)}s"
                row_out[key] = round(cf_bp, 4) if cf_bp is not None else None
                if cf_bp is not None:
                    # incremental vs actual: actual - cf  (positive => aging worse than holding)
                    horizon_deltas[key].append(r.actual_exit_bp - cf_bp)
        else:
            for h in CF_HORIZONS:
                row_out[f"cf_plus_{int(h)}s"] = None

        # Prefer audit CF for 10/30 when micro missing
        if row_out.get("cf_plus_10s") is None and r.cf_audit_10 is not None:
            row_out["cf_plus_10s"] = r.cf_audit_10
            horizon_deltas["cf_plus_10s"].append(r.actual_exit_bp - r.cf_audit_10)
        if row_out.get("cf_plus_30s") is None and r.cf_audit_30 is not None:
            row_out["cf_plus_30s"] = r.cf_audit_30
            horizon_deltas["cf_plus_30s"].append(r.actual_exit_bp - r.cf_audit_30)

        per_trade.append(row_out)

    def _summ(vals: List[float]) -> Dict[str, Any]:
        if not vals:
            return {"n": 0, "sum_bp": None, "mean_bp": None}
        return {
            "n": len(vals),
            "sum_bp": round(sum(vals), 3),
            "mean_bp": round(sum(vals) / len(vals), 4),
        }

    # baseline_exit_cf filled in after ablation pairing
    summary = {
        "n_aging": len(rows),
        "actual_sum_bp": round(sum(r.actual_exit_bp for r in rows), 3),
        "actual_mean_bp": round(
            sum(r.actual_exit_bp for r in rows) / len(rows), 4
        )
        if rows
        else None,
        "aging_minus_cf": {k: _summ(v) for k, v in horizon_deltas.items()},
        "note": (
            "aging_minus_cf = actual_exit_bp - cf_horizon_bp; "
            "negative mean ⇒ holding to horizon beat AgingExit (Aging destroyed value)"
        ),
        "evaluate_by": "bp_not_count",
    }
    return {
        "run_id": RUN_ID,
        "run_boundary_jst": RUN_BOUNDARY.isoformat(),
        "micro_points": len(ts_arr),
        "summary": summary,
        "trades": per_trade,
        "aging_vs_baseline_incremental": aging_vs_baseline,
    }


# -------------------- dryrun log parse for Maker ablation --------------------

_TS = r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]"
_PX = r"¥([\d,]+)"


@dataclass
class PegCycle:
    post_ts: Optional[datetime] = None
    fill_ts: Optional[datetime] = None
    exit_ts: Optional[datetime] = None
    side: Optional[str] = None
    post_px: Optional[float] = None
    fill_px: Optional[float] = None
    exit_px: Optional[float] = None
    exit_bp: Optional[float] = None
    exit_reason: Optional[str] = None


@dataclass
class BaseTrade:
    entry_ts: datetime
    exit_ts: datetime
    side: str
    entry_px: float
    exit_px: float
    exit_bp: float
    reason: str


def parse_dryrun_since(since: datetime) -> Tuple[List[PegCycle], List[BaseTrade], Dict[str, int]]:
    peg_cycles: List[PegCycle] = []
    cur: Optional[PegCycle] = None
    bases: List[BaseTrade] = []
    open_base: Optional[Tuple[datetime, str, float]] = None
    counters = defaultdict(int)

    post_re = re.compile(
        _TS + r" \[TF2BP_PEG_v3\] 📝 PEG_v3 指値提示: (BUY|SELL) @ " + _PX
    )
    fill_re = re.compile(
        _TS + r" \[TF2BP_PEG_v3\] 📥 PEG_v3 指値約定: (BUY|SELL) @ " + _PX
    )
    peg_exit_re = re.compile(
        _TS
        + r" \[TF2BP_PEG_v3\] 📤 エグジット.*PnL:\s*[+-]?[\d.]+円\s*\(([+-]?[\d.]+)bp\).*@ "
        + _PX
        + r"\s*\((.+)\)"
    )
    base_entry_re = re.compile(
        _TS + r" \[TF2BP\] 📥 新規エントリー: (BUY|SELL) @ " + _PX
    )
    base_exit_re = re.compile(
        _TS
        + r" \[TF2BP\] 📤 エグジット.*PnL:\s*[+-]?[\d.]+円\s*\(([+-]?[\d.]+)bp\).*@ "
        + _PX
        + r"\s*\((.+)\)"
    )

    if not DRYLOG.is_file():
        return [], [], dict(counters)

    with DRYLOG.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            m = post_re.search(line)
            if m:
                ts = _parse_ts(m.group(1))
                if ts and ts >= since:
                    counters["peg_posted"] += 1
                    cur = PegCycle(
                        post_ts=ts,
                        side=m.group(2),
                        post_px=float(m.group(3).replace(",", "")),
                    )
                continue
            m = fill_re.search(line)
            if m:
                ts = _parse_ts(m.group(1))
                if ts and ts >= since:
                    counters["peg_filled"] += 1
                    if cur is None:
                        cur = PegCycle(side=m.group(2))
                    cur.fill_ts = ts
                    cur.side = m.group(2)
                    cur.fill_px = float(m.group(3).replace(",", ""))
                continue
            m = peg_exit_re.search(line)
            if m:
                ts = _parse_ts(m.group(1))
                if ts and ts >= since:
                    counters["peg_exits"] += 1
                    if cur is None:
                        cur = PegCycle()
                    cur.exit_ts = ts
                    cur.exit_bp = float(m.group(2))
                    cur.exit_px = float(m.group(3).replace(",", ""))
                    cur.exit_reason = m.group(4).split("(")[0].strip()
                    if "AGING" in (cur.exit_reason or ""):
                        counters["peg_aging"] += 1
                    peg_cycles.append(cur)
                    cur = None
                continue
            m = base_entry_re.search(line)
            if m:
                ts = _parse_ts(m.group(1))
                if ts and ts >= since:
                    counters["base_entries"] += 1
                    open_base = (ts, m.group(2), float(m.group(3).replace(",", "")))
                continue
            m = base_exit_re.search(line)
            if m:
                ts = _parse_ts(m.group(1))
                if ts and ts >= since and open_base is not None:
                    counters["base_exits"] += 1
                    et, side, epx = open_base
                    bases.append(
                        BaseTrade(
                            entry_ts=et,
                            exit_ts=ts,
                            side=side,
                            entry_px=epx,
                            exit_px=float(m.group(3).replace(",", "")),
                            exit_bp=float(m.group(2)),
                            reason=m.group(4).split("(")[0].strip(),
                        )
                    )
                    open_base = None
                continue
    return peg_cycles, bases, dict(counters)


def maker_entry_ablation(
    pegs: List[PegCycle], bases: List[BaseTrade], counters: Dict[str, int]
) -> Dict[str, Any]:
    """CTRL = baseline trades; ARM = maker fill + baseline exit price when pairable."""
    ctrl_bps = [b.exit_bp for b in bases]
    arm_rows: List[Dict[str, Any]] = []
    arm_bps: List[float] = []
    entry_adv: List[float] = []

    # Pair PEG fill with a baseline trade whose holding window covers fill_ts
    for i, p in enumerate(pegs):
        if p.fill_ts is None or p.fill_px is None or not p.side:
            continue
        paired = None
        for b in bases:
            if b.entry_ts <= p.fill_ts <= b.exit_ts and b.side == p.side:
                paired = b
                break
        # fallback: nearest baseline exit after fill within 20 min same side
        if paired is None:
            cands = [
                b
                for b in bases
                if b.side == p.side
                and b.exit_ts >= p.fill_ts
                and (b.exit_ts - p.fill_ts).total_seconds() <= 1200
            ]
            if cands:
                paired = min(cands, key=lambda b: (b.exit_ts - p.fill_ts).total_seconds())

        row: Dict[str, Any] = {
            "candidate_id": f"{RUN_ID}:peg:{i}",
            "run_id": RUN_ID,
            "side": p.side,
            "fill_ts": p.fill_ts.isoformat(timespec="seconds") if p.fill_ts else None,
            "fill_px": p.fill_px,
            "peg_exit_bp": p.exit_bp,
            "peg_exit_reason": p.exit_reason,
            "order_posted": p.post_ts is not None,
            "fill": True,
        }
        if paired is not None:
            arm_bp = _bp(p.side, p.fill_px, paired.exit_px)
            # entry advantage vs baseline entry (positive = maker better entry)
            if p.side.upper() == "BUY":
                adv = (paired.entry_px - p.fill_px) / paired.entry_px * 10_000.0
            else:
                adv = (p.fill_px - paired.entry_px) / paired.entry_px * 10_000.0
            row.update(
                {
                    "baseline_exit_ts": paired.exit_ts.isoformat(timespec="seconds"),
                    "baseline_exit_px": paired.exit_px,
                    "baseline_entry_px": paired.entry_px,
                    "baseline_realized_bp": paired.exit_bp,
                    "arm_realized_bp": round(arm_bp, 4) if arm_bp is not None else None,
                    "entry_advantage_bp": round(adv, 4),
                    "pair_mode": "overlap_or_nearest",
                }
            )
            if arm_bp is not None:
                arm_bps.append(arm_bp)
            entry_adv.append(adv)
        else:
            row["arm_realized_bp"] = None
            row["entry_advantage_bp"] = None
            row["pair_mode"] = "UNPAIRED"
        arm_rows.append(row)

    def _arm_stats(vals: List[float]) -> Dict[str, Any]:
        if not vals:
            return {"n": 0, "sum_bp": None, "mean_bp": None}
        return {
            "n": len(vals),
            "sum_bp": round(sum(vals), 3),
            "mean_bp": round(sum(vals) / len(vals), 4),
        }

    posted = int(counters.get("peg_posted") or 0)
    filled = int(counters.get("peg_filled") or 0)
    return {
        "run_id": RUN_ID,
        "CTRL": {
            "name": "Baseline Entry + Baseline Exit",
            "eligible_n": len(bases),
            "posted_n": None,
            "fill_n": len(bases),
            "fill_rate": 1.0 if bases else None,
            "realized_bp_sum": round(sum(ctrl_bps), 3) if ctrl_bps else 0.0,
            "realized_bp_mean": round(sum(ctrl_bps) / len(ctrl_bps), 4) if ctrl_bps else None,
            "n": len(ctrl_bps),
        },
        "ARM": {
            "name": "Maker Entry + Baseline Exit",
            "eligible_n": posted,
            "posted_n": posted,
            "fill_n": filled,
            "fill_rate": round(filled / posted, 4) if posted else None,
            "realized": _arm_stats(arm_bps),
            "entry_advantage_bp": _arm_stats(entry_adv),
            "peg_actual_exit_sum_bp": round(
                sum(p.exit_bp for p in pegs if p.exit_bp is not None), 3
            ),
            "note": "Exit-system excluded: ARM uses baseline exit px on maker fill",
        },
        "delta_ARM_minus_CTRL_mean_bp": (
            round(
                (sum(arm_bps) / len(arm_bps)) - (sum(ctrl_bps) / len(ctrl_bps)),
                4,
            )
            if arm_bps and ctrl_bps
            else None
        ),
        "counters": counters,
        "rows": arm_rows,
        "gov": {
            "exit_effects_excluded": True,
            "parameter_search": "FORBIDDEN",
            "WIRE": "NO",
        },
    }


def attach_baseline_cf(
    aging: Dict[str, Any], bases: List[BaseTrade], ts_arr: List[float], mid_arr: List[float]
) -> None:
    """Fill baseline_exit_cf + aging_incremental_bp on aging trades."""
    increments: List[float] = []
    for row in aging.get("trades") or []:
        ts = _parse_ts(row["ts_jst"])
        if ts is None:
            continue
        # entry approx
        hold = float(row.get("hold_sec") or 3.0)
        entry_ts = ts - timedelta(seconds=hold)
        side = str(row.get("side") or "BUY")
        # pair baseline exit after entry
        cands = [
            b
            for b in bases
            if b.side == side
            and b.exit_ts >= entry_ts
            and (b.exit_ts - entry_ts).total_seconds() <= 1200
        ]
        baseline_cf = None
        if cands:
            b = min(cands, key=lambda x: abs((x.exit_ts - ts).total_seconds()))
            entry_mid = _asof_mid(ts_arr, mid_arr, entry_ts.timestamp())
            if entry_mid and entry_mid > 0:
                baseline_cf = _bp(side, entry_mid, b.exit_px)
            if baseline_cf is None:
                # fallback: use baseline trade's own realized as proxy only if sides match path
                baseline_cf = None
        row["baseline_exit_cf"] = round(baseline_cf, 4) if baseline_cf is not None else None
        if baseline_cf is not None:
            inc = float(row["actual_exit_bp"]) - float(baseline_cf)
            row["aging_incremental_bp"] = round(inc, 4)
            increments.append(inc)
        else:
            row["aging_incremental_bp"] = None
            row["baseline_exit_cf_status"] = "NULL_PENDING"
    aging["summary"]["aging_incremental_vs_baseline"] = {
        "n": len(increments),
        "sum_bp": round(sum(increments), 3) if increments else None,
        "mean_bp": round(sum(increments) / len(increments), 4) if increments else None,
        "definition": "actual_exit_bp - baseline_exit_cf",
    }


def build() -> Dict[str, Any]:
    aging_rows = load_aging_rows(RUN_BOUNDARY)
    aging = compute_aging_cf(aging_rows)
    pegs, bases, counters = parse_dryrun_since(RUN_BOUNDARY)
    ablation = maker_entry_ablation(pegs, bases, counters)

    dates = [RUN_BOUNDARY.strftime("%Y-%m-%d")]
    ts_arr, mid_arr = _load_micro_mids(dates)
    attach_baseline_cf(aging, bases, ts_arr, mid_arr)

    # opportunity vs realized (run-local, not rolling24h)
    opp = 0
    real_loss = 0
    for b in bases:
        if b.exit_bp <= 0:
            continue
        # baseline profitable — did PEG trade near this window?
        peg_hit = any(
            p.fill_ts and abs((p.fill_ts - b.entry_ts).total_seconds()) <= 120
            for p in pegs
        )
        if not peg_hit:
            opp += 1
    for p in pegs:
        if p.exit_bp is not None and p.exit_bp < 0:
            real_loss += 1

    verdict_bits = []
    ami = aging["summary"].get("aging_incremental_vs_baseline") or {}
    if ami.get("mean_bp") is not None:
        if ami["mean_bp"] < 0:
            verdict_bits.append("AgingExit underperforms paired baseline_exit_cf (destroys bp)")
        else:
            verdict_bits.append("AgingExit >= paired baseline_exit_cf on mean")
    dlt = ablation.get("delta_ARM_minus_CTRL_mean_bp")
    if dlt is not None:
        if dlt > 0:
            verdict_bits.append("Maker Entry ARM mean > CTRL — component salvage candidate")
        else:
            verdict_bits.append("Maker Entry ARM mean <= CTRL — weak salvage so far")

    return {
        "csr": 582,
        "event": "aging_cf_and_maker_entry_ablation",
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "run_id": RUN_ID,
        "run_boundary_jst": RUN_BOUNDARY.isoformat(),
        "governance": {
            "WIRE": "NO",
            "ENFORCE": 0,
            "AUTO_APPLY": "OFF",
            "Optimization": "CLOSED",
            "PEG_v4": "PROHIBITED",
            "Promotion": "REJECT",
            "terminal_binary_ready": False,
            "terminal_binary": ["KEEP_COMPONENT", "ARCHIVE_PEG"],
            "note": "Need denser pairing + metric audit before binary",
        },
        "failure_type_run_local": {
            "OPPORTUNITY_LOSS_proxy_n": opp,
            "REALIZED_LOSS_n": real_loss,
            "forbid": "mix_into_one_metric",
        },
        "aging_cf": {
            "summary": aging["summary"],
            "micro_points": aging["micro_points"],
            "n_trades_stored": len(aging["trades"]),
        },
        "maker_entry_ablation": {
            "CTRL": ablation["CTRL"],
            "ARM": ablation["ARM"],
            "delta_ARM_minus_CTRL_mean_bp": ablation["delta_ARM_minus_CTRL_mean_bp"],
            "counters": ablation["counters"],
            "n_arm_rows": len(ablation["rows"]),
        },
        "verdict_hints": verdict_bits,
        "artifacts": {
            "trades_aging": "data/mm_research/csr582_aging_cf_trades.jsonl",
            "trades_ablation": "data/mm_research/csr582_maker_ablation_rows.jsonl",
        },
        "core": (
            "Parallel P0 Aging CF + P1 Maker Entry ablation on run_20261005_1549. "
            "Evaluate bp only. No parameter search."
        ),
    }, aging, ablation


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    (ROOT / "data" / "mm_research").mkdir(parents=True, exist_ok=True)
    payload, aging, ablation = build()

    aging_path = ROOT / "data" / "mm_research" / "csr582_aging_cf_trades.jsonl"
    with aging_path.open("w", encoding="utf-8") as f:
        for row in aging["trades"]:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    abl_path = ROOT / "data" / "mm_research" / "csr582_maker_ablation_rows.jsonl"
    with abl_path.open("w", encoding="utf-8") as f:
        for row in ablation["rows"]:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    out = OUT / "2026-10-05_csr582_peg_aging_cf_maker_ablation.json"
    # store summary without huge trade arrays
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (ROOT / "data" / "PEG_V3_AGING_CF_MAKER_ABLATION_LATEST.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
