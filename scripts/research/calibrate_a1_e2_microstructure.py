# -*- coding: utf-8 -*-
"""Offline calibration of A1/E2 microstructure Entry-Veto thresholds.

Read-only against liveparity_tape + shadow TF ENTRY tips (last N hours).
Writes versioned config/a1_e2_microstructure.json — no services touched.
"""
from __future__ import annotations


# --- AGY governance lock (Gate a) ---
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

import argparse
import json
import math
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parents[2]
TAPE_ROOT = ROOT / "data" / "mm_research" / "liveparity_tape"
SHADOW_INTENTS = ROOT / "data" / "live" / "unified_shadow" / "runtime100_intents.jsonl"
OUT_CFG = ROOT / "config" / "a1_e2_microstructure.json"
JST = timezone(timedelta(hours=9))

TIP_KEYS = (
    "breakout_flow_900s",
    "taker_trend_10s_vr20_imb85_long",
    "overheat_stall_rev",
)


def _quantile(xs: List[float], q: float) -> float:
    if not xs:
        return float("nan")
    ys = sorted(xs)
    if len(ys) == 1:
        return float(ys[0])
    pos = (len(ys) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(ys[lo])
    w = pos - lo
    return float(ys[lo] * (1 - w) + ys[hi] * w)


def _qtable(xs: List[float]) -> Dict[str, float]:
    return {
        "n": float(len(xs)),
        "p50": _quantile(xs, 0.50),
        "p75": _quantile(xs, 0.75),
        "p90": _quantile(xs, 0.90),
        "p95": _quantile(xs, 0.95),
        "p99": _quantile(xs, 0.99),
        "mean": float(statistics.fmean(xs)) if xs else float("nan"),
    }


def load_shadow_entries(*, hours: float) -> List[Tuple[float, str]]:
    """Return [(unix_ts, strategy_id), ...] for TF ENTRY tips in window."""
    cutoff = datetime.now(JST) - timedelta(hours=hours)
    out: List[Tuple[float, str]] = []
    if not SHADOW_INTENTS.exists():
        return out
    with SHADOW_INTENTS.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            if "ENTRY" not in line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            ts_s = r.get("ts_jst") or ""
            try:
                ts = datetime.fromisoformat(ts_s)
            except Exception:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=JST)
            if ts < cutoff:
                continue
            for it in r.get("intents") or []:
                if str(it.get("reason") or "").startswith("ENTRY"):
                    out.append((ts.timestamp(), str(it.get("strategy_id") or "")))
                    break
    return out


def list_recent_tape_files(*, hours: float) -> List[Path]:
    cutoff = datetime.now(JST) - timedelta(hours=hours) - timedelta(hours=1)
    files = sorted(TAPE_ROOT.glob("date=*/hour=*.jsonl"))
    out: List[Path] = []
    for fp in files:
        try:
            date_s = fp.parent.name.split("=", 1)[1]
            hour_s = fp.stem.split("=", 1)[1]
            file_dt = datetime.fromisoformat(f"{date_s}T{hour_s}:00:00").replace(tzinfo=JST)
        except Exception:
            continue
        if file_dt >= cutoff:
            out.append(fp)
    return out


def load_hour_arrays(fp: Path) -> Optional[Dict[str, Any]]:
    """Lightweight columnar load of one hour JSONL (validated loosely)."""
    from scripts.research.tape_feature_lab.schema import validate_tape_row

    walls: List[int] = []
    mids: List[float] = []
    bbs: List[float] = []
    bas: List[float] = []
    bbsz: List[float] = []
    basz: List[float] = []
    b5: List[float] = []
    a5: List[float] = []
    skews: List[float] = []
    buys: List[float] = []
    sells: List[float] = []
    with fp.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                raw = json.loads(line)
                row = validate_tape_row(raw)
            except Exception:
                continue
            walls.append(int(row["wall_ms"]))
            mids.append(float(row["mid"]))
            bbs.append(float(row["bb"]))
            bas.append(float(row["ba"]))
            bbsz.append(float(row.get("bb_sz") or 0.0))
            basz.append(float(row.get("ba_sz") or 0.0))
            bids = row.get("bids_top") or []
            asks = row.get("asks_top") or []
            b5.append(float(sum(float(x.get("size") or 0) for x in bids[:5])))
            a5.append(float(sum(float(x.get("size") or 0) for x in asks[:5])))
            skews.append(float(row.get("micro_skew_bp") or 0.0))
            prints = row.get("prints") or []
            pb = sum(float(p.get("size") or 0) for p in prints if str(p.get("side") or "").upper() == "BUY")
            ps = sum(float(p.get("size") or 0) for p in prints if str(p.get("side") or "").upper() == "SELL")
            buys.append(float(pb))
            sells.append(float(ps))
    if not walls:
        return None
    return {
        "wall_ms": walls,
        "mid": mids,
        "bb": bbs,
        "ba": bas,
        "bb_sz": bbsz,
        "ba_sz": basz,
        "bid_depth5": b5,
        "ask_depth5": a5,
        "micro_skew_bp": skews,
        "print_buy_qty": buys,
        "print_sell_qty": sells,
        "n": len(walls),
    }


def _fwd_bp(mids: List[float], walls: List[int], i: int, direction: float, horizon_ms: int = 30_000) -> float:
    mid0 = float(mids[i])
    if mid0 <= 0 or direction == 0:
        return 0.0
    target = walls[i] + horizon_ms
    j = i
    n = len(walls)
    while j + 1 < n and walls[j + 1] < target:
        j += 1
    mid1 = float(mids[j])
    return direction * (mid1 - mid0) / mid0 * 1e4


def collect_entry_micro(*, hours: float) -> Tuple[List[Dict[str, float]], int]:
    from antigravity.quant_pipeline.feeder_ipc import TickFrame
    from scripts.portfolio_runtime.features_incremental import IncrementalM2Features

    entries = load_shadow_entries(hours=hours)
    entry_secs: Set[int] = {int(t) for t, _ in entries}
    # also allow ±1s match
    for t, _ in entries:
        entry_secs.add(int(t) - 1)
        entry_secs.add(int(t) + 1)

    files = list_recent_tape_files(hours=hours)
    feats = IncrementalM2Features()
    rows: List[Dict[str, float]] = []
    cutoff_ms = int((datetime.now(JST) - timedelta(hours=hours)).timestamp() * 1000)

    for fp in files:
        arr = load_hour_arrays(fp)
        if arr is None:
            continue
        n = int(arr["n"])
        walls = arr["wall_ms"]
        mids = arr["mid"]
        for i in range(n):
            if walls[i] < cutoff_ms:
                continue
            prints = []
            if arr["print_buy_qty"][i] > 0:
                prints.append(("BUY", float(arr["ba"][i] or mids[i]), float(arr["print_buy_qty"][i])))
            if arr["print_sell_qty"][i] > 0:
                prints.append(("SELL", float(arr["bb"][i] or mids[i]), float(arr["print_sell_qty"][i])))
            fr = TickFrame(
                seq=i,
                wall_ms=int(walls[i]),
                board_wall_ms=int(walls[i]),
                bb=float(arr["bb"][i]),
                ba=float(arr["ba"][i]),
                mid=float(mids[i]),
                bb_sz=float(arr["bb_sz"][i]),
                ba_sz=float(arr["ba_sz"][i]),
                bid_depth5=float(arr["bid_depth5"][i]),
                ask_depth5=float(arr["ask_depth5"][i]),
                micro_skew_bp=float(arr["micro_skew_bp"][i]),
                prints=prints,
            )
            tip = feats.on_tick(fr)
            t_sec = int(walls[i] // 1000)
            pulse = any(abs(float(tip.get(k) or 0.0)) > 0 for k in TIP_KEYS)
            near_shadow = t_sec in entry_secs
            if not (pulse or near_shadow):
                continue
            direction = 0.0
            for k in TIP_KEYS:
                v = float(tip.get(k) or 0.0)
                if v != 0:
                    direction = 1.0 if v > 0 else -1.0
                    break
            if direction == 0 and near_shadow:
                direction = 1.0
            rows.append(
                {
                    "cancel_spike_no_taker": float(tip.get("cancel_spike_no_taker") or 0),
                    "book_replenish_ratio": float(tip.get("book_replenish_ratio") or 0),
                    "queue_depletion_rate_bid": float(tip.get("queue_depletion_rate_bid") or 0),
                    "queue_depletion_rate_ask": float(tip.get("queue_depletion_rate_ask") or 0),
                    "fwd_30s_bp": _fwd_bp(mids, walls, i, direction),
                    "direction": float(direction),
                    "shadow_entry": 1.0 if near_shadow else 0.0,
                }
            )
    return rows, len(entries)


def veto(row: Dict[str, float], *, spike_th: float, dep_th: float, rep_th: float) -> bool:
    if row["cancel_spike_no_taker"] >= spike_th:
        return True
    dep = max(row["queue_depletion_rate_bid"], row["queue_depletion_rate_ask"])
    if dep >= dep_th and row["book_replenish_ratio"] < rep_th:
        return True
    return False


def pick_thresholds(rows: List[Dict[str, float]]) -> Dict[str, Any]:
    spikes = [r["cancel_spike_no_taker"] for r in rows]
    reps = [r["book_replenish_ratio"] for r in rows]
    deps = [max(r["queue_depletion_rate_bid"], r["queue_depletion_rate_ask"]) for r in rows]
    qt = {
        "cancel_spike_no_taker": _qtable(spikes),
        "book_replenish_ratio": _qtable(reps),
        "queue_depletion_rate": _qtable(deps),
    }
    rep_p25 = _quantile(reps, 0.25)
    candidates: List[Dict[str, Any]] = []
    spike_cands = [
        _quantile(spikes, 0.75),
        _quantile(spikes, 0.90),
        _quantile(spikes, 0.95),
        0.45,
    ]
    dep_cands = [
        _quantile(deps, 0.75),
        _quantile(deps, 0.90),
        0.35,
    ]
    rep_cands = [rep_p25, _quantile(reps, 0.40), 0.25]
    for spike_th in spike_cands:
        for dep_th in dep_cands:
            for rep_th in rep_cands:
                if not all(math.isfinite(x) for x in (spike_th, dep_th, rep_th)):
                    continue
                flags = [veto(r, spike_th=spike_th, dep_th=dep_th, rep_th=rep_th) for r in rows]
                rate = sum(flags) / max(1, len(flags))
                if not (0.10 <= rate <= 0.20):
                    continue
                kept = [r for r, v in zip(rows, flags) if not v]
                vetoed = [r for r, v in zip(rows, flags) if v]
                mean_kept = statistics.fmean([r["fwd_30s_bp"] for r in kept]) if kept else 0.0
                mean_veto = statistics.fmean([r["fwd_30s_bp"] for r in vetoed]) if vetoed else 0.0
                score = (mean_kept - mean_veto) - abs(rate - 0.15) * 2.0
                candidates.append(
                    {
                        "cancel_spike_veto": round(float(spike_th), 4),
                        "depletion_veto": round(float(dep_th), 4),
                        "replenish_vacuum": round(float(rep_th), 4),
                        "veto_rate": round(rate, 4),
                        "mean_fwd_bp_kept": round(mean_kept, 4),
                        "mean_fwd_bp_vetoed": round(mean_veto, 4),
                        "delta_fwd_bp": round(mean_kept - mean_veto, 4),
                        "score": round(score, 4),
                    }
                )
    if not candidates:
        spike_th = _quantile(spikes, 0.90) if spikes else 0.45
        dep_th = _quantile(deps, 0.90) if deps else 0.35
        rep_th = rep_p25 if math.isfinite(rep_p25) else 0.25
        flags = [veto(r, spike_th=spike_th, dep_th=dep_th, rep_th=rep_th) for r in rows]
        rate = sum(flags) / max(1, len(flags))
        kept = [r for r, v in zip(rows, flags) if not v]
        vetoed = [r for r, v in zip(rows, flags) if v]
        mean_kept = statistics.fmean([r["fwd_30s_bp"] for r in kept]) if kept else 0.0
        mean_veto = statistics.fmean([r["fwd_30s_bp"] for r in vetoed]) if vetoed else 0.0
        chosen = {
            "cancel_spike_veto": round(float(spike_th), 4),
            "depletion_veto": round(float(dep_th), 4),
            "replenish_vacuum": round(float(rep_th), 4),
            "veto_rate": round(rate, 4),
            "mean_fwd_bp_kept": round(mean_kept, 4),
            "mean_fwd_bp_vetoed": round(mean_veto, 4),
            "delta_fwd_bp": round(mean_kept - mean_veto, 4),
            "score": None,
            "note": "fallback_no_candidate_in_10_20pct",
        }
    else:
        # Prefer candidates that improve forward bp (veto toxic), then score.
        nonneg = [c for c in candidates if (c.get("delta_fwd_bp") or 0) >= 0]
        pool = nonneg if nonneg else candidates
        chosen = max(pool, key=lambda c: (c.get("delta_fwd_bp") or 0, c.get("score") or 0))
        if not nonneg:
            chosen["note"] = (chosen.get("note") or "") + "|no_nonneg_delta_candidate"
    # Prefer shadow-entry-only veto rate as secondary metric
    shadow_rows = [r for r in rows if r.get("shadow_entry")]
    if shadow_rows:
        sh_flags = [
            veto(
                r,
                spike_th=chosen["cancel_spike_veto"],
                dep_th=chosen["depletion_veto"],
                rep_th=chosen["replenish_vacuum"],
            )
            for r in shadow_rows
        ]
        chosen["shadow_entry_veto_rate"] = round(sum(sh_flags) / len(sh_flags), 4)
        chosen["shadow_entry_n"] = len(shadow_rows)
    return {"quantiles": qt, "chosen": chosen, "candidates_n": len(candidates)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=48.0)
    ap.add_argument("--out", type=Path, default=OUT_CFG)
    args = ap.parse_args()
    t0 = time.time()
    rows, shadow_n = collect_entry_micro(hours=float(args.hours))
    result = pick_thresholds(rows)
    chosen = result["chosen"]
    cfg = {
        "schema_version": "a1_e2_microstructure.v1",
        "updated_at_jst": datetime.now(JST).isoformat(),
        "window_hours": float(args.hours),
        "entry_samples_n": len(rows),
        "shadow_entries_n": shadow_n,
        "quantiles": result["quantiles"],
        "thresholds": {
            "cancel_spike_veto": chosen["cancel_spike_veto"],
            "depletion_veto": chosen["depletion_veto"],
            "replenish_vacuum": chosen["replenish_vacuum"],
            "violent_wall_depletion": 0.55,
            "hard_p_hardstop": 0.65,
            "catastrophic_sl_bp": -90.0,
        },
        "calibration": {
            "veto_rate": chosen.get("veto_rate"),
            "shadow_entry_veto_rate": chosen.get("shadow_entry_veto_rate"),
            "shadow_entry_n": chosen.get("shadow_entry_n"),
            "mean_fwd_bp_kept": chosen.get("mean_fwd_bp_kept"),
            "mean_fwd_bp_vetoed": chosen.get("mean_fwd_bp_vetoed"),
            "delta_fwd_bp": chosen.get("delta_fwd_bp"),
            "candidates_n": result["candidates_n"],
            "note": chosen.get("note"),
        },
        "elapsed_s": round(time.time() - t0, 2),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(args.out)
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    print(f"[calibrate] wrote {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
