"""
D0 Shared Market Feeder — production resident process.

Pure market infrastructure. No Strategy / Alpha / Fusion / Orders.
Public WebSocket only. No REST. No private API.

bitFlyer Public WS
  → non-blocking receive
  → OrderBookReplica (latest-state)
  → Raw async log
  → health + latest snapshot files (IPC for later consumers)
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.m1_feeder import (  # noqa: E402
    AsyncRawLog,
    MarketFeeder,
    sample_resources,
)
from antigravity.quant_pipeline.feeder_ipc import FeederIpcPublisher  # noqa: E402

DEFAULT_SYMBOL = "FX_BTC_JPY"
STATE_DIR = AG / "data" / "market_feeder"
LATEST_PATH = STATE_DIR / "latest.json"
HEALTH_PATH = STATE_DIR / "health.json"
EXEC_PATH = STATE_DIR / "executions.jsonl"
PID_PATH = STATE_DIR / "market_feeder.pid"
RAW_DIR = STATE_DIR / "raw"
LOG_PATH = AG / "logs" / "market_feeder.log"


def _atomic_write(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _raw_path_today() -> Path:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return RAW_DIR / f"date={day}" / "raw.jsonl"


class AsyncExecLog:
    """Background executions.jsonl writer. Never blocks the replica worker.

    Supports size/time rotation via reopen() without stopping the feeder process.
    """

    def __init__(
        self,
        path: Path,
        maxsize: int = 20_000,
        *,
        rotate_bytes: int = 256 * 1024 * 1024,
        rotate_sec: float = 86_400.0,
    ):
        self.path = path
        self.q: queue.Queue = queue.Queue(maxsize=maxsize)
        self.dropped = 0
        self.written = 0
        self.rotate_bytes = int(rotate_bytes)
        self.rotate_sec = float(rotate_sec)
        self._opened_wall = time.time()
        self._reopen_req = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="mf-exec-log", daemon=True)

    def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._thread.start()

    def put_line(self, line: str) -> None:
        try:
            self.q.put_nowait(line)
        except queue.Full:
            self.dropped += 1

    def request_reopen(self) -> None:
        self._reopen_req.set()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5.0)

    def _maybe_rotate(self, handle):
        """Rename current file and reopen append handle if size/age exceeded."""
        try:
            sz = self.path.stat().st_size if self.path.exists() else 0
        except OSError:
            sz = 0
        aged = (time.time() - self._opened_wall) >= self.rotate_sec
        oversized = sz >= self.rotate_bytes
        if not (aged or oversized or self._reopen_req.is_set()):
            return handle
        self._reopen_req.clear()
        try:
            handle.flush()
            handle.close()
        except Exception:
            pass
        try:
            if self.path.exists() and self.path.stat().st_size > 0:
                arch = self.path.parent / "archive"
                arch.mkdir(parents=True, exist_ok=True)
                ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                dest = arch / f"executions_{ts}.jsonl"
                os.replace(self.path, dest)
        except Exception:
            pass
        handle = self.path.open("a", encoding="utf-8")
        self._opened_wall = time.time()
        return handle

    def _loop(self) -> None:
        handle = self.path.open("a", encoding="utf-8")
        try:
            while not self._stop.is_set() or not self.q.empty():
                try:
                    line = self.q.get(timeout=0.2)
                except queue.Empty:
                    # Idle timeout: flush so Alpha/exec consumers are not stuck
                    # behind Python's ~8KB buffer waiting for the next %32 write.
                    try:
                        handle.flush()
                    except Exception:
                        pass
                    handle = self._maybe_rotate(handle)
                    continue
                handle.write(line + "\n")
                self.written += 1
                # Flush every write so continuous trades are not stuck behind
                # the %32 / 200ms idle gate (Alpha print consumers need low lag).
                handle.flush()
                handle = self._maybe_rotate(handle)
            handle.flush()
        finally:
            try:
                handle.close()
            except Exception:
                pass


class MarketFeederService:
    """Resident wrapper around M1 MarketFeeder. No consumer logic."""

    def __init__(
        self,
        symbol: str = DEFAULT_SYMBOL,
        health_interval_sec: float = 1.0,
        latest_interval_sec: float = 0.1,
    ):
        self.symbol = symbol
        self.health_interval_sec = health_interval_sec
        self.latest_interval_sec = latest_interval_sec
        self._stop = threading.Event()
        self._feeder: Optional[MarketFeeder] = None
        self._raw: Optional[AsyncRawLog] = None
        self._exec_log: Optional[AsyncExecLog] = None
        self._ipc: Optional[FeederIpcPublisher] = None
        self._health_thread: Optional[threading.Thread] = None
        self._resource_stop = threading.Event()
        self._started_wall_ms = int(time.time() * 1000)
        self._last_latest_pub = 0.0
        self._last_health_pub = 0.0
        self._last_published_board_token: Optional[Tuple[Any, ...]] = None
        self._last_latest_write_ts = 0.0
        self._latest_max_levels = int(os.environ.get("AGY_FEEDER_LATEST_MAX_LEVELS", "80"))
        self._inbound_q_peak = 0
        self._raw_q_peak = 0

    def request_stop(self, *_args: Any) -> None:
        self._stop.set()

    def run(self) -> int:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        RAW_DIR.mkdir(parents=True, exist_ok=True)
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        self._raw = AsyncRawLog(_raw_path_today())
        self._exec_log = AsyncExecLog(EXEC_PATH)
        self._exec_log.start()
        self._ipc = FeederIpcPublisher()
        self._feeder = MarketFeeder(symbol=self.symbol, raw_log=self._raw)
        self._feeder.on_applied = self._on_applied
        EXEC_PATH.parent.mkdir(parents=True, exist_ok=True)
        self._feeder.start()

        signal.signal(signal.SIGTERM, self.request_stop)
        signal.signal(signal.SIGINT, self.request_stop)

        self._health_thread = threading.Thread(target=self._health_loop, name="mf-health", daemon=True)
        self._health_thread.start()
        sampler = threading.Thread(
            target=sample_resources,
            args=(self._resource_stop, self._feeder.metrics, 2.0),
            name="mf-rss",
            daemon=True,
        )
        sampler.start()

        print(
            json.dumps(
                {
                    "event": "market_feeder_start",
                    "symbol": self.symbol,
                    "pid": os.getpid(),
                    "latest": str(LATEST_PATH),
                    "health": str(HEALTH_PATH),
                    "raw": str(_raw_path_today()),
                    "rest": False,
                    "private_api": False,
                    "strategy": False,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

        try:
            self._run_ws_forever()
        finally:
            self._stop.set()
            self._resource_stop.set()
            if self._feeder is not None:
                self._feeder.stop()
            if self._exec_log is not None:
                self._exec_log.stop()
            if self._ipc is not None:
                self._ipc.close()
            self._publish_health(final=True)
            if PID_PATH.exists():
                try:
                    if PID_PATH.read_text(encoding="utf-8").strip() == str(os.getpid()):
                        PID_PATH.unlink()
                except Exception:
                    pass
            print(json.dumps({"event": "market_feeder_stop", "pid": os.getpid()}), flush=True)
        return 0

    def _run_ws_forever(self) -> None:
        import websocket

        assert self._feeder is not None
        feeder = self._feeder
        snap_ch = f"lightning_board_snapshot_{self.symbol}"
        diff_ch = f"lightning_board_{self.symbol}"
        exec_ch = f"lightning_executions_{self.symbol}"
        channels = (snap_ch, diff_ch, exec_ch)

        def on_message(_ws: Any, msg_str: str) -> None:
            feeder.handle_message(msg_str)

        def on_open(ws: Any) -> None:
            feeder._connected = True
            for channel in channels:
                ws.send(json.dumps({"method": "subscribe", "params": {"channel": channel}}))

        def on_error(_ws: Any, error: Any) -> None:
            if error:
                print(json.dumps({"event": "ws_error", "error": str(error)}), flush=True)

        def on_close(_ws: Any, status: Any, msg: Any) -> None:
            feeder._connected = False
            if not self._stop.is_set():
                feeder.handle_close()

        while not self._stop.is_set():
            # Rotate raw path at UTC day boundary without restarting the process.
            if self._raw is not None:
                want = _raw_path_today()
                if self._raw.path != want:
                    self._raw.stop()
                    self._raw = AsyncRawLog(want)
                    self._raw.start()
                    feeder.raw_log = self._raw

            app = websocket.WebSocketApp(
                "wss://ws.lightstream.bitflyer.com/json-rpc",
                on_message=on_message,
                on_open=on_open,
                on_error=on_error,
                on_close=on_close,
            )
            feeder._ws_app = app  # type: ignore[attr-defined]
            closer = threading.Thread(
                target=self._close_when_stopped,
                args=(app,),
                name="mf-ws-stop",
                daemon=True,
            )
            closer.start()
            try:
                app.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as ex:
                print(json.dumps({"event": "ws_loop_error", "error": str(ex)}), flush=True)
            if self._stop.is_set():
                break
            time.sleep(1.0)

    def _close_when_stopped(self, app: Any) -> None:
        while not self._stop.wait(0.2):
            continue
        try:
            app.close()
        except Exception:
            pass

    def _health_loop(self) -> None:
        # latest.json at ~10Hz for consumers; health.json at 1Hz.
        # Disk IPC stays on this thread — never on the replica worker (D3-Q).
        while not self._stop.wait(0.05):
            now = time.time()
            self._sample_queue_depths()
            if now - self._last_latest_pub >= self.latest_interval_sec:
                self._publish_latest()
                self._last_latest_pub = now
            if now - self._last_health_pub >= self.health_interval_sec:
                self._publish_health(final=False)
                self._last_health_pub = now

    def _sample_queue_depths(self) -> None:
        if self._feeder is not None:
            try:
                depth = int(self._feeder.inbound.qsize())
                if depth > self._inbound_q_peak:
                    self._inbound_q_peak = depth
            except Exception:
                pass
        if self._raw is not None:
            try:
                depth = int(self._raw.q.qsize())
                if depth > self._raw_q_peak:
                    self._raw_q_peak = depth
            except Exception:
                pass

    def _on_applied(self, event: Any, _top: Dict[str, Any]) -> None:
        """IPC enqueue only. No disk I/O on the replica worker (D3-Q)."""
        kind = getattr(event, "kind", None)
        # latest.json is published by _health_loop (~10Hz). Do not fsync here.
        if kind != "execution":
            return
        rows = event.payload if isinstance(event.payload, list) else []
        if not rows:
            return
        if self._ipc is not None:
            try:
                self._ipc.buffer_prints([row for row in rows if isinstance(row, dict)])
            except Exception:
                pass
        if self._exec_log is None:
            return
        line = json.dumps(
            {
                "wall_ms": int(event.recv_wall_ms),
                "rows": [row for row in rows if isinstance(row, dict)],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        self._exec_log.put_line(line)

    def _book_snapshot(self) -> Dict[str, Any]:
        assert self._feeder is not None
        max_lv = self._latest_max_levels if self._latest_max_levels > 0 else None
        book = self._feeder.replica.export_book(max_levels=max_lv)
        now_ms = int(time.time() * 1000)
        board_age_ms = None
        if book.get("board_wall_ms"):
            board_age_ms = now_ms - int(book["board_wall_ms"])
        return {"book": book, "now_ms": now_ms, "board_age_ms": board_age_ms}

    def _publish_latest(self) -> None:
        if self._feeder is None:
            return
        now_mono = time.monotonic()
        token_fn = getattr(self._feeder.replica, "board_state_token", None)
        token = token_fn() if callable(token_fn) else None
        if (
            token is not None
            and token == self._last_published_board_token
            and (now_mono - self._last_latest_write_ts) < 1.0
        ):
            return
        snap = self._book_snapshot()
        self._last_published_board_token = token
        self._last_latest_write_ts = now_mono
        book = snap["book"]
        bids = book.get("bids") or []
        asks = book.get("asks") or []
        latest = {
            "symbol": self.symbol,
            "wall_ms": snap["now_ms"],
            "board_wall_ms": book.get("board_wall_ms"),
            "board_age_ms": snap["board_age_ms"],
            "best_bid": book.get("best_bid"),
            "best_ask": book.get("best_ask"),
            "mid": book.get("mid"),
            "best_bid_size": book.get("best_bid_size"),
            "best_ask_size": book.get("best_ask_size"),
            "bid_levels": len(bids),
            "ask_levels": len(asks),
            "bid_levels_total": book.get("bid_levels"),
            "ask_levels_total": book.get("ask_levels"),
            "bids": bids,
            "asks": asks,
            "stale": bool(book.get("stale")),
            "awaiting_snapshot": bool(book.get("awaiting_snapshot")),
            "source": "shared_feeder",
            "rest": False,
            "executions_path": str(EXEC_PATH),
        }
        try:
            _atomic_write(LATEST_PATH, latest)
        except Exception as ex:
            print(json.dumps({"event": "latest_write_error", "error": str(ex)}), flush=True)
        # Zero-parse UDS fan-out at latest cadence (~10Hz / 100ms)
        if self._ipc is not None:
            try:
                bids = latest.get("bids") or []
                asks = latest.get("asks") or []
                bid_d5 = float(sum(float(x.get("size") or 0.0) for x in bids[:5]))
                ask_d5 = float(sum(float(x.get("size") or 0.0) for x in asks[:5]))
                bb = float(latest.get("best_bid") or 0.0)
                ba = float(latest.get("best_ask") or 0.0)
                mid = float(latest.get("mid") or 0.0)
                skew = 0.0
                if mid > 0 and bb > 0 and ba > bb:
                    micro = 0.5 * (bb + ba)
                    skew = (micro - mid) / mid * 1e4
                self._ipc.publish_book(
                    wall_ms=int(latest.get("wall_ms") or 0),
                    board_wall_ms=int(latest.get("board_wall_ms") or 0),
                    bb=bb,
                    ba=ba,
                    mid=mid,
                    bb_sz=float(latest.get("best_bid_size") or 0.0),
                    ba_sz=float(latest.get("best_ask_size") or 0.0),
                    bid_depth5=bid_d5,
                    ask_depth5=ask_d5,
                    micro_skew_bp=skew,
                )
            except Exception:
                pass

    def _publish_health(self, final: bool) -> None:
        if self._feeder is None:
            return
        self._sample_queue_depths()
        snap = self._book_snapshot()
        book = snap["book"]
        metrics = self._feeder.metrics.report()
        if self._raw is not None:
            metrics["log_drops"] = self._raw.dropped
            metrics["log_written"] = self._raw.written
        inbound_q = 0
        raw_q = 0
        try:
            inbound_q = int(self._feeder.inbound.qsize())
        except Exception:
            pass
        try:
            raw_q = int(self._raw.q.qsize()) if self._raw is not None else 0
        except Exception:
            pass
        # Keep latest fresh on health ticks / shutdown too.
        self._publish_latest()
        self._last_latest_pub = time.time()
        health = {
            "service": "market_feeder",
            "pid": os.getpid(),
            "symbol": self.symbol,
            "running": not final,
            "connected": bool(getattr(self._feeder, "_connected", False)),
            "started_wall_ms": self._started_wall_ms,
            "wall_ms": snap["now_ms"],
            "board_age_ms": snap["board_age_ms"],
            "stale": bool(book.get("stale")),
            "awaiting_snapshot": bool(book.get("awaiting_snapshot")),
            "metrics": {
                "messages": metrics.get("messages"),
                "drops": metrics.get("drops"),
                "log_drops": metrics.get("log_drops"),
                "exec_log_drops": (self._exec_log.dropped if self._exec_log else 0),
                "reconnects": metrics.get("reconnects"),
                "stale_entries": metrics.get("stale_entries"),
                "receive_to_readable_us": metrics.get("receive_to_readable_us"),
                "queue_wait_us": metrics.get("queue_wait_us"),
                "inbound_qsize": inbound_q,
                "inbound_qsize_peak": self._inbound_q_peak,
                "raw_qsize": raw_q,
                "raw_qsize_peak": self._raw_q_peak,
                "rss_mb": metrics.get("rss_mb"),
                "cpu_pct": metrics.get("cpu_pct"),
                # P4 D2.3: per-peer UDS fan-out drops (observe-only; no restart)
                **(self._ipc.metrics_snapshot() if self._ipc is not None else {}),
            },
            "paths": {
                "latest": str(LATEST_PATH),
                "health": str(HEALTH_PATH),
                "executions": str(EXEC_PATH),
                "raw": str(self._raw.path if self._raw else _raw_path_today()),
            },
            "policy": {
                "rest": False,
                "private_api": False,
                "strategy": False,
                "alpha": False,
                "fusion": False,
            },
        }
        try:
            _atomic_write(HEALTH_PATH, health)
        except Exception as ex:
            print(json.dumps({"event": "health_write_error", "error": str(ex)}), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="D0 Shared Market Feeder")
    parser.add_argument("--symbol", default=DEFAULT_SYMBOL)
    parser.add_argument("--health-interval-sec", type=float, default=1.0)
    args = parser.parse_args()
    # Refuse accidental trading env in this process.
    os.environ["ENABLE_REAL_TRADING"] = "false"
    return MarketFeederService(
        symbol=args.symbol,
        health_interval_sec=args.health_interval_sec,
    ).run()


if __name__ == "__main__":
    raise SystemExit(main())
