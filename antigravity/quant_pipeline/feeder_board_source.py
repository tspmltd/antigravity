"""
D1 DRYRUN adapter: read Shared Market Feeder IPC.

Default path remains LiveBoardFeed. This source is used only when
MARKET_SOURCE=shared_feeder. No bitFlyer sockets. No REST. No orders.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .ingestion import MarketDataIngestion
from .schema import OrderbookMicroSnapshot

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
DEFAULT_LATEST = AG / "data" / "market_feeder" / "latest.json"
DEFAULT_EXECS = AG / "data" / "market_feeder" / "executions.jsonl"
DEFAULT_HEALTH = AG / "data" / "market_feeder" / "health.json"

SOURCE_LIVE_BOARD = "live_board_feed"
SOURCE_SHARED = "shared_feeder"
VALID_SOURCES = (SOURCE_LIVE_BOARD, SOURCE_SHARED)


def resolve_market_source(raw: Optional[str] = None) -> str:
    value = (raw if raw is not None else os.environ.get("MARKET_SOURCE", SOURCE_LIVE_BOARD)).strip().lower()
    if value in ("feeder", "shared", "shared_feeder"):
        return SOURCE_SHARED
    if value in ("live", "live_board", "live_board_feed", "legacy"):
        return SOURCE_LIVE_BOARD
    return SOURCE_LIVE_BOARD


class FeederTouchObserve:
    """D2 OBSERVE-only sidecar. Never feeds strategy decisions.

    Collects PRIMARY snaps and Feeder latest samples, then scores parity by
    nearest Feeder board_ts (board_wall_ms) to each PRIMARY wall.

    Gate meaning (board_ts basis — not dual-WS tick equality):
      - board_ts aligned: |feeder.board_ts - primary.wall| <= ALIGN_MS
      - unexplained: PRIMARY with no feeder board_ts peer in ALIGN_MS (orphan)
      - touch_skew: aligned but top-of-book differs (expected dual Public WS noise)
      - structural unexplained: aligned and mid gap > STRUCT_MID_JPY (wrong book)

    Touch exact_rate is reported; hard pass is board_ts coverage + unexplained==0.
    """

    ALIGN_MS = 250.0
    TOUCH_EPS = 0.1
    STRUCT_MID_JPY = 5000.0

    def __init__(
        self,
        latest_path: Path = DEFAULT_LATEST,
        exec_path: Path = DEFAULT_EXECS,
        health_path: Path = DEFAULT_HEALTH,
    ):
        self.latest_path = Path(latest_path)
        self.exec_path = Path(exec_path)
        self.health_path = Path(health_path)
        self._exec_offset = 0
        self._exec_size_start = 0
        self._exec_size_max = 0
        self._exec_rows = 0
        self._exec_truncated = False
        self._health0: Optional[Dict[str, Any]] = None
        self._last_feeder_board_ts = 0
        self._primary: list = []
        self._feeder: list = []
        self.samples = 0
        self.feeder_stale_hits = 0
        self.feeder_empty = 0
        self.started_wall_ms = 0
        self.ended_wall_ms = 0

    def start(self) -> None:
        self.started_wall_ms = int(time.time() * 1000)
        if self.exec_path.exists():
            size = self.exec_path.stat().st_size
            self._exec_offset = size
            self._exec_size_start = size
            self._exec_size_max = size
        self._health0 = self._read_health()

    def poll_feeder(self) -> None:
        """Cadence-sample Feeder IPC (call often from observe loop)."""
        self.ended_wall_ms = int(time.time() * 1000)
        self._drain_execs_readonly()
        try:
            latest = json.loads(self.latest_path.read_text(encoding="utf-8"))
        except Exception:
            self.feeder_empty += 1
            return
        if not isinstance(latest, dict):
            self.feeder_empty += 1
            return
        if latest.get("stale") or latest.get("awaiting_snapshot"):
            self.feeder_stale_hits += 1
            return
        board_ts = int(latest.get("board_wall_ms") or 0)
        if board_ts <= 0:
            self.feeder_empty += 1
            return
        if board_ts == self._last_feeder_board_ts:
            return
        self._last_feeder_board_ts = board_ts
        bid = float(latest.get("best_bid") or 0.0)
        ask = float(latest.get("best_ask") or 0.0)
        if bid <= 0 or ask <= 0:
            self.feeder_empty += 1
            return
        self._feeder.append(
            {
                "board_ts_ms": board_ts,
                "wall_ms": int(latest.get("wall_ms") or self.ended_wall_ms),
                "best_bid": bid,
                "best_ask": ask,
            }
        )

    def note_primary(self, snap: OrderbookMicroSnapshot) -> None:
        """Record one PRIMARY LiveBoardFeed snap. Scoring is deferred to report()."""
        self.samples += 1
        self.ended_wall_ms = int(time.time() * 1000)
        self.poll_feeder()
        p_bid = float(snap.best_bid or 0.0)
        p_ask = float(snap.best_ask or 0.0)
        if p_bid <= 0 or p_ask <= 0:
            return
        # LiveBoardFeed stamps read_wall; for D2 we treat it as the observe wall
        # and match Feeder by board_ts nearest to that wall (M1 board_ts basis).
        wall = int(getattr(snap, "timestamp", 0) or self.ended_wall_ms)
        self._primary.append(
            {
                "wall_ms": wall,
                "best_bid": p_bid,
                "best_ask": p_ask,
            }
        )

    def _score(self) -> Dict[str, Any]:
        import bisect

        compared = 0
        exact = 0
        touch_skew = 0
        unexplained = 0
        if not self._feeder or not self._primary:
            return {
                "compared": 0,
                "exact": 0,
                "exact_rate": None,
                "board_ts_rate": None,
                "touch_skew": 0,
                "clock_align": 0,
                "unexplained": 0,
            }
        feeder = sorted(self._feeder, key=lambda row: int(row["board_ts_ms"]))
        keys = [int(row["board_ts_ms"]) for row in feeder]
        primary_n = 0
        for row in self._primary:
            p_bid = float(row["best_bid"])
            p_ask = float(row["best_ask"])
            if p_bid <= 0 or p_ask <= 0:
                continue
            primary_n += 1
            wall = int(row["wall_ms"])
            idx = bisect.bisect_left(keys, wall)
            candidates = []
            if idx < len(feeder):
                candidates.append(feeder[idx])
            if idx > 0:
                candidates.append(feeder[idx - 1])
            if not candidates:
                unexplained += 1  # orphan: no feeder board_ts peer
                continue
            hit = min(candidates, key=lambda item: abs(int(item["board_ts_ms"]) - wall))
            if abs(int(hit["board_ts_ms"]) - wall) > self.ALIGN_MS:
                unexplained += 1  # orphan outside ALIGN_MS
                continue
            compared += 1
            lo = bisect.bisect_left(keys, int(wall - self.ALIGN_MS))
            hi = bisect.bisect_right(keys, int(wall + self.ALIGN_MS))
            matched = False
            best_mid_gap = abs(((p_bid + p_ask) / 2.0) - ((float(hit["best_bid"]) + float(hit["best_ask"])) / 2.0))
            for item in feeder[lo:hi]:
                f_bid = float(item["best_bid"])
                f_ask = float(item["best_ask"])
                mid_gap = abs(((p_bid + p_ask) / 2.0) - ((f_bid + f_ask) / 2.0))
                if mid_gap < best_mid_gap:
                    best_mid_gap = mid_gap
                if abs(p_bid - f_bid) <= self.TOUCH_EPS and abs(p_ask - f_ask) <= self.TOUCH_EPS:
                    matched = True
                    break
            if matched:
                exact += 1
            elif best_mid_gap > self.STRUCT_MID_JPY:
                unexplained += 1  # aligned in time but absurd mid gap
            else:
                touch_skew += 1  # dual Public WS noise — explained
        rate = (exact / compared) if compared else None
        board_ts_rate = (compared / primary_n) if primary_n else None
        return {
            "compared": compared,
            "exact": exact,
            "exact_rate": rate,
            "board_ts_rate": board_ts_rate,
            "touch_skew": touch_skew,
            "clock_align": touch_skew,  # alias kept for prior log readers
            "unexplained": unexplained,
            "primary_scored": primary_n,
        }

    def _drain_execs_readonly(self) -> None:
        if not self.exec_path.exists():
            return
        try:
            size = self.exec_path.stat().st_size
            if size < self._exec_offset:
                self._exec_truncated = True
                self._exec_offset = 0
            if size > self._exec_size_max:
                self._exec_size_max = size
            with self.exec_path.open("r", encoding="utf-8") as handle:
                handle.seek(self._exec_offset)
                while True:
                    line = handle.readline()
                    if not line:
                        break
                    self._exec_offset = handle.tell()
                    try:
                        item = json.loads(line)
                    except Exception:
                        continue
                    rows = item.get("rows") or []
                    self._exec_rows += len(rows) if isinstance(rows, list) else 0
            if self.exec_path.stat().st_size < size:
                self._exec_truncated = True
        except Exception:
            return

    def _read_health(self) -> Dict[str, Any]:
        try:
            raw = json.loads(self.health_path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def report(self) -> Dict[str, Any]:
        # Final feeder poll so trailing primary rows can align.
        self.poll_feeder()
        scored = self._score()
        health1 = self._read_health()
        m0 = (self._health0 or {}).get("metrics") or {}
        m1 = health1.get("metrics") or {}
        drops0 = int(m0.get("drops") or 0)
        drops1 = int(m1.get("drops") or 0)
        recon0 = int(m0.get("reconnects") or 0)
        recon1 = int(m1.get("reconnects") or 0)
        board_ts_rate = scored.get("board_ts_rate")
        parity_pass = bool(
            scored["compared"] >= 30
            and board_ts_rate is not None
            and board_ts_rate >= 0.99
            and scored["unexplained"] == 0
        )
        feeder_pass = bool(
            health1.get("connected") is True
            and not health1.get("stale")
            and (drops1 - drops0) == 0
            and (recon1 - recon0) == 0
            and self.feeder_stale_hits == 0
        )
        exec_pass = bool(
            not self._exec_truncated
            and self._exec_size_max >= self._exec_size_start
            and self.exec_path.exists()
        )
        passed = parity_pass and feeder_pass and exec_pass
        return {
            "phase": "D2",
            "primary": SOURCE_LIVE_BOARD,
            "observe": SOURCE_SHARED,
            "decisions": SOURCE_LIVE_BOARD,
            "align_ms": self.ALIGN_MS,
            "touch_eps_jpy": self.TOUCH_EPS,
            "match": "board_ts_within_align_ms",
            "struct_mid_jpy": self.STRUCT_MID_JPY,
            "started_wall_ms": self.started_wall_ms,
            "ended_wall_ms": self.ended_wall_ms,
            "samples": self.samples,
            "feeder_tops": len(self._feeder),
            "parity": {
                **scored,
                "feeder_stale_hits": self.feeder_stale_hits,
                "feeder_empty": self.feeder_empty,
                "pass": parity_pass,
            },
            "feeder": {
                "connected": health1.get("connected"),
                "stale": health1.get("stale"),
                "drops_delta": drops1 - drops0,
                "reconnects_delta": recon1 - recon0,
                "drops": drops1,
                "reconnects": recon1,
                "pass": feeder_pass,
            },
            "executions": {
                "path": str(self.exec_path),
                "size_start": self._exec_size_start,
                "size_end": self._exec_size_max,
                "rows_read": self._exec_rows,
                "truncated": self._exec_truncated,
                "pass": exec_pass,
            },
            "checks": {
                "board_ts_parity": parity_pass,
                "unexplained_zero": scored["unexplained"] == 0 and scored["compared"] > 0,
                "feeder_health": feeder_pass,
                "exec_nondestructive": exec_pass,
            },
            "pass": passed,
        }


class FeederBoardSource:
    """Poll Feeder latest.json (+ executions tail) into OrderbookMicroSnapshot."""

    def __init__(
        self,
        ingestion: MarketDataIngestion,
        latest_path: Path = DEFAULT_LATEST,
        exec_path: Path = DEFAULT_EXECS,
        health_path: Path = DEFAULT_HEALTH,
        max_stale_ms: float = 5000.0,
    ):
        self.ingestion = ingestion
        self.latest_path = Path(latest_path)
        self.exec_path = Path(exec_path)
        self.health_path = Path(health_path)
        self.max_stale_ms = float(max_stale_ms)
        self.running = False
        self.last_error = ""
        self._exec_offset = 0
        self._last_board_wall_ms = 0
        self._prev_bids: Optional[Dict[float, float]] = None
        self._prev_asks: Optional[Dict[float, float]] = None
        self._seen_exec_ids = set()

    def start(self) -> None:
        self.running = True
        if self.exec_path.exists():
            self._exec_offset = self.exec_path.stat().st_size

    def stop(self) -> None:
        self.running = False

    def get(self, timeout: float = 0.5) -> Optional[OrderbookMicroSnapshot]:
        deadline = time.time() + max(0.0, timeout)
        while True:
            snap = self._poll_once()
            if snap is not None:
                return snap
            if time.time() >= deadline:
                return None
            time.sleep(min(0.05, max(0.0, deadline - time.time())))

    def _poll_once(self) -> Optional[OrderbookMicroSnapshot]:
        try:
            raw = self.latest_path.read_text(encoding="utf-8")
            latest = json.loads(raw)
        except Exception as ex:
            self.last_error = f"latest read: {ex}"
            return None
        if not isinstance(latest, dict):
            self.last_error = "latest not object"
            return None
        if latest.get("stale") or latest.get("awaiting_snapshot"):
            self.last_error = "feeder stale"
            return None
        board_wall = int(latest.get("board_wall_ms") or 0)
        if board_wall <= 0:
            self.last_error = "no board_wall_ms"
            return None
        age = int(time.time() * 1000) - board_wall
        if age > self.max_stale_ms:
            self.last_error = f"board_age {age}ms"
            return None
        if board_wall == self._last_board_wall_ms:
            return None
        bids = latest.get("bids") or []
        asks = latest.get("asks") or []
        if not bids and not asks:
            self.last_error = "empty book"
            return None

        buy_at, sell_at, bid_v, ask_v = self._drain_execs()
        curr_bids = MarketDataIngestion._book_map(bids)
        curr_asks = MarketDataIngestion._book_map(asks)
        if self._prev_bids is None or self._prev_asks is None:
            cancel_rate, refill_rate = 0.0, 0.0
        else:
            c1, r1, t1 = MarketDataIngestion._side_flow(self._prev_bids, curr_bids, sell_at)
            c2, r2, t2 = MarketDataIngestion._side_flow(self._prev_asks, curr_asks, buy_at)
            denom = c1 + c2 + r1 + r2 + t1 + t2
            if denom <= 0:
                cancel_rate, refill_rate = 0.0, 0.0
            else:
                cancel_rate = (c1 + c2) / denom
                refill_rate = (r1 + r2) / denom
        self._prev_bids = curr_bids
        self._prev_asks = curr_asks
        self._last_board_wall_ms = board_wall

        mid = float(latest.get("mid") or 0.0)
        board = {
            "mid_price": mid,
            "bids": [{"price": px, "size": sz} for px, sz in sorted(curr_bids.items(), reverse=True)],
            "asks": [{"price": px, "size": sz} for px, sz in sorted(curr_asks.items())],
            "taker_volume_bid": bid_v,
            "taker_volume_ask": ask_v,
            "cancel_rate": cancel_rate,
            "refill_rate": refill_rate,
            "last_sell_price": min(sell_at) if sell_at else 0.0,
            "last_buy_price": max(buy_at) if buy_at else 0.0,
        }
        latency_ms = float(age)
        return self.ingestion.process_board_data(board, latency_ms=latency_ms, persist=True)

    def _drain_execs(self) -> Tuple[Dict[float, float], Dict[float, float], float, float]:
        buy_at: Dict[float, float] = {}
        sell_at: Dict[float, float] = {}
        bid_v = 0.0
        ask_v = 0.0
        if not self.exec_path.exists():
            return buy_at, sell_at, bid_v, ask_v
        try:
            size = self.exec_path.stat().st_size
            if size < self._exec_offset:
                self._exec_offset = 0
            with self.exec_path.open("r", encoding="utf-8") as handle:
                handle.seek(self._exec_offset)
                while True:
                    line = handle.readline()
                    if not line:
                        break
                    self._exec_offset = handle.tell()
                    try:
                        item = json.loads(line)
                    except Exception:
                        continue
                    for row in item.get("rows") or []:
                        if not isinstance(row, dict):
                            continue
                        eid = row.get("id")
                        if eid is not None:
                            if eid in self._seen_exec_ids:
                                continue
                            self._seen_exec_ids.add(eid)
                            if len(self._seen_exec_ids) > 20000:
                                self._seen_exec_ids = set(list(self._seen_exec_ids)[-10000:])
                        size_v = float(row.get("size") or 0.0)
                        price = round(float(row.get("price") or 0.0), 1)
                        side = str(row.get("side") or "").upper()
                        if size_v <= 0 or price <= 0:
                            continue
                        if side == "BUY":
                            ask_v += size_v
                            buy_at[price] = buy_at.get(price, 0.0) + size_v
                        elif side == "SELL":
                            bid_v += size_v
                            sell_at[price] = sell_at.get(price, 0.0) + size_v
        except Exception as ex:
            self.last_error = f"exec read: {ex}"
        return buy_at, sell_at, bid_v, ask_v


def read_feeder_board(
    latest_path: Path = DEFAULT_LATEST,
    *,
    max_stale_ms: float = 5000.0,
    now_ms: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Read-only shared_feeder IPC → bitFlyer-shaped board. No REST. No orders."""
    try:
        latest = json.loads(Path(latest_path).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(latest, dict):
        return None
    if latest.get("stale") or latest.get("awaiting_snapshot"):
        return None
    board_wall = int(latest.get("board_wall_ms") or 0)
    if board_wall <= 0:
        return None
    age = int(now_ms if now_ms is not None else time.time() * 1000) - board_wall
    if age > float(max_stale_ms):
        return None
    bids = latest.get("bids") or []
    asks = latest.get("asks") or []
    if not bids or not asks:
        return None
    mid = float(latest.get("mid") or 0.0)
    if mid <= 0:
        bid0 = float((bids[0] or {}).get("price") or 0.0)
        ask0 = float((asks[0] or {}).get("price") or 0.0)
        if bid0 > 0 and ask0 > 0:
            mid = (bid0 + ask0) / 2.0
    if mid <= 0:
        return None
    return {
        "mid_price": mid,
        "bids": bids,
        "asks": asks,
        "source": "shared_feeder",
        "board_age_ms": age,
        "rest": False,
    }
