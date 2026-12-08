#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Batch offline BT summary across available ledgers / Alpha fills / MM fills.

Discovers present sources; records missing paths as facts (no fabrication).
Does NOT touch Feeder/RT100/Alpha processes, systemd, data/config, or
data/audit/experiment_ledger.jsonl.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY=False AUTO_APPLY_LIVE=False.
DuckDB (feature_lake inventory only): threads=1 memory_limit=512MB.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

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

JST = timezone(timedelta(hours=9))
OUT_DIR = ROOT / "data" / "research" / "bt_batch_summary"
OUT_JSON = OUT_DIR / "all_bt_results.json"
OUT_MD = OUT_DIR / "all_bt_results.md"

TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
MID_HORIZON = ROOT / "data" / "mm_research" / "mid_horizon_lab"
FILLS_JSONL = ROOT / "data" / "mm_research" / "fills.jsonl"
FEATURE_LAKE = ROOT / "data" / "feature_lake"
LIVE_PREP = ROOT / "data" / "mm_research" / "live_prep_ledger_csr573.jsonl"
AUDIT_DIR = ROOT / "data" / "audit"
ALPHA_EVENTS = Path(
    os.environ.get(
        "ALPHA_EVENTS_DIR",
        "/home/azureuser/gapcore-platform-alpha/logs/shadow/resident",
    )
)
ALPHA_ABC = Path(
    "/home/azureuser/gapcore-platform-alpha/data/research/abc_decomp_20261208"
)

STRAT_OVERHEAT = "TF_OVERHEAT_STALL_900"
STRAT_BREAKOUT = "TF_BREAKOUT_FLOW_EV_900"
STRAT_TAKER = "TF_TAKER_TREND_VR20_IMB85_120"
STRAT_MODELD = "MS1x2_PROT_MODEL_D"
STRAT_P2 = "P2_VR1_3STATE"
STRAT_P1 = "P1_MS1_CSR521"
TF_STRATS = (STRAT_OVERHEAT, STRAT_BREAKOUT, STRAT_TAKER)
TAKER_RT_FRICTION_BP = 2.5  # 1.25bp × 2 (round-trip assumption)
MAKER_RT_FRICTION_BP = 0.0


@dataclass
class TradeRow:
    strategy_id: str
    side: str
    entry_ts: float
    exit_ts: float
    pnl_bp: float
    entry_px: float = 0.0
    exit_px: float = 0.0
    source: str = ""
    gate_flags: Optional[Dict[str, Any]] = None


@dataclass
class MetricRow:
    label: str
    axis: str
    trades_n: int
    total_net_bp: float
    winrate_pct: float
    pf: Optional[float]
    max_dd_bp: float
    calmar_ratio: Optional[float]
    notes: str = ""


def _parse_ts(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        if isinstance(v, (int, float)):
            fv = float(v)
            if fv > 1e14:
                return fv / 1000.0
            if fv > 1e12:
                return fv / 1000.0
            return fv
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    except Exception:
        return None


def _fmt_ts(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), JST).isoformat()


def metrics_from_pnls(
    pnls: Sequence[float],
    *,
    label: str,
    axis: str,
    notes: str = "",
) -> MetricRow:
    """PF / MaxDD / Calmar from causal pnl sequence (entry-ordered)."""
    arr = [float(x) for x in pnls]
    n = len(arr)
    if n == 0:
        return MetricRow(label, axis, 0, 0.0, 0.0, None, 0.0, None, notes)
    total = float(sum(arr))
    wins = sum(1 for x in arr if x > 0)
    gp = float(sum(x for x in arr if x > 0))
    gl = float(sum(-x for x in arr if x < 0))
    if gl > 0:
        pf: Optional[float] = gp / gl
    elif gp > 0:
        pf = None  # encode +inf as null + note
        notes = (notes + "; PF=+inf").strip("; ")
    else:
        pf = None
    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    for x in arr:
        eq += x
        if eq > peak:
            peak = eq
        dd = eq - peak
        if dd < max_dd:
            max_dd = dd
    calmar = (total / abs(max_dd)) if abs(max_dd) > 1e-12 else None
    return MetricRow(
        label=label,
        axis=axis,
        trades_n=n,
        total_net_bp=round(total, 6),
        winrate_pct=round(100.0 * wins / n, 4),
        pf=(None if pf is None else round(pf, 6)),
        max_dd_bp=round(max_dd, 6),
        calmar_ratio=(None if calmar is None else round(calmar, 6)),
        notes=notes,
    )


def discover_sources() -> Dict[str, Any]:
    """List expected paths; mark present/missing without inventing content."""
    candidates = {
        "tf_dryrun_ledger": TF_LEDGER,
        "unified_ledger": UNIFIED_LEDGER,
        "mid_horizon_lab": MID_HORIZON,
        "fills_jsonl": FILLS_JSONL,
        "feature_lake": FEATURE_LAKE,
        "live_prep_ledger_csr573": LIVE_PREP,
        "alpha_events_dir": ALPHA_EVENTS,
        "alpha_abc_decomp": ALPHA_ABC,
        "audit_dir": AUDIT_DIR,
    }
    out: Dict[str, Any] = {}
    for name, path in candidates.items():
        st: Dict[str, Any] = {
            "path": str(path),
            "exists": path.exists(),
        }
        if path.exists():
            if path.is_file():
                st["bytes"] = int(path.stat().st_size)
                st["mtime_jst"] = _fmt_ts(path.stat().st_mtime)
            else:
                files = list(path.rglob("*"))
                file_n = sum(1 for p in files if p.is_file())
                st["file_n"] = file_n
                st["mtime_jst"] = _fmt_ts(path.stat().st_mtime)
        out[name] = st
    # audit *_bt.json
    bt_jsons = sorted(AUDIT_DIR.glob("*_bt.json")) if AUDIT_DIR.exists() else []
    out["audit_bt_jsons"] = {
        "exists": bool(bt_jsons),
        "paths": [str(p) for p in bt_jsons],
        "n": len(bt_jsons),
    }
    return out


def inventory_feature_lake() -> Dict[str, Any]:
    """Read-only inventory via DuckDB (no BT labels assumed)."""
    if not FEATURE_LAKE.exists():
        return {"status": "MISSING", "path": str(FEATURE_LAKE)}
    parts = sorted(FEATURE_LAKE.glob("date=*/hour=*.parquet"))
    info: Dict[str, Any] = {
        "status": "PRESENT",
        "path": str(FEATURE_LAKE),
        "parquet_n": len(parts),
        "parts_sample": [str(p.relative_to(FEATURE_LAKE)) for p in parts[:12]],
        "trade_rows": "INSUFFICIENT_DATA",
        "note": "feature_lake has features only; no strategy trade labels for BT metrics",
    }
    if not parts:
        return info
    try:
        import duckdb

        con = duckdb.connect(database=":memory:")
        con.execute("SET threads TO 1")
        con.execute("SET memory_limit = '512MB'")
        # count rows on first/last part only (low load)
        first = str(parts[0])
        last = str(parts[-1])
        n0 = con.execute(f"SELECT COUNT(*) FROM read_parquet('{first}')").fetchone()[0]
        n1 = con.execute(f"SELECT COUNT(*) FROM read_parquet('{last}')").fetchone()[0]
        cols = [
            r[0]
            for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{first}')").fetchall()
        ]
        leak = [c for c in cols if any(c.startswith(p) for p in ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_"))]
        if leak:
            raise AssertionError(f"FUTURE_LEAK_COLUMNS: {leak}")
        info["first_part_rows"] = int(n0)
        info["last_part_rows"] = int(n1)
        info["columns_n"] = len(cols)
        con.close()
    except Exception as e:
        info["duckdb_error"] = str(e)
    return info


def load_mm_fills_trades(path: Path = FILLS_JSONL) -> List[TradeRow]:
    """Pair MM reduce/close rows that already carry entry_ts + realized_pnl_bp."""
    out: List[TradeRow] = []
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            if o.get("event") not in ("close", "reduce"):
                continue
            if o.get("realized_pnl_bp") is None:
                continue
            entry = _parse_ts(o.get("entry_ts"))
            exit_ = _parse_ts(o.get("ts"))
            if entry is None or exit_ is None or exit_ < entry:
                continue
            # closing side in file is the fill side; open side opposite of inventory sign
            side = str(o.get("side") or "BUY").upper()
            # For long inventory, close is sell; reconstruct entry side as BUY if inventory was +
            # Prefer entry_price path: if close side sell → was long
            entry_side = "SELL" if side in ("BUY", "B", "LONG") else "BUY"
            out.append(
                TradeRow(
                    strategy_id="MM_AGGRESSIVE_FILLS",
                    side=entry_side,
                    entry_ts=float(entry),
                    exit_ts=float(exit_),
                    pnl_bp=float(o["realized_pnl_bp"]),
                    entry_px=float(o.get("entry_price") or o.get("avg_entry") or 0.0),
                    exit_px=float(o.get("price") or 0.0),
                    source="fills.jsonl",
                    gate_flags={
                        "observe_would_pause_csnt": bool(o.get("observe_would_pause_csnt")),
                        "board_env_csnt": bool(o.get("board_env_csnt")),
                        "board_env_fake_bo": bool(o.get("board_env_fake_bo")),
                        "wire": o.get("wire"),
                        "enforce": o.get("enforce"),
                        "reason": o.get("reason"),
                    },
                )
            )
    out.sort(key=lambda t: (t.entry_ts, t.exit_ts))
    # causal order check
    for a, b in zip(out, out[1:]):
        assert a.entry_ts <= b.entry_ts, "NON_CAUSAL_ENTRY_ORDER"
    return out


def _alpha_event_files(events_dir: Path) -> List[Path]:
    if not events_dir.exists():
        return []
    files = [events_dir / "events.jsonl"]
    # rotated shards older → newer numeric; read older first for chronology
    rotated = []
    for p in events_dir.glob("events.jsonl.*"):
        suf = p.name.split(".")[-1]
        if suf.isdigit():
            rotated.append((int(suf), p))
    rotated.sort(key=lambda x: -x[0])  # .N large = older typically
    files = [p for _, p in rotated] + [events_dir / "events.jsonl"]
    return [p for p in files if p.exists()]


def load_alpha_virtual_fills(events_dir: Path = ALPHA_EVENTS) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for fp in _alpha_event_files(events_dir):
        with fp.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("event") != "virtual_fill":
                    continue
                if ev.get("applied") is False:
                    continue
                ts = _parse_ts(ev.get("ts"))
                if ts is None:
                    continue
                sid = str(ev.get("strategy_id") or "")
                if not sid:
                    continue
                try:
                    qty = int(ev.get("qty_lots") or 0)
                except Exception:
                    qty = 0
                if qty == 0:
                    continue
                try:
                    px = float(ev.get("fill_price") or 0.0)
                except Exception:
                    continue
                if px <= 0:
                    continue
                rows.append(
                    {
                        "ts": ts,
                        "strategy_id": sid,
                        "qty_lots": qty,
                        "fill_price": px,
                        "order_role": str(ev.get("order_role") or ""),
                        "comparison_valid": ev.get("comparison_valid"),
                    }
                )
    rows.sort(key=lambda r: (r["ts"], r["strategy_id"]))
    return rows


def pair_alpha_fills_to_trades(fills: List[Dict[str, Any]]) -> List[TradeRow]:
    """LIFO inventory pairing; pnl_bp from price path (no future beyond exit fill)."""
    stacks: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    trades: List[TradeRow] = []
    for f in fills:
        sid = f["strategy_id"]
        qty = int(f["qty_lots"])
        px = float(f["fill_price"])
        ts = float(f["ts"])
        remaining = qty
        # close against opposite stack first
        while remaining != 0 and stacks[sid]:
            top = stacks[sid][-1]
            if (top["qty"] > 0 and remaining > 0) or (top["qty"] < 0 and remaining < 0):
                break  # same direction → open/add
            close_n = min(abs(remaining), abs(int(top["qty"])))
            # top qty >0 means long inventory
            if int(top["qty"]) > 0:
                side = "BUY"
                pnl_bp = (px - top["px"]) / top["px"] * 10000.0 * close_n
                top["qty"] = int(top["qty"]) - close_n
                remaining = int(remaining) + close_n
            else:
                side = "SELL"
                pnl_bp = (top["px"] - px) / top["px"] * 10000.0 * close_n
                top["qty"] = int(top["qty"]) + close_n
                remaining = int(remaining) - close_n
            trades.append(
                TradeRow(
                    strategy_id=sid,
                    side=side,
                    entry_ts=float(top["ts"]),
                    exit_ts=ts,
                    pnl_bp=float(pnl_bp),
                    entry_px=float(top["px"]),
                    exit_px=px,
                    source="alpha_events_virtual_fill",
                    gate_flags={
                        "comparison_valid": f.get("comparison_valid"),
                        "entry_role": top.get("order_role"),
                        "exit_role": f.get("order_role"),
                    },
                )
            )
            if int(top["qty"]) == 0:
                stacks[sid].pop()
        if remaining != 0:
            stacks[sid].append(
                {
                    "ts": ts,
                    "px": px,
                    "qty": remaining,
                    "order_role": f.get("order_role"),
                }
            )
    trades.sort(key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    for a, b in zip(trades, trades[1:]):
        assert a.entry_ts <= b.entry_ts, "NON_CAUSAL_ALPHA_TRADES"
    return trades


def load_tf_ledger_trades(path: Path = TF_LEDGER) -> List[TradeRow]:
    """Load TF ledger rows without importing numpy-heavy portfolio module."""
    out: List[TradeRow] = []
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            sid = str(o.get("strategy_id") or "")
            if sid not in TF_STRATS:
                continue
            if o.get("pnl_bp") is None:
                continue
            entry = _parse_ts(o.get("entry_ts") or o.get("entry_time"))
            exit_ = _parse_ts(o.get("exit_ts") or o.get("exit_time"))
            if entry is None or exit_ is None or exit_ < entry:
                continue
            out.append(
                TradeRow(
                    strategy_id=sid,
                    side=str(o.get("side") or "BUY").upper(),
                    entry_ts=float(entry),
                    exit_ts=float(exit_),
                    pnl_bp=float(o["pnl_bp"]),
                    entry_px=float(o.get("entry_px") or o.get("entry_price") or 0.0),
                    exit_px=float(o.get("exit_px") or o.get("exit_price") or 0.0),
                    source="tf_dryrun_ledger",
                )
            )
    out.sort(key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    return out


@dataclass
class _PFTrade:
    strategy_id: str
    side: str
    entry_ts: float
    exit_ts: float
    pnl_bp: float
    entry_px: float = 0.0
    exit_px: float = 0.0

    @property
    def sign(self) -> int:
        return 1 if self.side.upper() in ("BUY", "LONG", "B") else -1


def to_portfolio_trades(rows: List[TradeRow]) -> List[_PFTrade]:
    return [
        _PFTrade(
            strategy_id=r.strategy_id,
            side=r.side,
            entry_ts=r.entry_ts,
            exit_ts=r.exit_ts,
            pnl_bp=r.pnl_bp,
            entry_px=r.entry_px,
            exit_px=r.exit_px,
        )
        for r in rows
        if r.strategy_id in TF_STRATS
    ]


def _open_trend_same_dir(open_pos: List[_PFTrade], entry: _PFTrade) -> bool:
    for tr in open_pos:
        if tr.strategy_id not in (STRAT_BREAKOUT, STRAT_TAKER):
            continue
        if tr.strategy_id == entry.strategy_id:
            continue
        if tr.entry_ts <= entry.entry_ts < tr.exit_ts and tr.sign == entry.sign:
            return True
    return False


def sim_m1(trades: List[_PFTrade]) -> MetricRow:
    ordered = sorted(trades, key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    return metrics_from_pnls(
        [t.pnl_bp for t in ordered],
        label="ALPHA_TF_M1_PARALLEL",
        axis="portfolio",
        notes="independent 1.0x parallel",
    )


def sim_m2(trades: List[_PFTrade]) -> Tuple[MetricRow, List[float]]:
    ordered = sorted(trades, key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    open_pos: List[_PFTrade] = []
    skipped = 0
    pnls: List[float] = []
    netted = 0
    credit = 0.0
    for t in ordered:
        open_pos = [p for p in open_pos if p.exit_ts > t.entry_ts]
        if t.strategy_id in (STRAT_BREAKOUT, STRAT_TAKER):
            if _open_trend_same_dir(open_pos, t):
                skipped += 1
                continue
        if t.strategy_id == STRAT_OVERHEAT:
            for p in open_pos:
                if p.strategy_id in (STRAT_BREAKOUT, STRAT_TAKER) and p.sign != t.sign:
                    if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                        netted += 1
                        credit += 1.0
        elif t.strategy_id in (STRAT_BREAKOUT, STRAT_TAKER):
            for p in open_pos:
                if p.strategy_id == STRAT_OVERHEAT and p.sign != t.sign:
                    if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                        netted += 1
                        credit += 1.0
        open_pos.append(t)
        pnls.append(float(t.pnl_bp))
    if credit > 0 and pnls:
        pnls[-1] = pnls[-1] + credit
    row = metrics_from_pnls(
        pnls,
        label="ALPHA_TF_M2_CAP_NETTING",
        axis="portfolio",
        notes=f"skipped_dup={skipped}; netted={netted}; netting_save_bp={credit}",
    )
    return row, pnls


def sim_m3(trades: List[_PFTrade]) -> MetricRow:
    ordered = sorted(trades, key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    open_pos: List[_PFTrade] = []
    skipped = 0
    pnls: List[float] = []
    netted = 0
    credit = 0.0
    for t in ordered:
        open_pos = [p for p in open_pos if p.exit_ts > t.entry_ts]
        if t.strategy_id in (STRAT_BREAKOUT, STRAT_TAKER):
            if _open_trend_same_dir(open_pos, t):
                skipped += 1
                continue
        w = 1.5 if t.strategy_id == STRAT_OVERHEAT else 1.0
        if t.strategy_id == STRAT_OVERHEAT:
            for p in open_pos:
                if p.strategy_id in (STRAT_BREAKOUT, STRAT_TAKER) and p.sign != t.sign:
                    if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                        netted += 1
                        credit += 1.0 * min(w, 1.0)
        elif t.strategy_id in (STRAT_BREAKOUT, STRAT_TAKER):
            for p in open_pos:
                if p.strategy_id == STRAT_OVERHEAT and p.sign != t.sign:
                    if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                        netted += 1
                        credit += 1.0 * min(w, 1.5)
        open_pos.append(t)
        pnls.append(float(t.pnl_bp) * w)
    if credit > 0 and pnls:
        pnls[-1] = pnls[-1] + credit
    return metrics_from_pnls(
        pnls,
        label="ALPHA_TF_M3_CAP_NETTING_WEIGHTED",
        axis="portfolio",
        notes=f"skipped_dup={skipped}; netted={netted}; OH weight=1.5",
    )


def apply_cost(pnls: Sequence[float], friction_bp: float) -> List[float]:
    return [float(x) - float(friction_bp) for x in pnls]


def run_batch() -> Dict[str, Any]:
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY is False
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    sources = discover_sources()
    feature_inv = inventory_feature_lake()
    rows: List[MetricRow] = []
    missing: List[str] = []
    used: Dict[str, Any] = {}

    for key, meta in sources.items():
        if key == "audit_bt_jsons":
            if not meta.get("exists"):
                missing.append("audit *_bt.json (none found)")
            continue
        if not meta.get("exists"):
            missing.append(f"{key}: {meta.get('path')}")

    # --- MM fills baseline + gates + cost ---
    mm_trades = load_mm_fills_trades(FILLS_JSONL)
    if mm_trades:
        used["mm_fills"] = {
            "n": len(mm_trades),
            "entry_first_jst": _fmt_ts(mm_trades[0].entry_ts),
            "entry_last_jst": _fmt_ts(mm_trades[-1].entry_ts),
            "path": str(FILLS_JSONL),
        }
        mm_pnls = [t.pnl_bp for t in mm_trades]
        rows.append(
            metrics_from_pnls(
                mm_pnls,
                label="MM_AGGRESSIVE_FILLS",
                axis="baseline_single",
                notes="fills.jsonl close/reduce realized_pnl_bp",
            )
        )
        rows.append(
            metrics_from_pnls(
                apply_cost(mm_pnls, MAKER_RT_FRICTION_BP),
                label="MM_AGGRESSIVE_FILLS_maker_cost0",
                axis="cost_sensitivity",
                notes=f"friction_bp={MAKER_RT_FRICTION_BP}",
            )
        )
        rows.append(
            metrics_from_pnls(
                apply_cost(mm_pnls, TAKER_RT_FRICTION_BP),
                label="MM_AGGRESSIVE_FILLS_taker_friction",
                axis="cost_sensitivity",
                notes=f"friction_bp={TAKER_RT_FRICTION_BP}",
            )
        )
        gated = [
            t
            for t in mm_trades
            if not (t.gate_flags or {}).get("observe_would_pause_csnt")
        ]
        rows.append(
            metrics_from_pnls(
                [t.pnl_bp for t in gated],
                label="MM_FILLS_gate_exclude_csnt_pause",
                axis="gate_variant",
                notes=f"kept={len(gated)}/{len(mm_trades)}",
            )
        )
        gated2 = [
            t for t in mm_trades if not (t.gate_flags or {}).get("board_env_fake_bo")
        ]
        rows.append(
            metrics_from_pnls(
                [t.pnl_bp for t in gated2],
                label="MM_FILLS_gate_exclude_fake_bo",
                axis="gate_variant",
                notes=f"kept={len(gated2)}/{len(mm_trades)}",
            )
        )
    else:
        missing.append("mm_fills_trades: empty or file missing")

    # --- Alpha virtual fills → TF / LaneB / ModelD ---
    alpha_fills = load_alpha_virtual_fills(ALPHA_EVENTS)
    alpha_trades = pair_alpha_fills_to_trades(alpha_fills) if alpha_fills else []
    if alpha_trades:
        used["alpha_virtual_fills"] = {
            "fills_n": len(alpha_fills),
            "trades_n": len(alpha_trades),
            "by_strategy": dict(Counter(t.strategy_id for t in alpha_trades)),
            "entry_first_jst": _fmt_ts(alpha_trades[0].entry_ts),
            "entry_last_jst": _fmt_ts(alpha_trades[-1].entry_ts),
            "path": str(ALPHA_EVENTS),
        }
        for sid in TF_STRATS + (STRAT_MODELD, STRAT_P2, STRAT_P1):
            subset = [t for t in alpha_trades if t.strategy_id == sid]
            if not subset:
                rows.append(
                    MetricRow(
                        label=f"ALPHA_{sid}",
                        axis="baseline_single",
                        trades_n=0,
                        total_net_bp=0.0,
                        winrate_pct=0.0,
                        pf=None,
                        max_dd_bp=0.0,
                        calmar_ratio=None,
                        notes="no paired RTs in scanned shards",
                    )
                )
                continue
            pnls = [t.pnl_bp for t in subset]
            rows.append(
                metrics_from_pnls(
                    pnls,
                    label=f"ALPHA_{sid}",
                    axis="baseline_single",
                    notes="LIFO pair price-path bp from virtual_fill",
                )
            )
            rows.append(
                metrics_from_pnls(
                    apply_cost(pnls, TAKER_RT_FRICTION_BP),
                    label=f"ALPHA_{sid}_taker_friction",
                    axis="cost_sensitivity",
                    notes=f"friction_bp={TAKER_RT_FRICTION_BP}",
                )
            )

        # Portfolio M1/M2/M3 on Alpha TF trades (numpy-free inline sims)
        pf_trades = to_portfolio_trades(alpha_trades)
        used["alpha_tf_portfolio_trades_n"] = len(pf_trades)
        if pf_trades:
            rows.append(sim_m1(pf_trades))
            m2_row, m2_pnls = sim_m2(pf_trades)
            rows.append(m2_row)
            rows.append(sim_m3(pf_trades))
            md = [t for t in alpha_trades if t.strategy_id == STRAT_MODELD]
            combo_events: List[Tuple[float, float]] = []
            # rebuild accepted M2 entries for merge with ModelD by entry_ts
            ordered = sorted(pf_trades, key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
            open_pos2: List[_PFTrade] = []
            credit = 0.0
            for t in ordered:
                open_pos2 = [p for p in open_pos2 if p.exit_ts > t.entry_ts]
                if t.strategy_id in (STRAT_BREAKOUT, STRAT_TAKER):
                    if _open_trend_same_dir(open_pos2, t):
                        continue
                if t.strategy_id == STRAT_OVERHEAT:
                    for p in open_pos2:
                        if p.strategy_id in (STRAT_BREAKOUT, STRAT_TAKER) and p.sign != t.sign:
                            if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                                credit += 1.0
                elif t.strategy_id in (STRAT_BREAKOUT, STRAT_TAKER):
                    for p in open_pos2:
                        if p.strategy_id == STRAT_OVERHEAT and p.sign != t.sign:
                            if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                                credit += 1.0
                open_pos2.append(t)
                combo_events.append((float(t.entry_ts), float(t.pnl_bp)))
            for t in md:
                combo_events.append((float(t.entry_ts), float(t.pnl_bp)))
            combo_events.sort(key=lambda x: x[0])
            combo_pnls = [p for _, p in combo_events]
            if credit > 0 and combo_pnls:
                combo_pnls[-1] = combo_pnls[-1] + credit
            rows.append(
                metrics_from_pnls(
                    combo_pnls,
                    label="ALPHA_M2_PLUS_MODELD",
                    axis="portfolio",
                    notes=(
                        f"M2+ModelD entry-ordered; ModelD_n={len(md)}; "
                        "unified_ledger MISSING so no CF ModelD"
                    ),
                )
            )
    else:
        missing.append("alpha_virtual_fill_trades: none paired")

    # --- TF ledger path (if present) ---
    tf_ledger_trades = load_tf_ledger_trades(TF_LEDGER)
    if tf_ledger_trades:
        used["tf_dryrun_ledger"] = {"n": len(tf_ledger_trades)}
        pf_trades = to_portfolio_trades(tf_ledger_trades)
        r1 = sim_m1(pf_trades)
        r1.label = "LEDGER_TF_M1_PARALLEL"
        r1.notes = "source=tf_dryrun_ledger"
        rows.append(r1)
        r2, _ = sim_m2(pf_trades)
        r2.label = "LEDGER_TF_M2_CAP_NETTING"
        r2.notes = (r2.notes or "") + "; source=tf_dryrun_ledger"
        rows.append(r2)
        r3 = sim_m3(pf_trades)
        r3.label = "LEDGER_TF_M3_CAP_NETTING_WEIGHTED"
        r3.notes = (r3.notes or "") + "; source=tf_dryrun_ledger"
        rows.append(r3)

    # --- live_prep scorecard snapshot (not full BT; report as scorecard axis) ---
    if LIVE_PREP.exists():
        try:
            last = None
            with LIVE_PREP.open() as fp:
                for line in fp:
                    if line.strip():
                        last = json.loads(line)
            if last and isinstance(last.get("strategies"), dict):
                used["live_prep_ledger"] = {
                    "ts_jst": last.get("ts_jst"),
                    "strategies": list(last["strategies"].keys()),
                }
                for sid, st in last["strategies"].items():
                    s24 = st.get("stats_24h_gross") or {}
                    cost = st.get("stats_24h_costed") or st.get("buffer_trades") or {}
                    n = int(s24.get("total_trades") or cost.get("n") or st.get("lifetime_n") or 0)
                    # scorecard lacks per-trade series → MaxDD/PF/Calmar INSUFFICIENT from this file alone
                    rows.append(
                        MetricRow(
                            label=f"LIVE_PREP_{sid}",
                            axis="scorecard_snapshot",
                            trades_n=n,
                            total_net_bp=float(
                                cost.get("net_round_trip_sum")
                                or cost.get("net_round_trip_bp")
                                or s24.get("pnl_bp")
                                or st.get("lifetime_gross_bp")
                                or 0.0
                            ),
                            winrate_pct=float(s24.get("win_rate_pct") or 0.0),
                            pf=None,
                            max_dd_bp=0.0,
                            calmar_ratio=None,
                            notes="INSUFFICIENT_DATA for PF/MaxDD/Calmar (aggregate snapshot only)",
                        )
                    )
        except Exception as e:
            missing.append(f"live_prep_parse_error: {e}")

    # --- ABC TF_TT valid cohort metrics if present ---
    abc = ALPHA_ABC / "step123_baseline_report.json"
    if abc.exists():
        try:
            d = json.loads(abc.read_text(encoding="utf-8"))
            vs = (d.get("step1_pairing") or {}).get("valid_summary_ticks_pnl") or {}
            used["alpha_abc_step123"] = {
                "path": str(abc),
                "valid_rts_n": (d.get("step1_pairing") or {}).get("valid_rts_n"),
            }
            # ticks pnl already in "sum_pnl" — treat as Total_Net_bp proxy for TF_TT valid only
            n = int(vs.get("n") or 0)
            total = float(vs.get("sum_pnl") or 0.0)
            wins = int(vs.get("wins") or 0)
            rows.append(
                MetricRow(
                    label="ABC_TF_TT_VALID_TICKS_PNL",
                    axis="baseline_single",
                    trades_n=n,
                    total_net_bp=round(total, 6),
                    winrate_pct=round(100.0 * wins / n, 4) if n else 0.0,
                    pf=None,
                    max_dd_bp=0.0,
                    calmar_ratio=None,
                    notes="from step123 valid_summary_ticks_pnl; PF/MaxDD not in summary",
                )
            )
        except Exception as e:
            missing.append(f"abc_parse_error: {e}")

    payload = {
        "ts_jst": datetime.now(JST).isoformat(),
        "locks": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "sources": sources,
        "feature_lake": feature_inv,
        "used": used,
        "missing": missing,
        "results": [asdict(r) for r in rows],
        "note": (
            "Offline batch only. Missing primary ledgers recorded as facts. "
            "No experiment_ledger append. No process/timer mutation."
        ),
    }
    return payload


def write_outputs(
    payload: Dict[str, Any],
    *,
    out_dir: Path = OUT_DIR,
) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_dir / "all_bt_results.json"
    out_md = out_dir / "all_bt_results.md"
    raw = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    out_json.write_text(raw + "\n", encoding="utf-8")
    # markdown table
    lines = [
        "# All BT batch summary",
        "",
        f"- ts_jst: `{payload['ts_jst']}`",
        f"- locks: `{json.dumps(payload['locks'])}`",
        "",
        "## Missing / absent sources",
        "",
    ]
    if payload.get("missing"):
        for m in payload["missing"]:
            lines.append(f"- {m}")
    else:
        lines.append("- (none)")
    lines += [
        "",
        "## Results",
        "",
        "| label | axis | Trades_N | Total_Net_bp | WinRate% | PF | Max_DD_bp | Calmar | notes |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in payload.get("results") or []:
        lines.append(
            "| {label} | {axis} | {trades_n} | {total_net_bp} | {winrate_pct} | {pf} | {max_dd_bp} | {calmar_ratio} | {notes} |".format(
                label=r.get("label"),
                axis=r.get("axis"),
                trades_n=r.get("trades_n"),
                total_net_bp=r.get("total_net_bp"),
                winrate_pct=r.get("winrate_pct"),
                pf=r.get("pf"),
                max_dd_bp=r.get("max_dd_bp"),
                calmar_ratio=r.get("calmar_ratio"),
                notes=(r.get("notes") or "").replace("|", "/"),
            )
        )
    lines.append("")
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "json": str(out_json),
        "json_bytes": out_json.stat().st_size,
        "md": str(out_md),
        "md_bytes": out_md.stat().st_size,
        "sha256_8": hashlib.sha256(raw.encode()).hexdigest()[:8],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Batch offline BT summary")
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = parser.parse_args()

    payload = run_batch()
    meta = write_outputs(payload, out_dir=args.out_dir)
    print(
        json.dumps(
            {
                "ok": True,
                "locks": payload["locks"],
                "results_n": len(payload.get("results") or []),
                "missing_n": len(payload.get("missing") or []),
                "outputs": meta,
                "used": payload.get("used"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
