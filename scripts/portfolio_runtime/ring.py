# -*- coding: utf-8 -*-
"""Incremental liveparity tape ring — warmup once, then byte-offset appends.

Modeled after Unified DRYRUN `_poll_execs` (persistent offset, read only new lines).
Does not modify feeder or tape writers.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from scripts.research.tape_feature_lab.loaders import (
    DEFAULT_TAPE_ROOT,
    WHALE_SIZE_BTC,
    TapeChunk,
    _depth_sum,
    wall_ms_cutoff_hours_ago,
)
from scripts.research.tape_feature_lab.schema import validate_tape_row
from scripts.research.tf_dryrun.engine import _recent_hour_files, load_recent_chunk

JST = timezone(timedelta(hours=9))

_COLS = (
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
    "whale_buy_qty",
    "whale_sell_qty",
    "whale_buy_n",
    "whale_sell_n",
    "print_notional",
)


def _row_from_validated(row: Dict[str, Any]) -> Dict[str, float]:
    prints = row.get("prints") or []
    buy_qty = sum(float(p["size"]) for p in prints if p.get("side") == "BUY")
    sell_qty = sum(float(p["size"]) for p in prints if p.get("side") == "SELL")
    buy_n = sum(1 for p in prints if p.get("side") == "BUY")
    sell_n = sum(1 for p in prints if p.get("side") == "SELL")
    whale_buy_qty = sum(
        float(p["size"])
        for p in prints
        if p.get("side") == "BUY" and float(p["size"]) >= WHALE_SIZE_BTC
    )
    whale_sell_qty = sum(
        float(p["size"])
        for p in prints
        if p.get("side") == "SELL" and float(p["size"]) >= WHALE_SIZE_BTC
    )
    whale_buy_n = sum(
        1
        for p in prints
        if p.get("side") == "BUY" and float(p["size"]) >= WHALE_SIZE_BTC
    )
    whale_sell_n = sum(
        1
        for p in prints
        if p.get("side") == "SELL" and float(p["size"]) >= WHALE_SIZE_BTC
    )
    notional = sum(float(p["price"]) * float(p["size"]) for p in prints)
    return {
        "wall_ms": int(row["wall_ms"]),
        "mid": float(row["mid"]),
        "bb": float(row["bb"]),
        "ba": float(row["ba"]),
        "bb_sz": float(row["bb_sz"]),
        "ba_sz": float(row["ba_sz"]),
        "spread_bp": float(row["spread_bp"]),
        "micro_skew_bp": float(row["micro_skew_bp"]),
        "bid_depth5": float(_depth_sum(row.get("bids_top") or [])),
        "ask_depth5": float(_depth_sum(row.get("asks_top") or [])),
        "print_buy_qty": float(buy_qty),
        "print_sell_qty": float(sell_qty),
        "print_buy_n": float(buy_n),
        "print_sell_n": float(sell_n),
        "whale_buy_qty": float(whale_buy_qty),
        "whale_sell_qty": float(whale_sell_qty),
        "whale_buy_n": float(whale_buy_n),
        "whale_sell_n": float(whale_sell_n),
        "print_notional": float(notional),
    }


@dataclass
class _FileCursor:
    path: Path
    inode: Optional[int] = None
    offset: int = 0
    partial: str = ""


@dataclass
class IncrementalLiveparityRing:
    """In-memory ring of tape rows with incremental file polling."""

    tape_root: Path = field(default_factory=lambda: DEFAULT_TAPE_ROOT)
    ring_minutes: float = 30.0
    _rows: List[Dict[str, float]] = field(default_factory=list)
    _cursors: Dict[str, _FileCursor] = field(default_factory=dict)
    _warmed: bool = False

    @property
    def n(self) -> int:
        return len(self._rows)

    @property
    def tip_wall_ms(self) -> int:
        if not self._rows:
            return 0
        return int(self._rows[-1]["wall_ms"])

    def clear(self) -> None:
        self._rows.clear()
        self._cursors.clear()
        self._warmed = False

    def append_row_dict(self, raw: Dict[str, Any]) -> bool:
        """Append one validated-or-raw tape row. Returns True if accepted."""
        try:
            row = validate_tape_row(raw)
            parsed = _row_from_validated(row)
        except Exception:
            return False
        self._rows.append(parsed)
        self._evict()
        return True

    def append_parsed(self, parsed: Dict[str, float]) -> None:
        self._rows.append(dict(parsed))
        self._evict()

    def _evict(self) -> None:
        if not self._rows:
            return
        tip = int(self._rows[-1]["wall_ms"])
        cutoff = tip - int(float(self.ring_minutes) * 60.0 * 1000.0)
        i = 0
        while i < len(self._rows) and int(self._rows[i]["wall_ms"]) < cutoff:
            i += 1
        if i > 0:
            del self._rows[:i]

    def warmup_full_load(self) -> int:
        """Cold start via existing load_recent_chunk (once)."""
        chunk = load_recent_chunk(self.tape_root, ring_minutes=self.ring_minutes)
        self._rows.clear()
        if chunk is None or chunk.n <= 0:
            self._warmed = True
            self._seed_cursors_at_eof()
            return 0
        for i in range(chunk.n):
            self._rows.append(
                {
                    "wall_ms": int(chunk.wall_ms[i]),
                    "mid": float(chunk.mid[i]),
                    "bb": float(chunk.bb[i]),
                    "ba": float(chunk.ba[i]),
                    "bb_sz": float(chunk.bb_sz[i]),
                    "ba_sz": float(chunk.ba_sz[i]),
                    "spread_bp": float(chunk.spread_bp[i]),
                    "micro_skew_bp": float(chunk.micro_skew_bp[i]),
                    "bid_depth5": float(chunk.bid_depth5[i]),
                    "ask_depth5": float(chunk.ask_depth5[i]),
                    "print_buy_qty": float(chunk.print_buy_qty[i]),
                    "print_sell_qty": float(chunk.print_sell_qty[i]),
                    "print_buy_n": float(chunk.print_buy_n[i]),
                    "print_sell_n": float(chunk.print_sell_n[i]),
                    "whale_buy_qty": float(
                        0.0 if chunk.whale_buy_qty is None else chunk.whale_buy_qty[i]
                    ),
                    "whale_sell_qty": float(
                        0.0 if chunk.whale_sell_qty is None else chunk.whale_sell_qty[i]
                    ),
                    "whale_buy_n": float(
                        0.0 if chunk.whale_buy_n is None else chunk.whale_buy_n[i]
                    ),
                    "whale_sell_n": float(
                        0.0 if chunk.whale_sell_n is None else chunk.whale_sell_n[i]
                    ),
                    "print_notional": float(
                        0.0 if chunk.print_notional is None else chunk.print_notional[i]
                    ),
                }
            )
        self._warmed = True
        self._seed_cursors_at_eof()
        return len(self._rows)

    def warmup_from_rows(self, rows: List[Dict[str, Any]]) -> int:
        """Test/helper: seed ring from in-memory raw rows."""
        self._rows.clear()
        for raw in rows:
            self.append_row_dict(raw)
        self._warmed = True
        return len(self._rows)

    def _seed_cursors_at_eof(self) -> None:
        files = _recent_hour_files(self.tape_root, ring_minutes=self.ring_minutes)
        for fp in files:
            try:
                st = fp.stat()
            except OSError:
                continue
            key = str(fp)
            self._cursors[key] = _FileCursor(
                path=fp, inode=int(st.st_ino), offset=int(st.st_size), partial=""
            )

    def poll_new_lines(self) -> int:
        """Read only newly appended JSONL bytes. Returns number of new rows."""
        if not self._warmed:
            return self.warmup_full_load()
        files = _recent_hour_files(self.tape_root, ring_minutes=self.ring_minutes)
        added = 0
        live_keys = set()
        for fp in files:
            key = str(fp)
            live_keys.add(key)
            try:
                st = fp.stat()
            except OSError:
                continue
            cur = self._cursors.get(key)
            if cur is None or cur.inode != int(st.st_ino) or cur.offset > int(st.st_size):
                # new/rotated/truncated → read from start for safety within ring window
                cur = _FileCursor(path=fp, inode=int(st.st_ino), offset=0, partial="")
                self._cursors[key] = cur
            try:
                with fp.open("r", encoding="utf-8", errors="replace") as f:
                    f.seek(cur.offset)
                    data = f.read()
                    new_off = f.tell()
            except OSError:
                continue
            buf = cur.partial + data
            if not buf:
                cur.offset = new_off
                continue
            lines = buf.split("\n")
            if buf.endswith("\n"):
                complete, cur.partial = lines[:-1], ""
            else:
                complete, cur.partial = lines[:-1], lines[-1]
            cur.offset = new_off
            cur.inode = int(st.st_ino)
            since = wall_ms_cutoff_hours_ago(float(self.ring_minutes) / 60.0)
            for line in complete:
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                    row = validate_tape_row(raw)
                except Exception:
                    continue
                if int(row["wall_ms"]) < since:
                    continue
                self._rows.append(_row_from_validated(row))
                added += 1
        # drop cursors for files no longer in window
        for k in list(self._cursors):
            if k not in live_keys:
                del self._cursors[k]
        if added:
            self._evict()
        return added

    def materialize(self) -> Optional[TapeChunk]:
        if not self._rows:
            return None
        n = len(self._rows)
        arrays: Dict[str, np.ndarray] = {}
        for col in _COLS:
            dtype = np.int64 if col == "wall_ms" else np.float64
            arrays[col] = np.asarray([r[col] for r in self._rows], dtype=dtype)
        return TapeChunk(
            wall_ms=arrays["wall_ms"],
            mid=arrays["mid"],
            bb=arrays["bb"],
            ba=arrays["ba"],
            bb_sz=arrays["bb_sz"],
            ba_sz=arrays["ba_sz"],
            spread_bp=arrays["spread_bp"],
            micro_skew_bp=arrays["micro_skew_bp"],
            bid_depth5=arrays["bid_depth5"],
            ask_depth5=arrays["ask_depth5"],
            print_buy_qty=arrays["print_buy_qty"],
            print_sell_qty=arrays["print_sell_qty"],
            print_buy_n=arrays["print_buy_n"],
            print_sell_n=arrays["print_sell_n"],
            path="portfolio_runtime_ring",
            n=n,
            whale_buy_qty=arrays["whale_buy_qty"],
            whale_sell_qty=arrays["whale_sell_qty"],
            whale_buy_n=arrays["whale_buy_n"],
            whale_sell_n=arrays["whale_sell_n"],
            print_notional=arrays["print_notional"],
        )

    def tip_bbo(self) -> Tuple[float, float, float]:
        if not self._rows:
            return 0.0, 0.0, 0.0
        r = self._rows[-1]
        return float(r["bb"]), float(r["ba"]), float(r["mid"])

    def materialize_tip_window(self, *, minutes: float) -> Optional[TapeChunk]:
        """Materialize only the last `minutes` at tip (for CPU-bounded feature/brain work)."""
        full = self.materialize()
        if full is None or full.n <= 0:
            return None
        tip = int(full.wall_ms[-1])
        cutoff = tip - int(float(minutes) * 60.0 * 1000.0)
        i0 = int(np.searchsorted(full.wall_ms, cutoff, side="left"))
        if i0 <= 0:
            return full
        if i0 >= full.n:
            i0 = max(0, full.n - 1)

        def _sl(arr: Optional[np.ndarray]) -> Optional[np.ndarray]:
            if arr is None:
                return None
            return arr[i0:].copy()

        n = full.n - i0
        return TapeChunk(
            wall_ms=full.wall_ms[i0:].copy(),
            mid=full.mid[i0:].copy(),
            bb=full.bb[i0:].copy(),
            ba=full.ba[i0:].copy(),
            bb_sz=full.bb_sz[i0:].copy(),
            ba_sz=full.ba_sz[i0:].copy(),
            spread_bp=full.spread_bp[i0:].copy(),
            micro_skew_bp=full.micro_skew_bp[i0:].copy(),
            bid_depth5=full.bid_depth5[i0:].copy(),
            ask_depth5=full.ask_depth5[i0:].copy(),
            print_buy_qty=full.print_buy_qty[i0:].copy(),
            print_sell_qty=full.print_sell_qty[i0:].copy(),
            print_buy_n=full.print_buy_n[i0:].copy(),
            print_sell_n=full.print_sell_n[i0:].copy(),
            path="portfolio_runtime_tip_window",
            n=n,
            whale_buy_qty=_sl(full.whale_buy_qty),
            whale_sell_qty=_sl(full.whale_sell_qty),
            whale_buy_n=_sl(full.whale_buy_n),
            whale_sell_n=_sl(full.whale_sell_n),
            print_notional=_sl(full.print_notional),
        )
