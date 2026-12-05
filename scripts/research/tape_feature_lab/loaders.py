# -*- coding: utf-8 -*-
"""Chunked loaders for liveparity_tape JSONL (1-hour files, low memory).

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

import numpy as np

from scripts.research.tape_feature_lab.schema import TapeSchemaError, validate_tape_row

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
DEFAULT_TAPE_ROOT = (
    Path(__file__).resolve().parents[3] / "data" / "mm_research" / "liveparity_tape"
)
# Individual print size floor for whale aggregates (BTC)
WHALE_SIZE_BTC = 0.25


@dataclass
class TapeChunk:
    """One hour (or partial) of validated tape rows as columnar arrays."""

    wall_ms: np.ndarray  # int64
    mid: np.ndarray
    bb: np.ndarray
    ba: np.ndarray
    bb_sz: np.ndarray
    ba_sz: np.ndarray
    spread_bp: np.ndarray
    micro_skew_bp: np.ndarray
    # top5 depth totals
    bid_depth5: np.ndarray
    ask_depth5: np.ndarray
    # prints aggregates in this 200ms bucket
    print_buy_qty: np.ndarray
    print_sell_qty: np.ndarray
    print_buy_n: np.ndarray
    print_sell_n: np.ndarray
    path: str
    n: int
    # optional micro-alpha aggregates (None → treat as zeros)
    whale_buy_qty: Optional[np.ndarray] = None
    whale_sell_qty: Optional[np.ndarray] = None
    whale_buy_n: Optional[np.ndarray] = None
    whale_sell_n: Optional[np.ndarray] = None
    print_notional: Optional[np.ndarray] = None  # Σ(price*size) for VWAP


def _depth_sum(levels: Sequence[Dict[str, float]]) -> float:
    return float(sum(float(x.get("size") or 0.0) for x in levels))


def list_tape_hour_files(
    tape_root: Path = DEFAULT_TAPE_ROOT,
    *,
    since_wall_ms: Optional[int] = None,
    until_wall_ms: Optional[int] = None,
) -> List[Path]:
    files = sorted(tape_root.glob("date=*/hour=*.jsonl"))
    if since_wall_ms is None and until_wall_ms is None:
        return files
    # Filter by filename date/hour roughly; fine filter happens in rows.
    out: List[Path] = []
    for p in files:
        out.append(p)
    return out


def wall_ms_cutoff_hours_ago(hours: float, *, now: Optional[datetime] = None) -> int:
    now = now or datetime.now(JST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=JST)
    else:
        now = now.astimezone(JST)
    t0 = now - timedelta(hours=float(hours))
    return int(t0.timestamp() * 1000)


def iter_tape_chunks(
    tape_root: Path = DEFAULT_TAPE_ROOT,
    *,
    since_wall_ms: Optional[int] = None,
    until_wall_ms: Optional[int] = None,
    strict: bool = True,
    max_rows_per_chunk: Optional[int] = None,
) -> Iterator[TapeChunk]:
    """Yield validated columnar chunks, one file at a time."""
    files = list_tape_hour_files(tape_root)
    if not files:
        raise FileNotFoundError(f"No tape hour files under {tape_root}")

    for fp in files:
        wall: List[int] = []
        mid: List[float] = []
        bb: List[float] = []
        ba: List[float] = []
        bb_sz: List[float] = []
        ba_sz: List[float] = []
        spread: List[float] = []
        skew: List[float] = []
        bid_d: List[float] = []
        ask_d: List[float] = []
        p_bq: List[float] = []
        p_sq: List[float] = []
        p_bn: List[float] = []
        p_sn: List[float] = []
        w_bq: List[float] = []
        w_sq: List[float] = []
        w_bn: List[float] = []
        w_sn: List[float] = []
        p_notional: List[float] = []

        with fp.open("r", encoding="utf-8", errors="replace") as f:
            for line_i, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                except json.JSONDecodeError as exc:
                    if strict:
                        raise TapeSchemaError(f"{fp}:{line_i} JSON decode: {exc}") from exc
                    continue
                try:
                    row = validate_tape_row(raw)
                except TapeSchemaError:
                    if strict:
                        raise
                    continue

                w = int(row["wall_ms"])
                if since_wall_ms is not None and w < since_wall_ms:
                    continue
                if until_wall_ms is not None and w > until_wall_ms:
                    continue

                prints = row["prints"]
                buy_qty = sum(p["size"] for p in prints if p["side"] == "BUY")
                sell_qty = sum(p["size"] for p in prints if p["side"] == "SELL")
                buy_n = sum(1 for p in prints if p["side"] == "BUY")
                sell_n = sum(1 for p in prints if p["side"] == "SELL")
                whale_buy_qty = sum(
                    p["size"]
                    for p in prints
                    if p["side"] == "BUY" and float(p["size"]) >= WHALE_SIZE_BTC
                )
                whale_sell_qty = sum(
                    p["size"]
                    for p in prints
                    if p["side"] == "SELL" and float(p["size"]) >= WHALE_SIZE_BTC
                )
                whale_buy_n = sum(
                    1
                    for p in prints
                    if p["side"] == "BUY" and float(p["size"]) >= WHALE_SIZE_BTC
                )
                whale_sell_n = sum(
                    1
                    for p in prints
                    if p["side"] == "SELL" and float(p["size"]) >= WHALE_SIZE_BTC
                )
                notional = sum(float(p["price"]) * float(p["size"]) for p in prints)

                wall.append(w)
                mid.append(row["mid"])
                bb.append(row["bb"])
                ba.append(row["ba"])
                bb_sz.append(row["bb_sz"])
                ba_sz.append(row["ba_sz"])
                spread.append(row["spread_bp"])
                skew.append(row["micro_skew_bp"])
                bid_d.append(_depth_sum(row["bids_top"]))
                ask_d.append(_depth_sum(row["asks_top"]))
                p_bq.append(float(buy_qty))
                p_sq.append(float(sell_qty))
                p_bn.append(float(buy_n))
                p_sn.append(float(sell_n))
                w_bq.append(float(whale_buy_qty))
                w_sq.append(float(whale_sell_qty))
                w_bn.append(float(whale_buy_n))
                w_sn.append(float(whale_sell_n))
                p_notional.append(float(notional))

                if max_rows_per_chunk and len(wall) >= max_rows_per_chunk:
                    break

        if not wall:
            continue

        yield TapeChunk(
            wall_ms=np.asarray(wall, dtype=np.int64),
            mid=np.asarray(mid, dtype=np.float64),
            bb=np.asarray(bb, dtype=np.float64),
            ba=np.asarray(ba, dtype=np.float64),
            bb_sz=np.asarray(bb_sz, dtype=np.float64),
            ba_sz=np.asarray(ba_sz, dtype=np.float64),
            spread_bp=np.asarray(spread, dtype=np.float64),
            micro_skew_bp=np.asarray(skew, dtype=np.float64),
            bid_depth5=np.asarray(bid_d, dtype=np.float64),
            ask_depth5=np.asarray(ask_d, dtype=np.float64),
            print_buy_qty=np.asarray(p_bq, dtype=np.float64),
            print_sell_qty=np.asarray(p_sq, dtype=np.float64),
            print_buy_n=np.asarray(p_bn, dtype=np.float64),
            print_sell_n=np.asarray(p_sn, dtype=np.float64),
            path=str(fp),
            n=len(wall),
            whale_buy_qty=np.asarray(w_bq, dtype=np.float64),
            whale_sell_qty=np.asarray(w_sq, dtype=np.float64),
            whale_buy_n=np.asarray(w_bn, dtype=np.float64),
            whale_sell_n=np.asarray(w_sn, dtype=np.float64),
            print_notional=np.asarray(p_notional, dtype=np.float64),
        )


def _concat_optional(chunks: Sequence[TapeChunk], name: str, n: int) -> np.ndarray:
    parts: List[np.ndarray] = []
    for c in chunks:
        v = getattr(c, name, None)
        if v is None:
            parts.append(np.zeros(c.n, dtype=np.float64))
        else:
            parts.append(np.asarray(v, dtype=np.float64))
    if not parts:
        return np.zeros(n, dtype=np.float64)
    return np.concatenate(parts, axis=0)


def concat_chunks(chunks: Sequence[TapeChunk]) -> TapeChunk:
    if not chunks:
        raise ValueError("No chunks to concat")
    keys = (
        "wall_ms",
        "mid",
        "bb",
        "ba",
        "bb_sz",
        "ba_sz",
        "spread_bp",
        "micro_skew_bp",
        "bid_depth5",
        "ask_depth5",
        "print_buy_qty",
        "print_sell_qty",
        "print_buy_n",
        "print_sell_n",
    )
    data: Dict[str, np.ndarray] = {
        k: np.concatenate([getattr(c, k) for c in chunks], axis=0) for k in keys
    }
    n = int(sum(c.n for c in chunks))
    return TapeChunk(
        **data,
        path="+".join(c.path for c in chunks[:3]) + ("..." if len(chunks) > 3 else ""),
        n=n,
        whale_buy_qty=_concat_optional(chunks, "whale_buy_qty", n),
        whale_sell_qty=_concat_optional(chunks, "whale_sell_qty", n),
        whale_buy_n=_concat_optional(chunks, "whale_buy_n", n),
        whale_sell_n=_concat_optional(chunks, "whale_sell_n", n),
        print_notional=_concat_optional(chunks, "print_notional", n),
    )
