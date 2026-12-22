"""
Phase M1 MarketFeeder + OrderBookReplica.

Observation only. Does not replace LiveBoardFeed or ShadowWsMarket.
Public WebSocket only: no REST fallback, no private API, no order path.
The WebSocket thread only enqueues. Book apply, logging, and readers run elsewhere.
"""
from __future__ import annotations

import heapq
import json
import math
import os
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional, Tuple

WS_URL = "wss://ws.lightstream.bitflyer.com/json-rpc"
DEFAULT_SYMBOL = "FX_BTC_JPY"


def percentiles(samples: List[float], points: Iterable[float] = (50, 95, 99, 99.9, 100)) -> Dict[str, Optional[float]]:
    """Nearest-rank percentiles. 100 is the max. Empty input yields None."""
    out: Dict[str, Optional[float]] = {}
    if not samples:
        for p in points:
            out[_pkey(p)] = None
        return out
    ordered = sorted(samples)
    n = len(ordered)
    for p in points:
        if p >= 100:
            out[_pkey(p)] = ordered[-1]
            continue
        rank = max(0, min(n - 1, math.ceil(p / 100.0 * n) - 1))
        out[_pkey(p)] = ordered[rank]
    return out


def _pkey(p: float) -> str:
    if p == 100:
        return "max"
    text = f"{p:.1f}".rstrip("0").rstrip(".")
    return f"p{text}"


def _price(value: Any) -> float:
    return round(float(value or 0.0), 1)


def _size(value: Any) -> float:
    return float(value or 0.0)


@dataclass
class RawEvent:
    seq: int
    kind: str
    recv_mono_ns: int
    recv_wall_ms: int
    payload: Any
    channel: str = ""

    def to_json(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": self.kind,
            "recv_mono_ns": self.recv_mono_ns,
            "recv_wall_ms": self.recv_wall_ms,
            "channel": self.channel,
            "payload": self.payload,
        }


class ExecJournal:
    """Append-only execution log. Each reader has its own cursor. A read does not delete."""

    def __init__(self, maxlen: int = 100_000):
        self.maxlen = maxlen
        self._rows: Deque[Tuple[int, Dict[str, Any]]] = deque()
        self._seq = 0
        self._cursors: Dict[str, int] = {}
        self._lock = threading.Lock()
        self.overwrites = 0

    def append(self, rows: List[Dict[str, Any]]) -> int:
        with self._lock:
            for row in rows:
                if isinstance(row, dict):
                    self._seq += 1
                    self._rows.append((self._seq, row))
            dropped = 0
            while len(self._rows) > self.maxlen:
                self._rows.popleft()
                dropped += 1
            self.overwrites += dropped
            return self._seq

    def read(self, reader: str, limit: int = 1000) -> Dict[str, Any]:
        with self._lock:
            cursor = self._cursors.get(reader, 0)
            gap = 0
            if self._rows:
                oldest = self._rows[0][0]
                if cursor and cursor < oldest - 1:
                    gap = oldest - cursor - 1
                    cursor = oldest - 1
            out: List[Dict[str, Any]] = []
            for seq, row in self._rows:
                if seq <= cursor:
                    continue
                out.append(row)
                cursor = seq
                if len(out) >= limit:
                    break
            self._cursors[reader] = cursor
            return {"rows": out, "cursor": cursor, "gap": gap, "overwrites": self.overwrites}


class OrderBookReplica:
    """Full-depth book. Deltas are ignored until a snapshot arrives after a disconnect."""

    def __init__(self) -> None:
        self.bids: Dict[float, float] = {}
        self.asks: Dict[float, float] = {}
        self.board_mono_ns = 0
        self.board_wall_ms = 0
        self.awaiting_snapshot = True
        self.stale = True
        self.ignored_deltas = 0
        self.snapshots = 0
        self.deltas = 0
        self.execs = ExecJournal()
        self._lock = threading.Lock()

    def mark_disconnected(self) -> None:
        with self._lock:
            self.awaiting_snapshot = True
            self.stale = True

    def apply(self, event: RawEvent) -> Dict[str, Any]:
        with self._lock:
            if event.kind == "snapshot" and isinstance(event.payload, dict):
                self.bids = _book_map(event.payload.get("bids"))
                self.asks = _book_map(event.payload.get("asks"))
                self.awaiting_snapshot = False
                self.stale = False
                self.snapshots += 1
                self._touch(event)
            elif event.kind == "delta" and isinstance(event.payload, dict):
                if self.awaiting_snapshot:
                    self.ignored_deltas += 1
                else:
                    for level in event.payload.get("bids") or []:
                        _apply_level(self.bids, level)
                    for level in event.payload.get("asks") or []:
                        _apply_level(self.asks, level)
                    self.deltas += 1
                    self._touch(event)
            elif event.kind == "execution" and isinstance(event.payload, list):
                self.execs.append([row for row in event.payload if isinstance(row, dict)])
            elif event.kind == "ws_close":
                self.awaiting_snapshot = True
                self.stale = True
            ready = time.monotonic_ns()
            top = self.top_unlocked()
            age_ms = None
            if self.board_mono_ns > 0:
                age_ms = (ready - self.board_mono_ns) / 1e6
            top.update(
                {
                    "seq": event.seq,
                    "kind": event.kind,
                    "recv_mono_ns": event.recv_mono_ns,
                    "recv_wall_ms": event.recv_wall_ms,
                    "ready_mono_ns": ready,
                    "queue_wait_us": None,
                    "receive_to_readable_us": (ready - event.recv_mono_ns) / 1e3,
                    "board_age_ms": age_ms,
                    "stale": self.stale,
                    "awaiting_snapshot": self.awaiting_snapshot,
                }
            )
            return top

    def _touch(self, event: RawEvent) -> None:
        self.board_mono_ns = event.recv_mono_ns
        self.board_wall_ms = event.recv_wall_ms

    def top_unlocked(self) -> Dict[str, Any]:
        best_bid = max(self.bids) if self.bids else 0.0
        best_ask = min(self.asks) if self.asks else 0.0
        if best_bid > 0 and best_ask > 0:
            mid = (best_bid + best_ask) / 2.0
        else:
            mid = best_bid or best_ask
        return {
            "best_bid": best_bid,
            "best_ask": best_ask,
            "mid": mid,
            "bid_levels": len(self.bids),
            "ask_levels": len(self.asks),
            "best_bid_size": self.bids.get(best_bid, 0.0),
            "best_ask_size": self.asks.get(best_ask, 0.0),
        }

    def top(self) -> Dict[str, Any]:
        with self._lock:
            snap = self.top_unlocked()
            snap["stale"] = self.stale
            snap["awaiting_snapshot"] = self.awaiting_snapshot
            snap["board_wall_ms"] = self.board_wall_ms
            return snap

    def board_state_token(self) -> Tuple[Optional[int], bool, bool]:
        with self._lock:
            return (self.board_wall_ms, self.stale, self.awaiting_snapshot)

    def export_book(self, max_levels: Optional[int] = None) -> Dict[str, Any]:
        """Book snapshot for IPC consumers (optionally capped to top N levels). Strategy logic stays out of the feeder."""
        with self._lock:
            top = self.top_unlocked()
            if max_levels is not None and max_levels > 0:
                bid_pairs = heapq.nlargest(max_levels, self.bids.items())
                ask_pairs = heapq.nsmallest(max_levels, self.asks.items())
            else:
                bid_pairs = sorted(self.bids.items(), reverse=True)
                ask_pairs = sorted(self.asks.items())
            bids = [{"price": px, "size": sz} for px, sz in bid_pairs]
            asks = [{"price": px, "size": sz} for px, sz in ask_pairs]
            return {
                "best_bid": top["best_bid"],
                "best_ask": top["best_ask"],
                "mid": top["mid"],
                "best_bid_size": top["best_bid_size"],
                "best_ask_size": top["best_ask_size"],
                "bid_levels": top["bid_levels"],
                "ask_levels": top["ask_levels"],
                "bids": bids,
                "asks": asks,
                "board_wall_ms": self.board_wall_ms,
                "stale": self.stale,
                "awaiting_snapshot": self.awaiting_snapshot,
            }


def _book_map(levels: Any) -> Dict[float, float]:
    book: Dict[float, float] = {}
    for level in levels or []:
        if not isinstance(level, dict):
            continue
        price = _price(level.get("price"))
        size = _size(level.get("size"))
        if price > 0 and size > 0:
            book[price] = size
    return book


def _apply_level(book: Dict[float, float], level: Any) -> None:
    if not isinstance(level, dict):
        return
    price = _price(level.get("price"))
    size = _size(level.get("size"))
    if price <= 0:
        return
    if size <= 0:
        book.pop(price, None)
    else:
        book[price] = size


class MetricSink:
    def __init__(self, maxlen: int = 200_000):
        self.readable_us: Deque[float] = deque(maxlen=maxlen)
        self.queue_wait_us: Deque[float] = deque(maxlen=maxlen)
        self.board_age_ms: Deque[float] = deque(maxlen=maxlen)
        self.cpu_pct: List[float] = []
        self.rss_mb: List[float] = []
        self.drops = 0
        self.log_drops = 0
        self.reconnects = 0
        self.messages = 0
        self.stale_entries = 0
        self._lock = threading.Lock()

    def note_readable(self, readable_us: float, queue_wait_us: float, board_age_ms: Optional[float]) -> None:
        with self._lock:
            self.readable_us.append(readable_us)
            self.queue_wait_us.append(queue_wait_us)
            if board_age_ms is not None:
                self.board_age_ms.append(board_age_ms)

    def report(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "n": len(self.readable_us),
                "receive_to_readable_us": percentiles(list(self.readable_us)),
                "queue_wait_us": percentiles(list(self.queue_wait_us)),
                "board_age_ms": percentiles(list(self.board_age_ms)),
                "cpu_pct": {
                    "n": len(self.cpu_pct),
                    "max": max(self.cpu_pct) if self.cpu_pct else None,
                    "mean": (sum(self.cpu_pct) / len(self.cpu_pct)) if self.cpu_pct else None,
                },
                "rss_mb": {
                    "n": len(self.rss_mb),
                    "max": max(self.rss_mb) if self.rss_mb else None,
                    "last": self.rss_mb[-1] if self.rss_mb else None,
                },
                "drops": self.drops,
                "log_drops": self.log_drops,
                "reconnects": self.reconnects,
                "messages": self.messages,
                "stale_entries": self.stale_entries,
            }


class AsyncRawLog:
    def __init__(self, path: Path, maxsize: int = 20_000):
        self.path = path
        self.q: queue.Queue = queue.Queue(maxsize=maxsize)
        self.dropped = 0
        self.written = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="m1-raw-log", daemon=True)

    def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._thread.start()

    def put(self, event: RawEvent) -> None:
        try:
            self.q.put_nowait(event)
        except queue.Full:
            self.dropped += 1

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5.0)

    def _loop(self) -> None:
        with self.path.open("a", encoding="utf-8") as handle:
            while not self._stop.is_set() or not self.q.empty():
                try:
                    event = self.q.get(timeout=0.2)
                except queue.Empty:
                    continue
                handle.write(json.dumps(event.to_json(), ensure_ascii=False, separators=(",", ":")) + "\n")
                self.written += 1
            handle.flush()


class MarketFeeder:
    """Public lightstream reader. The socket thread never applies the book or waits on disk."""

    def __init__(
        self,
        symbol: str = DEFAULT_SYMBOL,
        inbound_max: int = 8192,
        raw_log: Optional[AsyncRawLog] = None,
    ):
        self.symbol = symbol
        self.inbound: queue.Queue = queue.Queue(maxsize=inbound_max)
        self.replica = OrderBookReplica()
        self.metrics = MetricSink()
        self.raw_log = raw_log
        self.tops: Deque[Dict[str, Any]] = deque(maxlen=50_000)
        self._seq = 0
        self._seq_lock = threading.Lock()
        self._running = False
        self._worker = threading.Thread(target=self._worker_loop, name="m1-replica", daemon=True)
        self._connected = False
        self.on_applied = None  # optional callback(event, top) — IPC only, no strategy

    def handle_message(self, msg_str: str, recv_mono_ns: Optional[int] = None) -> None:
        """Socket-thread entry. Returns immediately when the queue is full."""
        recv = recv_mono_ns if recv_mono_ns is not None else time.monotonic_ns()
        self.metrics.messages += 1
        try:
            data = json.loads(msg_str)
        except Exception:
            return
        if not isinstance(data, dict) or data.get("method") != "channelMessage":
            return
        params = data.get("params") or {}
        channel = str(params.get("channel") or "")
        message = params.get("message")
        kind = _kind_for(channel, self.symbol)
        if kind is None:
            return
        event = self._make(kind, message, recv, channel)
        self._enqueue(event)

    def handle_close(self) -> None:
        event = self._make("ws_close", {}, time.monotonic_ns(), "")
        self._enqueue(event)
        self.metrics.reconnects += 1

    def _make(self, kind: str, payload: Any, recv_mono_ns: int, channel: str) -> RawEvent:
        with self._seq_lock:
            self._seq += 1
            seq = self._seq
        return RawEvent(
            seq=seq,
            kind=kind,
            recv_mono_ns=recv_mono_ns,
            recv_wall_ms=int(time.time() * 1000),
            payload=payload,
            channel=channel,
        )

    def _enqueue(self, event: RawEvent) -> None:
        try:
            self.inbound.put_nowait(event)
        except queue.Full:
            self.metrics.drops += 1

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        if self.raw_log is not None:
            self.raw_log.start()
        self._worker.start()

    def stop(self) -> None:
        self._running = False
        self._worker.join(timeout=3.0)
        if self.raw_log is not None:
            self.raw_log.stop()
            self.metrics.log_drops = self.raw_log.dropped

    def _worker_loop(self) -> None:
        while self._running or not self.inbound.empty():
            try:
                event: RawEvent = self.inbound.get(timeout=0.2)
            except queue.Empty:
                continue
            deq = time.monotonic_ns()
            if self.raw_log is not None and event.kind != "ws_close":
                self.raw_log.put(event)
            if event.kind == "ws_close":
                self.metrics.stale_entries += 1
            top = self.replica.apply(event)
            wait_us = (deq - event.recv_mono_ns) / 1e3
            top["queue_wait_us"] = wait_us
            self.metrics.note_readable(
                float(top["receive_to_readable_us"]),
                wait_us,
                top.get("board_age_ms"),
            )
            if event.kind in ("snapshot", "delta") and not top.get("stale"):
                self.tops.append(
                    {
                        "wall_ms": event.recv_wall_ms,
                        "best_bid": top["best_bid"],
                        "best_ask": top["best_ask"],
                        "mid": top["mid"],
                    }
                )
            if self.on_applied is not None:
                try:
                    self.on_applied(event, top)
                except Exception:
                    pass

    def run_public_ws(self, seconds: float) -> None:
        """One public lightstream session. No REST. Reconnect sleep is 1s."""
        import websocket

        self.start()
        deadline = time.time() + seconds
        snap_ch = f"lightning_board_snapshot_{self.symbol}"
        diff_ch = f"lightning_board_{self.symbol}"
        exec_ch = f"lightning_executions_{self.symbol}"
        channels = (snap_ch, diff_ch, exec_ch)

        def on_message(_ws: Any, msg_str: str) -> None:
            self.handle_message(msg_str)

        def on_open(ws: Any) -> None:
            self._connected = True
            for channel in channels:
                ws.send(json.dumps({"method": "subscribe", "params": {"channel": channel}}))

        def on_error(_ws: Any, _error: Any) -> None:
            return None

        def on_close(_ws: Any, _status: Any, _msg: Any) -> None:
            self._connected = False
            if self._running and time.time() < deadline:
                self.handle_close()

        while self._running and time.time() < deadline:
            app = websocket.WebSocketApp(
                WS_URL,
                on_message=on_message,
                on_open=on_open,
                on_error=on_error,
                on_close=on_close,
            )
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            timer = threading.Timer(remaining, app.close)
            timer.daemon = True
            timer.start()
            try:
                app.run_forever(ping_interval=20, ping_timeout=10)
            finally:
                timer.cancel()
            if time.time() >= deadline or not self._running:
                break
            time.sleep(1.0)
        self._running = False
        self.stop()


def _kind_for(channel: str, symbol: str) -> Optional[str]:
    if channel == f"lightning_board_snapshot_{symbol}":
        return "snapshot"
    if channel == f"lightning_board_{symbol}":
        return "delta"
    if channel == f"lightning_executions_{symbol}":
        return "execution"
    return None


def replay_jsonl(path: Path) -> Dict[str, Any]:
    """Rebuild a book from a raw-event jsonl. No network."""
    replica = OrderBookReplica()
    n = 0
    kinds: Dict[str, int] = {}
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            event = RawEvent(
                seq=int(row.get("seq") or n + 1),
                kind=str(row.get("kind") or ""),
                recv_mono_ns=int(row.get("recv_mono_ns") or 0),
                recv_wall_ms=int(row.get("recv_wall_ms") or 0),
                payload=row.get("payload"),
                channel=str(row.get("channel") or ""),
            )
            replica.apply(event)
            n += 1
            kinds[event.kind] = kinds.get(event.kind, 0) + 1
    top = replica.top()
    return {
        "path": str(path),
        "events": n,
        "kinds": kinds,
        "snapshots": replica.snapshots,
        "deltas": replica.deltas,
        "ignored_deltas": replica.ignored_deltas,
        "exec_seq": replica.execs._seq,
        "top": top,
    }


def replay_book_sequence(path: Path) -> List[Tuple[Any, ...]]:
    """Book state after each raw event. Depends only on event order, not on the clock."""
    replica = OrderBookReplica()
    sequence: List[Tuple[Any, ...]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            event = RawEvent(
                seq=int(row.get("seq") or len(sequence) + 1),
                kind=str(row.get("kind") or ""),
                recv_mono_ns=int(row.get("recv_mono_ns") or 0),
                recv_wall_ms=int(row.get("recv_wall_ms") or 0),
                payload=row.get("payload"),
                channel=str(row.get("channel") or ""),
            )
            replica.apply(event)
            top = replica.top()
            sequence.append(
                (
                    event.seq,
                    event.kind,
                    event.recv_wall_ms,
                    top["best_bid"],
                    top["best_ask"],
                    top["bid_levels"],
                    top["ask_levels"],
                    top["best_bid_size"],
                    top["best_ask_size"],
                    bool(top["stale"]),
                    replica.ignored_deltas,
                    replica.execs._seq,
                )
            )
    return sequence


def deterministic_replay(path: Path) -> Dict[str, Any]:
    first = replay_book_sequence(path)
    second = replay_book_sequence(path)
    return {
        "path": str(path),
        "events": len(first),
        "identical": first == second,
        "final": None if not first else {
            "best_bid": first[-1][3],
            "best_ask": first[-1][4],
            "stale": first[-1][9],
        },
    }


def read_proc_sample() -> Dict[str, float]:
    raw = Path("/proc/self/stat").read_text(encoding="utf-8")
    tail = raw[raw.rfind(")") + 2 :].split()
    utime = int(tail[11])
    stime = int(tail[12])
    rss_bytes = int(tail[21]) * 4096
    return {
        "cpu_ticks": float(utime + stime),
        "rss_mb": rss_bytes / (1024 * 1024),
        "hz": _user_hz(),
    }


def _user_hz() -> float:
    try:
        return float(os.sysconf("SC_CLK_TCK"))
    except Exception:
        return 100.0


def sample_resources(stop: threading.Event, sink: MetricSink, interval: float = 1.0) -> None:
    prev = read_proc_sample()
    prev_wall = time.monotonic()
    while not stop.wait(interval):
        cur = read_proc_sample()
        wall = time.monotonic()
        dt = max(1e-6, wall - prev_wall)
        cpu = ((cur["cpu_ticks"] - prev["cpu_ticks"]) / cur["hz"]) / dt * 100.0
        sink.cpu_pct.append(cpu)
        sink.rss_mb.append(cur["rss_mb"])
        prev = cur
        prev_wall = wall


def nearest_top(tops: List[Dict[str, Any]], wall_ms: int) -> Optional[Dict[str, Any]]:
    if not tops:
        return None
    keys = [int(row["wall_ms"]) for row in tops]
    import bisect

    index = bisect.bisect_left(keys, wall_ms)
    candidates: List[Dict[str, Any]] = []
    if index < len(tops):
        candidates.append(tops[index])
    if index > 0:
        candidates.append(tops[index - 1])
    best = min(candidates, key=lambda row: abs(int(row["wall_ms"]) - wall_ms))
    chosen = dict(best)
    chosen["abs_dt_ms"] = abs(int(chosen["wall_ms"]) - wall_ms)
    return chosen


def parity_against_rows(
    tops: List[Dict[str, Any]],
    rows: List[Dict[str, Any]],
    max_dt_ms: float,
) -> Dict[str, Any]:
    ordered = sorted(tops, key=lambda row: int(row["wall_ms"]))
    compared = 0
    bid_abs: List[float] = []
    ask_abs: List[float] = []
    matched = 0
    for row in rows:
        hit = nearest_top(ordered, int(row["wall_ms"]))
        if hit is None or hit["abs_dt_ms"] > max_dt_ms:
            continue
        compared += 1
        bid_d = abs(float(hit["best_bid"]) - float(row["best_bid"]))
        ask_d = abs(float(hit["best_ask"]) - float(row["best_ask"]))
        bid_abs.append(bid_d)
        ask_abs.append(ask_d)
        if bid_d <= 0.1 and ask_d <= 0.1:
            matched += 1
    return {
        "rows": len(rows),
        "compared": compared,
        "exact_within_0_1jpy": matched,
        "best_bid_abs_jpy": percentiles(bid_abs),
        "best_ask_abs_jpy": percentiles(ask_abs),
    }
