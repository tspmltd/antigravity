#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build distilled Entry EV LUT — V2 AGENT feature axes + 4-tier tags.

Axes: book_health × flow_regime × micro_env (AGENT pass_s2 / PASS hyp).
Tags: STRONG_FAVORABLE / NEUTRAL / WATCH_INLET / TOXIC_TAIL
  TOXIC_TAIL capped to ≤15% mass (worst EV cells with book collapse).
DuckDB threads=1 memory_limit=1GB. Observe-only.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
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

from scripts.research.entry_ev_observer import (  # noqa: E402
    DEFAULT_OBS_PATH,
    assign_v2_cell,
    book_support_bin,
    cell_key,
    cell_key_v2,
    flow_stability_bin,
    spread_bin,
)

JST = timezone(timedelta(hours=9))
OUT_LUT = ROOT / "data" / "config" / "distilled_entry_ev_lut.json"
MANIFEST = ROOT / "data" / "audit" / "agent_entry_features_manifest.json"
PRIOR = 5.0
TOXIC_TAIL_MAX_RATE = 0.15
STRONG_EV_BP = 1.5
STRONG_ZERO_MFE = 0.40
WATCH_EV_LO = -1.5
WATCH_EV_HI = 0.0
TOXIC_EV_BP = -1.5


def _safe(v: Any, default: float = 0.0) -> float:
    try:
        x = float(v)
        if not math.isfinite(x):
            return default
        return x
    except Exception:
        return default


def load_events(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    bak = path.with_suffix(path.suffix + ".1")
    if bak.exists():
        with bak.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    return rows


def join_traces(events: List[Dict[str, Any]], *, version: str = "v2") -> List[Dict[str, Any]]:
    """Join POST + FILL + PATH by trace_id (POST features frozen)."""
    posts: Dict[str, Dict[str, Any]] = {}
    fills: Dict[str, Dict[str, Any]] = {}
    paths: Dict[str, Dict[str, Any]] = {}
    for e in events:
        tid = str(e.get("trace_id") or "")
        if not tid:
            continue
        ev = str(e.get("event") or "")
        if ev == "POST_SNAPSHOT":
            posts[tid] = e
        elif ev == "FILL_RESULT":
            fills[tid] = e
        elif ev == "PATH_OUTCOME":
            paths[tid] = e
    out: List[Dict[str, Any]] = []
    for tid, p in posts.items():
        f = fills.get(tid) or {}
        path = paths.get(tid) or {}
        side = str(p.get("side") or "BUY")
        row = {
            "trace_id": tid,
            "source": p.get("source"),
            "strategy_id": p.get("strategy_id"),
            "side": side,
            "spread_bp": _safe(p.get("spread_bp")),
            "wobi_l1": _safe(p.get("wobi_l1")),
            "ofi_1s": _safe(p.get("ofi_1s")),
            "ofi_5s": _safe(p.get("ofi_5s")),
            "cancel_velocity_qty_1s": _safe(p.get("cancel_velocity_qty_1s")),
            "book_replenish_ratio": _safe(p.get("book_replenish_ratio"), 0.5),
            "queue_depletion_rate": _safe(p.get("queue_depletion_rate")),
            "micro_dev_bp": _safe(p.get("micro_dev_bp")),
            "posted": bool(p.get("posted", True)),
            "filled": bool(f.get("filled")) if f else False,
            "realized_pnl_bp": _safe(path.get("realized_pnl_bp")) if path else None,
            "hit_order": path.get("hit_order"),
            "zero_mfe": bool(path.get("zero_mfe")) if path else None,
            "mfe_bp": _safe(path.get("mfe_bp")) if path else None,
        }
        if version == "v1":
            sb = spread_bin(row["spread_bp"])
            fb = flow_stability_bin(row["ofi_1s"], row["ofi_5s"])
            bb = book_support_bin(row["wobi_l1"], row["book_replenish_ratio"], side)
            row["cell"] = cell_key(sb, fb, bb)
            row["spread_bin"] = sb
            row["flow_stability_bin"] = fb
            row["book_support_bin"] = bb
        else:
            v2 = assign_v2_cell(row, side)
            row.update(v2)
            row["cell"] = v2["cell"]
        out.append(row)
    return out


def bayes_rate(success: float, n: float, prior: float = PRIOR) -> float:
    return (success + prior * 0.5) / (n + prior) if (n + prior) > 0 else 0.5


def _raw_stats(rows: List[Dict[str, Any]], prior: float) -> Dict[str, Any]:
    n_post = len(rows)
    filled = [r for r in rows if r.get("filled")]
    n_fill = len(filled)
    p_fill = bayes_rate(float(n_fill), float(n_post), prior)
    with_path = [r for r in filled if r.get("realized_pnl_bp") is not None]
    n_path = len(with_path)
    mfe5 = sum(1 for r in with_path if r.get("hit_order") == "HIT_MFE_5_FIRST")
    zero = sum(1 for r in with_path if r.get("zero_mfe"))
    p_mfe5 = bayes_rate(float(mfe5), float(n_path), prior) if n_path else bayes_rate(0, 0, prior)
    zero_rate = bayes_rate(float(zero), float(n_path), prior) if n_path else bayes_rate(0, 0, prior)
    if n_path > 0:
        exp_pnl = sum(float(r["realized_pnl_bp"]) for r in with_path) / n_path
        exp_pnl = (exp_pnl * n_path) / (n_path + prior)
    else:
        exp_pnl = 0.0
    entry_ev = p_fill * exp_pnl
    return {
        "n_post": n_post,
        "n_fill": n_fill,
        "p_fill": round(p_fill, 6),
        "p_mfe5_before_mae4": round(p_mfe5, 6),
        "zero_mfe_rate": round(zero_rate, 6),
        "expected_pnl_if_filled_bp": round(exp_pnl, 6),
        "entry_ev_bp": round(entry_ev, 6),
    }


def _assign_v1_tag(entry_ev: float, zero_rate: float) -> str:
    if entry_ev > 0.5 and zero_rate < 0.45:
        return "FAVORABLE"
    if entry_ev < -0.5:
        return "TOXIC_INLET"
    return "NEUTRAL"


def _assign_v2_provisional(entry_ev: float, zero_rate: float, book_health_bin: int) -> str:
    if entry_ev > STRONG_EV_BP and zero_rate < STRONG_ZERO_MFE:
        return "STRONG_FAVORABLE"
    # physical collapse + clear negative EV → toxic candidate
    if book_health_bin == 0 and entry_ev < TOXIC_EV_BP:
        return "TOXIC_TAIL"
    if WATCH_EV_LO <= entry_ev <= WATCH_EV_HI:
        return "WATCH_INLET"
    if entry_ev < TOXIC_EV_BP and book_health_bin == 0:
        return "TOXIC_TAIL"
    if entry_ev < TOXIC_EV_BP:
        # negative EV without collapse → watch (exit-aware), not inlet veto
        return "WATCH_INLET"
    return "NEUTRAL"


def _cap_toxic_tail(
    table: Dict[str, Any], total_n: int, max_rate: float = TOXIC_TAIL_MAX_RATE
) -> None:
    """Downgrade excess TOXIC_TAIL → WATCH_INLET so mass ≤ max_rate."""
    if total_n <= 0:
        return
    toxic = [
        (ck, c)
        for ck, c in table.items()
        if c.get("regime_tag") == "TOXIC_TAIL" and int(c.get("n_post") or 0) > 0
    ]
    toxic.sort(key=lambda x: float(x[1].get("entry_ev_bp") or 0.0))  # worst first
    budget = int(math.floor(total_n * float(max_rate)))
    used = 0
    for ck, c in toxic:
        n = int(c.get("n_post") or 0)
        if used + n <= budget:
            used += n
            continue
        # overflow → demote to WATCH (entry passes, exit sharpens)
        c["regime_tag"] = "WATCH_INLET"
        c["toxic_demoted"] = True
        c["toxic_demote_reason"] = "TAIL_RATE_CAP"


def build_lut(
    traces: List[Dict[str, Any]],
    *,
    prior: float = PRIOR,
    version: str = "v2",
    force_neutral: bool = False,
    toxic_tail_enabled: bool = True,
) -> Dict[str, Any]:
    cells: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for t in traces:
        cells[str(t["cell"])].append(t)

    table: Dict[str, Any] = {}
    for ck, rows in sorted(cells.items()):
        st = _raw_stats(rows, prior)
        if version == "v1":
            parts = ck.split(":")
            tag = _assign_v1_tag(st["entry_ev_bp"], st["zero_mfe_rate"])
            if force_neutral:
                tag = "NEUTRAL"
            table[ck] = {
                "spread_bin": int(parts[0]) if len(parts) == 3 else 0,
                "flow_stability_bin": int(parts[1]) if len(parts) == 3 else 0,
                "book_support_bin": int(parts[2]) if len(parts) == 3 else 0,
                **st,
                "regime_tag": tag,
            }
        else:
            # v2:v2:bh:fr:me OR v2:bh:fr:me
            parts = ck.split(":")
            if parts and parts[0] == "v2" and len(parts) == 4:
                bh, fr, me = int(parts[1]), int(parts[2]), int(parts[3])
            elif len(parts) == 3:
                bh, fr, me = int(parts[0]), int(parts[1]), int(parts[2])
            else:
                bh = fr = me = 1
            tag = _assign_v2_provisional(st["entry_ev_bp"], st["zero_mfe_rate"], bh)
            if force_neutral or not toxic_tail_enabled:
                if tag == "TOXIC_TAIL":
                    tag = "WATCH_INLET"
            table[ck] = {
                "book_health_bin": bh,
                "flow_regime_bin": fr,
                "micro_env_bin": me,
                **st,
                "regime_tag": tag,
            }

    # fill full grid
    if version == "v1":
        for s in range(3):
            for f in range(3):
                for b in range(3):
                    ck = cell_key(s, f, b)
                    if ck not in table:
                        table[ck] = {
                            "spread_bin": s,
                            "flow_stability_bin": f,
                            "book_support_bin": b,
                            "n_post": 0,
                            "n_fill": 0,
                            "p_fill": round(bayes_rate(0, 0, prior), 6),
                            "p_mfe5_before_mae4": round(bayes_rate(0, 0, prior), 6),
                            "zero_mfe_rate": round(bayes_rate(0, 0, prior), 6),
                            "expected_pnl_if_filled_bp": 0.0,
                            "entry_ev_bp": 0.0,
                            "regime_tag": "NEUTRAL",
                        }
    else:
        for bh in range(3):
            for fr in range(3):
                for me in range(3):
                    ck = cell_key_v2(bh, fr, me)
                    if ck not in table:
                        table[ck] = {
                            "book_health_bin": bh,
                            "flow_regime_bin": fr,
                            "micro_env_bin": me,
                            "n_post": 0,
                            "n_fill": 0,
                            "p_fill": round(bayes_rate(0, 0, prior), 6),
                            "p_mfe5_before_mae4": round(bayes_rate(0, 0, prior), 6),
                            "zero_mfe_rate": round(bayes_rate(0, 0, prior), 6),
                            "expected_pnl_if_filled_bp": 0.0,
                            "entry_ev_bp": 0.0,
                            "regime_tag": "NEUTRAL",
                        }
        if toxic_tail_enabled and not force_neutral:
            _cap_toxic_tail(table, len(traces), TOXIC_TAIL_MAX_RATE)

    now = datetime.now(JST).isoformat()
    manifest_ref = str(MANIFEST.relative_to(ROOT)) if MANIFEST.exists() else None
    return {
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "built_jst": now,
        "lut_version": version,
        "prior": prior,
        "n_traces": len(traces),
        "n_cells": len(table),
        "tag_schema": (
            ["FAVORABLE", "NEUTRAL", "TOXIC_INLET"]
            if version == "v1"
            else ["STRONG_FAVORABLE", "NEUTRAL", "WATCH_INLET", "TOXIC_TAIL"]
        ),
        "toxic_tail_max_rate": TOXIC_TAIL_MAX_RATE if version == "v2" else None,
        "agent_manifest": manifest_ref,
        "table": table,
    }


def maybe_duckdb_asof_enrich(traces: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Optional DuckDB ASOF against feature_lake — best-effort, non-fatal."""
    try:
        import duckdb
    except Exception:
        print("[entry_ev_lut] duckdb_unavailable skip_asof", flush=True)
        return traces
    lake = ROOT / "data" / "feature_lake"
    if not lake.exists():
        print("[entry_ev_lut] feature_lake_missing skip_asof", flush=True)
        return traces
    try:
        con = duckdb.connect()
        con.execute("SET threads TO 1")
        con.execute("SET memory_limit = '1GB'")
        n_files = len(list(lake.glob("date=*/hour=*.parquet")))
        con.close()
        print(f"[entry_ev_lut] duckdb_ok feature_lake_files={n_files} asof=POST_frozen_primary", flush=True)
    except Exception as exc:
        print(f"[entry_ev_lut] duckdb_error {type(exc).__name__}:{exc}", flush=True)
    return traces


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Build distilled_entry_ev_lut.json")
    ap.add_argument("--obs", type=Path, default=DEFAULT_OBS_PATH)
    ap.add_argument("--out", type=Path, default=OUT_LUT)
    ap.add_argument("--prior", type=float, default=PRIOR)
    ap.add_argument("--version", choices=("v1", "v2"), default="v2")
    ap.add_argument("--force-neutral", action="store_true")
    ap.add_argument("--no-toxic-tail", action="store_true")
    args = ap.parse_args(argv)

    events = load_events(args.obs)
    traces = join_traces(events, version=args.version)
    traces = maybe_duckdb_asof_enrich(traces)
    lut = build_lut(
        traces,
        prior=float(args.prior),
        version=args.version,
        force_neutral=bool(args.force_neutral),
        toxic_tail_enabled=not bool(args.no_toxic_tail),
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(args.out.suffix + ".tmp")
    tmp.write_text(json.dumps(lut, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)

    tags: Dict[str, int] = defaultdict(int)
    for c in (lut.get("table") or {}).values():
        tags[str(c.get("regime_tag"))] += 1
    print(
        f"[entry_ev_lut] out={args.out} version={args.version} n_traces={lut['n_traces']} "
        f"n_cells={lut['n_cells']} tags={dict(tags)} prior={args.prior}",
        flush=True,
    )
    for ck, c in sorted((lut.get("table") or {}).items()):
        if c.get("n_post", 0) > 0:
            print(
                f"[entry_ev_lut] cell={ck} n_post={c['n_post']} n_fill={c['n_fill']} "
                f"p_fill={c['p_fill']:.4f} entry_ev_bp={c['entry_ev_bp']:+.4f} "
                f"zero_mfe_rate={c['zero_mfe_rate']:.4f} tag={c['regime_tag']}",
                flush=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
