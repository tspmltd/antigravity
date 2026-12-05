#!/usr/bin/env python3
"""TF2BP Shadow Research (WIRE=NO · SHADOW_ONLY).

Observes FX_BTC_JPY every 10s bar close. Records FLOW → FUTURE MID features,
BUY candidates, virtual trades with current TF2BP entry/exit, absorption /
success watches, and score-bucket calibration.

Hard rules:
  - Never call send_order / BitFlyer private order endpoints
  - Never mutate LIVE stop/GO flags or restart LIVE units
  - Never gate on multi-minute price trend (past returns are features only)
  - Threshold 0.55 is observed, not changed
"""
from __future__ import annotations

import argparse
import json
import math
import os
import queue
import signal
import sys
import threading
import time
import traceback
import urllib.request
import uuid
from collections import Counter, deque
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

BASE_DIR = "/home/azureuser/antigravity"
PID_PATH = os.path.join(BASE_DIR, "data", "tf2bp_shadow_research.pid")
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from antigravity.strategies.tf2bp_strategy import (  # noqa: E402
    COST_BP,
    P2_MIN,
    THR,
    TF2BPStrategy,
)
from antigravity.quant_pipeline.entry_v2_shadow_lock import EntryV2ShadowLock  # noqa: E402

JST = timezone(timedelta(hours=9))
CFG_DEFAULT = os.path.join(BASE_DIR, "configs", "tf2bp_shadow_research.json")
BOARD_URL = "https://api.bitflyer.com/v1/board?product_code={}"
EXEC_URL = "https://api.bitflyer.com/v1/executions?product_code={}&count=100"
WS_URL = "wss://ws.lightstream.bitflyer.com/json-rpc"


def _jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z")


def _utc_ms() -> int:
    return int(time.time() * 1000)


def _bp(a: float, b: float) -> Optional[float]:
    if a is None or b is None or b <= 0 or not math.isfinite(a) or not math.isfinite(b):
        return None
    return (a / b - 1.0) * 1e4


def _ratio(b: float, s: float) -> Optional[float]:
    t = b + s
    return (b / t) if t > 0 else None


def _ndelta(b: float, s: float) -> Optional[float]:
    t = b + s
    return ((b - s) / t) if t > 0 else None


def _fetch_json(url: str, timeout: float = 4.0) -> Any:
    from antigravity.quant_pipeline.public_rest_gate import fetch_public_json

    return fetch_public_json(url, timeout=timeout, user_agent="tf2bp-shadow-research/2")


class ShadowWsMarket:
    """Push board + executions via lightstream. Avoids public REST when healthy."""

    def __init__(self, symbol: str):
        self.symbol = symbol
        self.running = False
        self.connected = False
        self.last_error = ""
        self.message_count = 0
        self._lock = threading.Lock()
        self._bids: Dict[float, float] = {}
        self._asks: Dict[float, float] = {}
        self._exec_buf: List[Dict[str, Any]] = []
        self._board_ts = 0.0
        self._board_updates = 0
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._thread = threading.Thread(target=self._loop, name="tf2bp-shadow-ws", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.running = False

    def healthy(self, max_age_sec: float = 5.0) -> bool:
        with self._lock:
            return self.connected and self._board_ts > 0 and (time.time() - self._board_ts) <= max_age_sec

    def snapshot(self) -> Optional[Tuple[Dict[str, Any], List[Dict[str, Any]], Dict[str, Any]]]:
        """Copy board + drain executions. Meta is read-path age only; no book change."""
        with self._lock:
            if not self._bids and not self._asks:
                return None
            read_wall = time.time()
            board_ts = float(self._board_ts or 0.0)
            bids = [{"price": px, "size": sz} for px, sz in sorted(self._bids.items(), reverse=True)]
            asks = [{"price": px, "size": sz} for px, sz in sorted(self._asks.items())]
            mid = 0.0
            if bids and asks:
                mid = (float(bids[0]["price"]) + float(asks[0]["price"])) / 2.0
            board = {"mid_price": mid, "bids": bids, "asks": asks}
            execs = list(self._exec_buf)
            self._exec_buf.clear()
            meta = {
                "read_wall": read_wall,
                "board_ts": board_ts,
                "board_age_ms": (read_wall - board_ts) * 1000.0 if board_ts > 0 else None,
                "board_updates": int(self._board_updates),
                "message_count": int(self.message_count),
                "connected": bool(self.connected),
            }
            return board, execs, meta

    @staticmethod
    def _apply_level(book: Dict[float, float], lv: Dict[str, Any]) -> None:
        price = round(float(lv.get("price") or 0.0), 1)
        size = float(lv.get("size") or 0.0)
        if price <= 0:
            return
        if size <= 0:
            book.pop(price, None)
        else:
            book[price] = size

    def _loop(self) -> None:
        try:
            import websocket
        except Exception as ex:
            self.last_error = f"websocket import failed: {ex}"
            self.running = False
            return
        snap_ch = f"lightning_board_snapshot_{self.symbol}"
        diff_ch = f"lightning_board_{self.symbol}"
        exec_ch = f"lightning_executions_{self.symbol}"
        while self.running:
            try:
                def on_message(ws, msg_str):
                    self.message_count += 1
                    try:
                        data = json.loads(msg_str)
                    except Exception:
                        return
                    if data.get("method") != "channelMessage":
                        return
                    params = data.get("params") or {}
                    ch = params.get("channel")
                    message = params.get("message")
                    with self._lock:
                        if ch == snap_ch and isinstance(message, dict):
                            self._bids = {
                                round(float(lv.get("price") or 0), 1): float(lv.get("size") or 0)
                                for lv in (message.get("bids") or [])
                                if float(lv.get("price") or 0) > 0 and float(lv.get("size") or 0) > 0
                            }
                            self._asks = {
                                round(float(lv.get("price") or 0), 1): float(lv.get("size") or 0)
                                for lv in (message.get("asks") or [])
                                if float(lv.get("price") or 0) > 0 and float(lv.get("size") or 0) > 0
                            }
                            self._board_ts = time.time()
                            self._board_updates += 1
                        elif ch == diff_ch and isinstance(message, dict):
                            for lv in message.get("bids") or []:
                                self._apply_level(self._bids, lv)
                            for lv in message.get("asks") or []:
                                self._apply_level(self._asks, lv)
                            self._board_ts = time.time()
                            self._board_updates += 1
                        elif ch == exec_ch and isinstance(message, list):
                            for row in message:
                                if isinstance(row, dict):
                                    self._exec_buf.append(row)
                            # executions alone do not refresh board age

                def on_open(ws):
                    self.connected = True
                    for ch in (snap_ch, diff_ch, exec_ch):
                        ws.send(json.dumps({"method": "subscribe", "params": {"channel": ch}}))

                def on_error(ws, error):
                    if error:
                        self.last_error = str(error)

                def on_close(ws, status, msg):
                    self.connected = False

                app = websocket.WebSocketApp(
                    WS_URL,
                    on_message=on_message,
                    on_open=on_open,
                    on_error=on_error,
                    on_close=on_close,
                )
                app.run_forever(ping_interval=20, ping_timeout=10)
            except Exception as ex:
                self.last_error = str(ex)
            self.connected = False
            if self.running:
                time.sleep(1.0)


class AsyncJsonlWriter:
    """Non-blocking append JSONL. Research I/O never blocks the poll loop hard."""

    def __init__(self, out_dir: str):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.q: "queue.Queue[Tuple[str, Dict[str, Any]]]" = queue.Queue(maxsize=20000)
        self.dropped = 0
        self.written = 0
        self._stop = False
        self._t = threading.Thread(target=self._loop, daemon=True, name="tf2bp-shadow-writer")
        self._t.start()

    def put(self, table: str, row: Dict[str, Any]) -> None:
        try:
            self.q.put_nowait((table, row))
        except queue.Full:
            self.dropped += 1

    def _path(self, table: str) -> Path:
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        d = self.out_dir / table / f"date={day}"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{table}.jsonl"

    def _loop(self) -> None:
        buffers: Dict[str, List[Dict[str, Any]]] = {}
        last = time.time()
        while not self._stop:
            try:
                table, row = self.q.get(timeout=0.5)
                buffers.setdefault(table, []).append(row)
            except queue.Empty:
                pass
            now = time.time()
            if now - last >= 2.0 or any(len(v) >= 50 for v in buffers.values()):
                for table, rows in list(buffers.items()):
                    if not rows:
                        continue
                    path = self._path(table)
                    with path.open("a", encoding="utf-8") as f:
                        for r in rows:
                            f.write(json.dumps(r, ensure_ascii=False) + "\n")
                    self.written += len(rows)
                    buffers[table] = []
                last = now

    def stop(self) -> None:
        self._stop = True
        self._t.join(timeout=5)


class ExecIntegrity:
    """Track unique bitFlyer execution ids. Detect live-style last-N double counting."""

    def __init__(self, window: int = 20000):
        self.seen: Set[int] = set()
        self.order: Deque[int] = deque()
        self.window = window
        self.raw_poll_count = 0
        self.unique_total = 0
        self.duplicate_total = 0
        self.buy_raw = 0.0
        self.sell_raw = 0.0
        self.buy_unique = 0.0
        self.sell_unique = 0.0
        self.alerts = 0

    def ingest(self, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        """rows: newest first (bitFlyer default). Returns unique NEW trades this poll."""
        self.raw_poll_count += len(rows or [])
        new_buys: List[float] = []
        new_sells: List[float] = []
        sizes_buy: List[float] = []
        sizes_sell: List[float] = []
        buy_raw = sell_raw = 0.0
        dup = 0
        for r in rows or []:
            try:
                eid = int(r.get("id") or 0)
            except Exception:
                continue
            if eid <= 0:
                continue
            sz = float(r.get("size") or 0.0)
            side = str(r.get("side") or "").upper()
            if side == "BUY":
                buy_raw += sz
            elif side == "SELL":
                sell_raw += sz
            if eid in self.seen:
                dup += 1
                self.duplicate_total += 1
                continue
            self.seen.add(eid)
            self.order.append(eid)
            self.unique_total += 1
            while len(self.order) > self.window:
                old = self.order.popleft()
                self.seen.discard(old)
            if side == "BUY":
                new_buys.append(sz)
                sizes_buy.append(sz)
                self.buy_unique += sz
            elif side == "SELL":
                new_sells.append(sz)
                sizes_sell.append(sz)
                self.sell_unique += sz
        self.buy_raw += buy_raw
        self.sell_raw += sell_raw
        # Live-style diagnostic: last-50 sum every poll count vs unique increment.
        live_style_buy = sum(
            float(r.get("size") or 0)
            for r in (rows or [])[:50]
            if str(r.get("side") or "").upper() == "BUY"
        )
        live_style_sell = sum(
            float(r.get("size") or 0)
            for r in (rows or [])[:50]
            if str(r.get("side") or "").upper() == "SELL"
        )
        alert = False
        # If this poll returned mostly already-seen ids, live-style summing would inflate.
        if rows and dup >= max(1, int(0.5 * len(rows))):
            alert = True
            self.alerts += 1
        return {
            "new_buy_vol": float(sum(new_buys)),
            "new_sell_vol": float(sum(new_sells)),
            "buy_sizes": sizes_buy,
            "sell_sizes": sizes_sell,
            "exec_count_raw": len(rows or []),
            "exec_count_unique_new": len(new_buys) + len(new_sells),
            "duplicate_exec_count": dup,
            "buy_volume_raw_poll": buy_raw,
            "sell_volume_raw_poll": sell_raw,
            "buy_volume_unique_new": float(sum(new_buys)),
            "sell_volume_unique_new": float(sum(new_sells)),
            "live_style_last50_buy": live_style_buy,
            "live_style_last50_sell": live_style_sell,
            "p0_data_integrity_alert": alert,
            "alerts_total": self.alerts,
            "unique_total": self.unique_total,
            "duplicate_total": self.duplicate_total,
        }


class ShadowConfig:
    def __init__(self, path: str):
        with open(path, "r", encoding="utf-8") as f:
            self.raw = json.load(f)
        self.symbol = self.raw.get("symbol", "FX_BTC_JPY")
        # Local loop cadence (WS path). REST fallback uses max(poll, rest_min_interval).
        self.poll = float(self.raw.get("poll_interval_sec", 2.0))
        self.feed_mode = str(self.raw.get("feed_mode", "websocket")).lower()
        # D4-A OBSERVE / D4-B FORM. Decisions stay on legacy WS until D4-C.
        self.dual_view_observe = bool(self.raw.get("dual_view_observe", False))
        self.dual_view_form = bool(self.raw.get("dual_view_form", False))
        self.dual_view_legacy_interval_sec = float(self.raw.get("dual_view_legacy_interval_sec", 1.0))
        # D4-C/D: shared_feeder | websocket.
        self.market_primary = str(self.raw.get("market_primary", "websocket")).strip().lower()
        self.ws_standby = bool(self.raw.get("ws_standby", True))
        # D4-D: false → no /v1/board|/v1/executions when Feeder is primary.
        self.rest_fallback = bool(self.raw.get("rest_fallback", True))
        self.rest_min_interval = float(self.raw.get("rest_min_interval_sec", 1.5))
        self.ws_stale_sec = float(self.raw.get("ws_stale_sec", 5.0))
        self.bar_sec = float(self.raw.get("bar_sec", 10.0))
        self.cost_bp = float(self.raw.get("estimated_cost_bp", 1.5))
        self.cost_note = str(self.raw.get("cost_note", "estimated"))
        self.clf = self.raw.get("classification") or {}
        self.fail = self.raw.get("failure") or {}
        self.horizons = [int(x) for x in (self.raw.get("horizons_sec") or [10, 20, 30, 60, 120, 180, 300])]
        self.large = float(self.raw.get("large_trade_btc", 0.05))
        paths = self.raw.get("paths") or {}
        self.out_dir = os.path.join(BASE_DIR, paths.get("out_dir", "data/tf2bp_shadow"))
        self.log_path = os.path.join(BASE_DIR, paths.get("log", "logs/tf2bp_shadow_research.log"))


class Tf2bpShadowResearch:
    def __init__(self, cfg: ShadowConfig):
        self.cfg = cfg
        self.writer = AsyncJsonlWriter(cfg.out_dir)
        self.execs = ExecIntegrity()
        self.strat = TF2BPStrategy({"order_size_btc": 0.001})
        self.running = True
        self.bars: Deque[Dict[str, Any]] = deque(maxlen=2500)
        self.cur: Optional[Dict[str, Any]] = None
        self.pending_futures: List[Dict[str, Any]] = []
        self.open_trade: Optional[Dict[str, Any]] = None
        self.closed_trades: List[Dict[str, Any]] = []
        self.obs_n = 0
        self.cand_n = 0
        self.absorb_n = 0
        self.success_n = 0
        self.last_board: Optional[Dict[str, Any]] = None
        self.prev_asks: Optional[Dict[float, float]] = None
        self.prev_bids: Optional[Dict[float, float]] = None
        self.score_bucket_stats: Dict[str, Counter] = {}
        # Always tee to cfg.log_path so IDE/agy launches still persist logs.
        # Start script may also redirect stdout to the same file — detect that
        # and skip the second write to avoid duplicate lines.
        self._log_lock = threading.Lock()
        self._log_tee = True
        self.start_ts = time.time()
        self.poll_lat_ms: Deque[float] = deque(maxlen=200)
        self.feed_source = "init"
        self._rest_ok = 0
        self._rest_fail = 0
        self._ws_ok = 0
        self.ws: Optional[ShadowWsMarket] = None
        # D4-D: no ShadowWsMarket when Feeder-primary and ws_standby=false.
        want_ws = False
        if self.cfg.market_primary in ("shared_feeder", "feeder"):
            want_ws = bool(self.cfg.ws_standby)
        elif self.cfg.feed_mode in ("websocket", "ws", "auto"):
            want_ws = True
        if want_ws:
            self.ws = ShadowWsMarket(self.cfg.symbol)
        self._feeder_primary = None
        self._dual_view = None
        self._stale = False
        if self.cfg.market_primary in ("shared_feeder", "feeder"):
            from antigravity.quant_pipeline.feeder_dual_view_observe import (
                FeederDualViewObserve,
                FeederShadowPrimary,
            )

            self._feeder_primary = FeederShadowPrimary()
            self._dual_view = FeederDualViewObserve(
                legacy_interval_sec=self.cfg.dual_view_legacy_interval_sec
            )
            if self.cfg.ws_standby:
                self.log(
                    "D4-C Shared Feeder PRIMARY armed "
                    "(Legacy 1s + Latest; SHADOW WS=rollback standby; REST last resort unless disabled)"
                )
            else:
                self.log(
                    "D4-D Shared Feeder ONLY armed "
                    "(Legacy 1s + Latest; no ShadowWsMarket; no REST market fallback; "
                    "Feeder STALE → SHADOW STALE / decisions suppressed)"
                )
        elif self.cfg.dual_view_observe or self.cfg.dual_view_form:
            from antigravity.quant_pipeline.feeder_dual_view_observe import FeederDualViewObserve

            self._dual_view = FeederDualViewObserve(
                legacy_interval_sec=self.cfg.dual_view_legacy_interval_sec
            )
            if self.cfg.dual_view_form:
                self.log(
                    "D4-B Dual View FORM armed "
                    f"(Feeder→Legacy@{self.cfg.dual_view_legacy_interval_sec:.0f}s + Latest; "
                    "decisions still legacy WS primary; Feeder not 1s-throttled)"
                )
            else:
                self.log("D4-A Dual View OBSERVE armed (legacy WS still primary; Feeder compare only)")
        # Phase-1B ENTRY v2 locked observers (A2/C3/B1) — research only, Baseline untouched
        try:
            self.entry_v2 = EntryV2ShadowLock()
            self.log(
                "ENTRY_v2 lock armed: "
                + ",".join(self.entry_v2.lock.get("priority_order") or [])
            )
        except Exception as ex:
            self.entry_v2 = None
            self.log(f"ENTRY_v2 lock disabled: {ex}")
        signal.signal(signal.SIGTERM, self._sig)
        signal.signal(signal.SIGINT, self._sig)

    def _sig(self, *_a) -> None:
        self.running = False
        if self.ws is not None:
            self.ws.stop()

    def _stdout_already_log_file(self) -> bool:
        """True when stdout is already redirected to cfg.log_path (start script)."""
        try:
            out = os.path.realpath(f"/proc/self/fd/{sys.stdout.fileno()}")
            return out == os.path.realpath(self.cfg.log_path)
        except Exception:
            return False

    def log(self, msg: str) -> None:
        line = f"[{_jst()}] {msg}"
        print(line, flush=True)
        if not self._log_tee or self._stdout_already_log_file():
            return
        try:
            with self._log_lock:
                os.makedirs(os.path.dirname(self.cfg.log_path), exist_ok=True)
                with open(self.cfg.log_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
        except Exception:
            pass

    def _write_pidfile(self) -> None:
        try:
            os.makedirs(os.path.dirname(PID_PATH), exist_ok=True)
            with open(PID_PATH, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        except Exception as ex:
            self.log(f"pidfile write failed: {ex}")

    @staticmethod
    def _book_map(levels: List[Dict[str, Any]]) -> Dict[float, float]:
        out: Dict[float, float] = {}
        for lv in levels or []:
            px = round(float(lv.get("price") or 0), 1)
            sz = float(lv.get("size") or 0)
            if px > 0 and sz > 0:
                out[px] = sz
        return out

    def _side_cr(self, prev: Dict[float, float], curr: Dict[float, float], traded: Dict[float, float]) -> Tuple[float, float]:
        cancel = refill = 0.0
        for price in set(prev) | set(curr) | set(traded):
            before = prev.get(price, 0.0)
            after = curr.get(price, 0.0)
            hit = traded.get(price, 0.0)
            residual = after - before + hit
            if residual >= 0:
                refill += residual
            else:
                cancel += -residual
        return cancel, refill

    def _fetch_market_raw(self) -> Optional[Tuple[Dict[str, Any], List[Dict[str, Any]], str, Dict[str, Any]]]:
        """Return (board, exec_rows, source, read_meta).

        D4-D (shared_feeder + !ws_standby + !rest_fallback):
          Feeder only. Miss → None (SHADOW STALE). No bitFlyer WS/REST.
        D4-C (shared_feeder + ws_standby): Feeder → WS standby → optional REST.
        Legacy: WS → REST.
        """
        if self.cfg.market_primary in ("shared_feeder", "feeder") and self._feeder_primary is not None:
            snap = self._feeder_primary.snapshot()
            if snap is not None:
                self._stale = False
                board, exec_rows, meta = snap
                return board, exec_rows, "shared_feeder", meta
            # D4-C standby only
            if self.cfg.ws_standby and self.ws is not None and self.ws.healthy(self.cfg.ws_stale_sec):
                wsnap = self.ws.snapshot()
                if wsnap is not None:
                    board, exec_rows, meta = wsnap
                    self._ws_ok += 1
                    self._stale = False
                    now_a = time.time()
                    if now_a - getattr(self, "_last_standby_log_ts", 0.0) >= 15.0:
                        self._last_standby_log_ts = now_a
                        self.log(
                            f"D4-C Feeder primary miss ({self._feeder_primary.last_error!r}) "
                            "→ WS standby"
                        )
                    return board, exec_rows, "websocket_standby", meta
            # D4-D boundary: no bitFlyer market fallback.
            if not self.cfg.rest_fallback:
                self._stale = True
                now_a = time.time()
                if now_a - getattr(self, "_last_stale_log_ts", 0.0) >= 15.0:
                    self._last_stale_log_ts = now_a
                    self.log(
                        f"SHADOW STALE · Feeder miss ({self._feeder_primary.last_error!r}) · "
                        "decisions suppressed · no WS/REST fallback"
                    )
                return None
            # rest_fallback still enabled (should not happen in D4-D config)
        elif self.ws is not None and self.ws.healthy(self.cfg.ws_stale_sec):
            snap = self.ws.snapshot()
            if snap is not None:
                board, exec_rows, meta = snap
                self._ws_ok += 1
                return board, exec_rows, "websocket", meta
        if self.cfg.feed_mode == "websocket" and self.cfg.market_primary not in ("shared_feeder", "feeder"):
            if self.ws is not None and self.ws.connected and self.last_board is not None:
                snap = self.ws.snapshot()
                if snap is not None:
                    board, exec_rows, meta = snap
                    self._ws_ok += 1
                    return board, exec_rows, "websocket", meta
        if not self.cfg.rest_fallback:
            return None
        try:
            from antigravity.quant_pipeline.public_rest_gate import get_public_rest_gate

            get_public_rest_gate(min_interval_sec=self.cfg.rest_min_interval)
            board = _fetch_json(BOARD_URL.format(self.cfg.symbol))
            exec_rows = _fetch_json(EXEC_URL.format(self.cfg.symbol))
            if not isinstance(board, dict):
                return None
            self._rest_ok += 1
            now = time.time()
            return board, (exec_rows if isinstance(exec_rows, list) else []), "rest", {
                "read_wall": now,
                "board_ts": now,
                "board_age_ms": 0.0,
                "board_updates": None,
                "message_count": None,
                "connected": False,
            }
        except Exception as ex:
            self._rest_fail += 1
            now = time.time()
            if now - getattr(self, "_last_poll_err_ts", 0.0) >= 15.0:
                self._last_poll_err_ts = now
                ws_note = ""
                if self.ws is not None:
                    ws_note = f" ws_connected={self.ws.connected} ws_err={self.ws.last_error!r}"
                self.log(f"poll error: {ex}{ws_note}")
            return None

    def poll_market(self) -> Optional[Dict[str, Any]]:
        self._read_meta = None
        t0 = time.time()
        raw = self._fetch_market_raw()
        if raw is None:
            if self._stale:
                self.feed_source = "stale"
            return None
        board, exec_rows, source, meta = raw
        self.feed_source = source
        self._read_meta = meta
        integ = self.execs.ingest(exec_rows if isinstance(exec_rows, list) else [])
        if integ.get("p0_data_integrity_alert"):
            # Expected on quiet markets when re-polling the same last-N page.
            # Record + log at most once per 60s; volumes still use unique IDs only.
            now_a = time.time()
            last_a = getattr(self, "_last_p0_alert_ts", 0.0)
            if now_a - last_a >= 60.0:
                self._last_p0_alert_ts = now_a
                self.writer.put(
                    "alerts",
                    {
                        "ts_jst": _jst(),
                        "type": "P0_DATA_INTEGRITY_ALERT",
                        "detail": (
                            ">=50% of polled executions already seen "
                            "(live-style last-N summing would inflate; "
                            "shadow volumes use unique exec ids only)"
                        ),
                        **{k: integ[k] for k in (
                            "exec_count_raw",
                            "exec_count_unique_new",
                            "duplicate_exec_count",
                            "live_style_last50_buy",
                            "live_style_last50_sell",
                            "alerts_total",
                        )},
                    },
                )
                self.log(
                    f"[P0 DATA INTEGRITY ALERT] dup={integ['duplicate_exec_count']}/"
                    f"{integ['exec_count_raw']} unique_new={integ['exec_count_unique_new']} "
                    f"(rate-limited; unique-path OK)"
                )

        bids = board.get("bids") or []
        asks = board.get("asks") or []
        best_bid = float(bids[0]["price"]) if bids else 0.0
        best_ask = float(asks[0]["price"]) if asks else 0.0
        bid_sz = float(bids[0]["size"]) if bids else 0.0
        ask_sz = float(asks[0]["size"]) if asks else 0.0
        # D4 Dual View — never overrides legacy board/source used for decisions.
        if self._dual_view is not None and best_bid > 0 and best_ask > 0:
            try:
                if self.cfg.dual_view_form or self.cfg.market_primary in ("shared_feeder", "feeder"):
                    _leg, _lat, rec = self._dual_view.form_views()
                    if rec is not None:
                        if self.cfg.market_primary in ("shared_feeder", "feeder"):
                            rec["primary_decisions"] = "shared_feeder_legacy"
                        self.writer.put(
                            "dual_view_form",
                            {
                                "ts_jst": _jst(),
                                "decision_source": source,
                                "decision_bid": best_bid,
                                "decision_ask": best_ask,
                                # keep old keys for D4-B readers
                                "ws_primary_source": source,
                                "ws_primary_bid": best_bid,
                                "ws_primary_ask": best_ask,
                                **rec,
                            },
                        )
                else:
                    feeder_touch = self._dual_view.poll()
                    if feeder_touch is not None:
                        cmp = self._dual_view.compare_touch(best_bid, best_ask, feeder_touch)
                        self.writer.put(
                            "dual_view",
                            {
                                "ts_jst": _jst(),
                                "legacy_source": source,
                                **cmp,
                            },
                        )
            except Exception:
                pass
        mid = float(board.get("mid_price") or 0.0) or (
            (best_bid + best_ask) / 2.0 if best_bid and best_ask else 0.0
        )
        tot_b = sum(float(b.get("size") or 0) for b in bids)
        tot_a = sum(float(a.get("size") or 0) for a in asks)
        denom = tot_b + tot_a
        imbalance = (tot_b - tot_a) / denom if denom > 0 else 0.0
        if bid_sz > 0 and ask_sz > 0:
            micro = (best_bid * ask_sz + best_ask * bid_sz) / (bid_sz + ask_sz)
        else:
            micro = mid
        curr_bids = self._book_map(bids)
        curr_asks = self._book_map(asks)
        # price→size maps for cancel/refill from unique new trades this poll
        buy_at: Dict[float, float] = {}
        sell_at: Dict[float, float] = {}
        for r in exec_rows or []:
            try:
                eid = int(r.get("id") or 0)
            except Exception:
                continue
            # only attribute CR using new trades already counted in integ? Use poll trades with size
            # Approximate: use all rows' price map for residual math vs prev board
            px = round(float(r.get("price") or 0), 1)
            sz = float(r.get("size") or 0)
            side = str(r.get("side") or "").upper()
            if px <= 0:
                continue
            if side == "BUY":
                buy_at[px] = buy_at.get(px, 0.0) + sz
            elif side == "SELL":
                sell_at[px] = sell_at.get(px, 0.0) + sz
        ask_cancel = ask_refill = bid_cancel = bid_refill = None
        if self.prev_asks is not None and self.prev_bids is not None:
            bid_cancel, bid_refill = self._side_cr(self.prev_bids, curr_bids, sell_at)
            ask_cancel, ask_refill = self._side_cr(self.prev_asks, curr_asks, buy_at)
        self.prev_bids = curr_bids
        self.prev_asks = curr_asks

        lat = (time.time() - t0) * 1000.0
        self.poll_lat_ms.append(lat)
        snap = {
            "ts": time.time(),
            "ts_ms": _utc_ms(),
            "mid": mid,
            "best_bid": best_bid,
            "best_ask": best_ask,
            "spread": (best_ask - best_bid) if best_ask and best_bid else None,
            "bid_sz": bid_sz,
            "ask_sz": ask_sz,
            "bid_depth": tot_b,
            "ask_depth": tot_a,
            "imbalance": imbalance,
            "micro_price": micro,
            "micro_dev": micro - mid,
            "buy_vol_new": integ["new_buy_vol"],
            "sell_vol_new": integ["new_sell_vol"],
            "buy_sizes": integ["buy_sizes"],
            "sell_sizes": integ["sell_sizes"],
            "ask_cancel": ask_cancel,
            "ask_refill": ask_refill,
            "bid_cancel": bid_cancel,
            "bid_refill": bid_refill,
            "integrity": integ,
            "latency_ms": lat,
        }
        self.last_board = snap
        return snap

    def _roll_bar(self, snap: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        now = snap["ts"]
        start = int(now // self.cfg.bar_sec) * int(self.cfg.bar_sec)
        mid = float(snap["mid"])
        closed = None
        if self.cur is None or int(self.cur["start"]) != start:
            closed = self.cur
            self.cur = {
                "start": float(start),
                "start_ms": int(start * 1000),
                "open": mid,
                "high": mid,
                "low": mid,
                "close": mid,
                "buy": 0.0,
                "sell": 0.0,
                "buy_sizes": [],
                "sell_sizes": [],
                "bid_sz_end": snap["bid_sz"],
                "ask_sz_end": snap["ask_sz"],
                "best_bid_end": snap["best_bid"],
                "best_ask_end": snap["best_ask"],
                "spread_end": snap["spread"],
                "imbalance_end": snap["imbalance"],
                "micro_end": snap["micro_price"],
                "micro_dev_end": snap["micro_dev"],
                "bid_depth_end": snap["bid_depth"],
                "ask_depth_end": snap["ask_depth"],
                "ask_cancel": 0.0,
                "ask_refill": 0.0,
                "bid_cancel": 0.0,
                "bid_refill": 0.0,
                "exec_raw": 0,
                "exec_unique": 0,
                "exec_dup": 0,
                "buy_raw": 0.0,
                "sell_raw": 0.0,
            }
            if closed is not None:
                self.bars.append(closed)
        else:
            b = self.cur
            b["high"] = max(b["high"], mid)
            b["low"] = min(b["low"], mid)
            b["close"] = mid
        b = self.cur
        b["buy"] += float(snap["buy_vol_new"])
        b["sell"] += float(snap["sell_vol_new"])
        b["buy_sizes"].extend(snap["buy_sizes"])
        b["sell_sizes"].extend(snap["sell_sizes"])
        b["bid_sz_end"] = snap["bid_sz"]
        b["ask_sz_end"] = snap["ask_sz"]
        b["best_bid_end"] = snap["best_bid"]
        b["best_ask_end"] = snap["best_ask"]
        b["spread_end"] = snap["spread"]
        b["imbalance_end"] = snap["imbalance"]
        b["micro_end"] = snap["micro_price"]
        b["micro_dev_end"] = snap["micro_dev"]
        b["bid_depth_end"] = snap["bid_depth"]
        b["ask_depth_end"] = snap["ask_depth"]
        for k, src in (
            ("ask_cancel", "ask_cancel"),
            ("ask_refill", "ask_refill"),
            ("bid_cancel", "bid_cancel"),
            ("bid_refill", "bid_refill"),
        ):
            v = snap.get(src)
            if v is not None:
                b[k] = float(b.get(k) or 0) + float(v)
        integ = snap["integrity"]
        b["exec_raw"] += int(integ["exec_count_raw"])
        b["exec_unique"] += int(integ["exec_count_unique_new"])
        b["exec_dup"] += int(integ["duplicate_exec_count"])
        b["buy_raw"] += float(integ["buy_volume_raw_poll"])
        b["sell_raw"] += float(integ["sell_volume_raw_poll"])
        return closed

    def _win(self, field: str, n: int) -> float:
        if not self.bars:
            return 0.0
        rows = list(self.bars)[-n:]
        return float(sum(float(r.get(field) or 0) for r in rows))

    def _past_mid(self, n_bars: int) -> Optional[float]:
        if len(self.bars) < n_bars:
            return None
        return float(self.bars[-n_bars]["close"])

    def _classify(self, flow_delta60: float, mid_ret60: Optional[float], accel: float) -> str:
        c = self.cfg.clf
        confirmed = float(c.get("confirmed_mid_bp", 0.5))
        flat = float(c.get("no_response_abs_bp", 0.5))
        abs_flow = float(c.get("absorbed_flow_delta_min", 0.05))
        abs_mid = float(c.get("absorbed_mid_bp", -0.5))
        exh = float(c.get("exhausting_accel_max", 0.0))
        strong = float(c.get("strong_flow_delta_min", 0.05))
        if flow_delta60 > 0 and accel <= exh and flow_delta60 >= strong * 0.5:
            # exhausting can co-exist; prefer it when accel clearly dying
            if accel < exh and flow_delta60 > 0:
                base_exh = True
            else:
                base_exh = False
        else:
            base_exh = False
        if mid_ret60 is None:
            return "FLOW_EXHAUSTING" if base_exh else "UNKNOWN"
        if flow_delta60 >= abs_flow and mid_ret60 <= abs_mid:
            return "FLOW_ABSORBED"
        if flow_delta60 > 0 and mid_ret60 >= confirmed:
            return "FLOW_CONFIRMED"
        if flow_delta60 > 0 and abs(mid_ret60) < flat:
            return "FLOW_NO_RESPONSE"
        if base_exh:
            return "FLOW_EXHAUSTING"
        return "UNKNOWN"

    @staticmethod
    def _score_bucket(score: float) -> str:
        edges = [0.50, 0.55, 0.60, 0.65, 0.70, 0.80, 1.01]
        labels = ["0.50-0.55", "0.55-0.60", "0.60-0.65", "0.65-0.70", "0.70-0.80", "0.80+"]
        if score < 0.50:
            return "<0.50"
        for i in range(len(edges) - 1):
            if edges[i] <= score < edges[i + 1]:
                return labels[i]
        return "0.80+"

    def _size_stats(self, sizes: List[float]) -> Dict[str, Any]:
        if not sizes:
            return {
                "count": 0,
                "avg": None,
                "max": None,
                "large_count": 0,
            }
        large = sum(1 for s in sizes if s >= self.cfg.large)
        return {
            "count": len(sizes),
            "avg": round(sum(sizes) / len(sizes), 6),
            "max": round(max(sizes), 6),
            "large_count": large,
        }

    def on_bar_close(self, bar: Dict[str, Any]) -> None:
        # Feed strategy with unique incremental volumes (correct path)
        res = self.strat.on_tick(
            mid_price=float(bar["close"]),
            best_bid=float(bar["best_bid_end"] or 0),
            best_ask=float(bar["best_ask_end"] or 0),
            taker_vol_bid=float(bar["sell"]),
            taker_vol_ask=float(bar["buy"]),
            bid_depth_1=float(bar["bid_sz_end"] or 0),
            ask_depth_1=float(bar["ask_sz_end"] or 0),
            now=float(bar["start"]) + self.cfg.bar_sec - 0.001,
        )
        buy10 = float(bar["buy"])
        sell10 = float(bar["sell"])
        buy60 = self._win("buy", 6)
        sell60 = self._win("sell", 6)
        buy180 = self._win("buy", 18)
        sell180 = self._win("sell", 18)
        # include current closed bar already in self.bars
        d10 = buy10 - sell10
        d60 = buy60 - sell60
        d180 = buy180 - sell180
        accel_10_60 = d10 - d60 / 6.0
        accel_60_180 = (d60 / 6.0) - (d180 / 18.0)
        buy_accel = buy10 - buy60 / 6.0
        sell_accel = sell10 - sell60 / 6.0
        # persistence: consecutive bars with buy>sell
        persist = 0
        for r in reversed(list(self.bars)):
            if float(r.get("buy") or 0) > float(r.get("sell") or 0):
                persist += 1
            else:
                break

        mid = float(bar["close"])
        past = {
            "past_mid_return_10s_bp": _bp(mid, self._past_mid(1) or 0) if self._past_mid(1) else None,
            "past_mid_return_20s_bp": _bp(mid, self._past_mid(2) or 0) if self._past_mid(2) else None,
            "past_mid_return_60s_bp": _bp(mid, self._past_mid(6) or 0) if self._past_mid(6) else None,
            "past_mid_return_180s_bp": _bp(mid, self._past_mid(18) or 0) if self._past_mid(18) else None,
        }
        # mid_return_* here are past features at observation time; futures filled later
        classification = self._classify(d60, past["past_mid_return_60s_bp"], accel_10_60)
        ask_score = float(getattr(self.strat, "score", 0.0) or 0.0)
        p2 = float(getattr(self.strat, "p2", 0.0) or 0.0)
        # Prefer scores from action payload when present
        action = (res or {}).get("action", "hold")
        reason = (res or {}).get("reason", "")
        if "ask" in (res or {}):
            ask_score = float(res["ask"])
        if "score" in (res or {}):
            ask_score = float(res["score"])
        if "p2" in (res or {}):
            p2 = float(res["p2"])
        # Recompute ask/bid for logging even on hold via strategy internals when possible
        try:
            sc = self.strat._scores_at(len(self.strat.bars) - 1) if self.strat.bars else None
            if sc:
                ask_score = float(sc["ask"])
                bid_score = float(sc["bid"])
            else:
                bid_score = 0.0
        except Exception:
            bid_score = 0.0

        threshold_pass = bool(ask_score >= THR and ask_score > bid_score and (p2 >= P2_MIN or ask_score >= THR))
        # Align with strategy: p2 gate uses calibrated p2; if iso not fit, p2==ask
        if action == "buy":
            threshold_pass = True
            ask_score = float((res or {}).get("score") or ask_score)
            p2 = float((res or {}).get("p2") or p2)

        obs_id = f"obs_{bar['start_ms']}_{uuid.uuid4().hex[:8]}"
        self.obs_n += 1
        buy_stats = self._size_stats(list(bar.get("buy_sizes") or []))
        sell_stats = self._size_stats(list(bar.get("sell_sizes") or []))
        obs = {
            "observation_id": obs_id,
            "timestamp": _jst(),
            "bar_start_ms": bar["start_ms"],
            "symbol": self.cfg.symbol,
            "mode": "SHADOW_ONLY",
            "wire": "NO",
            "mid": mid,
            "best_bid": bar["best_bid_end"],
            "best_ask": bar["best_ask_end"],
            "spread": bar["spread_end"],
            "best_bid_size": bar["bid_sz_end"],
            "best_ask_size": bar["ask_sz_end"],
            "buy10": buy10,
            "sell10": sell10,
            "flow_delta10": d10,
            "buy60": buy60,
            "sell60": sell60,
            "flow_delta60": d60,
            "buy180": buy180,
            "sell180": sell180,
            "flow_delta180": d180,
            "flow_ratio10": _ratio(buy10, sell10),
            "flow_ratio60": _ratio(buy60, sell60),
            "flow_ratio180": _ratio(buy180, sell180),
            "normalized_flow10": _ndelta(buy10, sell10),
            "normalized_flow60": _ndelta(buy60, sell60),
            "normalized_flow180": _ndelta(buy180, sell180),
            "flow_acceleration_10_60": accel_10_60,
            "flow_acceleration_60_180": accel_60_180,
            "buy_acceleration": buy_accel,
            "sell_acceleration": sell_accel,
            "flow_persistence": persist,
            "large_buy_count": buy_stats["large_count"],
            "large_sell_count": sell_stats["large_count"],
            "avg_buy_size": buy_stats["avg"],
            "avg_sell_size": sell_stats["avg"],
            "max_buy_size": buy_stats["max"],
            "max_sell_size": sell_stats["max"],
            "raw_ask_score": ask_score,
            "raw_bid_score": bid_score,
            "p2": p2,
            "tf2b_signal": action,
            "tf2b_reason": reason,
            "threshold_pass": threshold_pass,
            "threshold_observed": THR,
            "classification": classification,
            "classification_note": "thresholds research-configurable; not optimized",
            "bid_depth": bar["bid_depth_end"],
            "ask_depth": bar["ask_depth_end"],
            "imbalance": bar["imbalance_end"],
            "micro_price": bar["micro_end"],
            "micro_dev": bar["micro_dev_end"],
            "ask_refill": bar.get("ask_refill"),
            "bid_refill": bar.get("bid_refill"),
            "ask_cancel": bar.get("ask_cancel"),
            "bid_cancel": bar.get("bid_cancel"),
            "exec_count_raw": bar.get("exec_raw"),
            "exec_count_unique": bar.get("exec_unique"),
            "duplicate_exec_count": bar.get("exec_dup"),
            "buy_volume_raw": bar.get("buy_raw"),
            "buy_volume_unique": buy10,
            "sell_volume_raw": bar.get("sell_raw"),
            "sell_volume_unique": sell10,
            "estimated_cost_bp": self.cfg.cost_bp,
            "cost_note": self.cfg.cost_note,
            **past,
            # future_* filled asynchronously
            "future_pending": True,
        }
        self.writer.put("observations", obs)
        self.pending_futures.append(
            {
                "observation_id": obs_id,
                "bar_start_ms": bar["start_ms"],
                "entry_mid": mid,
                "ask_score": ask_score,
                "threshold_pass": threshold_pass,
                "classification": classification,
                "needed": {h: None for h in self.cfg.horizons},
                "mfe": 0.0,
                "mae": 0.0,
            }
        )
        # ENTRY v2 locked candidates (A2 priority / C3 / B1 control) — no LIVE / no Baseline mutate
        if getattr(self, "entry_v2", None) is not None:
            try:
                for fire in self.entry_v2.on_observation(obs):
                    self.writer.put("entry_v2_fires", fire)
                for outcome in self.entry_v2.resolve_with_mid(mid, int(bar["start_ms"])):
                    self.writer.put("entry_v2_outcomes", outcome)
            except Exception:
                self.log("entry_v2 error:\n" + traceback.format_exc())

        # Absorption / success watches (observation-time provisional using past response)
        if classification == "FLOW_ABSORBED":
            self.absorb_n += 1
            ev = {
                "ts_jst": _jst(),
                "type": "ABSORPTION_CANDIDATE",
                "observation_id": obs_id,
                "mid": mid,
                "flow_delta60": d60,
                "past_mid_return_60s_bp": past["past_mid_return_60s_bp"],
                "ask_score": ask_score,
            }
            self.writer.put("events", ev)
            self.log(
                f"[SHADOW ABSORPTION] mid={mid:,.0f} flow60={d60:+.4f} "
                f"past60={past['past_mid_return_60s_bp']} score={ask_score:.3f}"
            )

        # Candidate + virtual entry
        if action == "buy" and self.open_trade is None:
            self._open_candidate(obs, bar, res)

        # Virtual exit
        if action == "exit" and self.open_trade is not None:
            self._close_virtual(bar, res)

        # Update open trade MFE/MAE
        if self.open_trade is not None:
            entry = float(self.open_trade["entry_mid"])
            hi = float(bar["high"])
            lo = float(bar["low"])
            mfe = max(0.0, (hi / entry - 1.0) * 1e4) if entry > 0 else 0.0
            mae = min(0.0, (lo / entry - 1.0) * 1e4) if entry > 0 else 0.0
            if mfe > self.open_trade["mfe_bp"]:
                self.open_trade["mfe_bp"] = mfe
                self.open_trade["time_to_mfe"] = time.time() - self.open_trade["entry_ts"]
            if mae < self.open_trade["mae_bp"]:
                self.open_trade["mae_bp"] = mae
                self.open_trade["time_to_mae"] = time.time() - self.open_trade["entry_ts"]

        self._attach_futures(mid, bar)
        if action == "buy":
            self.log(
                f"[TF2B SHADOW] BUY candidate score={ask_score:.3f} p2={p2:.3f} "
                f"flow60={d60:+.4f} flow180={d180:+.4f} mid_response={past['past_mid_return_60s_bp']} "
                f"classification={classification}"
            )

    def _open_candidate(self, obs: Dict[str, Any], bar: Dict[str, Any], res: Dict[str, Any]) -> None:
        self.cand_n += 1
        cand_id = f"cand_{bar['start_ms']}_{uuid.uuid4().hex[:8]}"
        mid = float(obs["mid"])
        fill = float((res or {}).get("entry_price") or mid)
        self.strat.record_trade("buy", fill, 0.0, mid_price=mid)
        cand = {
            "candidate_id": cand_id,
            "observation_id": obs["observation_id"],
            "timestamp": _jst(),
            "mid": mid,
            "ask_score": obs["raw_ask_score"],
            "p2": obs["p2"],
            "flow10": obs["flow_delta10"],
            "flow60": obs["flow_delta60"],
            "flow180": obs["flow_delta180"],
            "flow_acceleration": obs["flow_acceleration_10_60"],
            "price_response_past60_bp": obs.get("past_mid_return_60s_bp"),
            "spread": obs["spread"],
            "imbalance": obs["imbalance"],
            "micro_dev": obs["micro_dev"],
            "classification": obs["classification"],
            "wire": "NO",
        }
        self.writer.put("candidates", cand)
        trade_id = f"vt_{bar['start_ms']}_{uuid.uuid4().hex[:8]}"
        self.open_trade = {
            "virtual_trade_id": trade_id,
            "candidate_id": cand_id,
            "entry_timestamp": _jst(),
            "entry_ts": time.time(),
            "entry_mid": fill,
            "entry_score": obs["raw_ask_score"],
            "entry_p2": obs["p2"],
            "entry_flow10": obs["flow_delta10"],
            "entry_flow60": obs["flow_delta60"],
            "entry_flow180": obs["flow_delta180"],
            "entry_price_response": obs.get("past_mid_return_60s_bp"),
            "entry_classification": obs["classification"],
            "mfe_bp": 0.0,
            "mae_bp": 0.0,
            "time_to_mfe": None,
            "time_to_mae": None,
        }
        self.writer.put("virtual_trades", {**self.open_trade, "event": "entry", "wire": "NO"})
        # Track futures for this candidate too
        self.pending_futures.append(
            {
                "observation_id": cand_id,
                "kind": "candidate",
                "bar_start_ms": bar["start_ms"],
                "entry_mid": mid,
                "ask_score": obs["raw_ask_score"],
                "threshold_pass": True,
                "classification": obs["classification"],
                "needed": {h: None for h in self.cfg.horizons},
                "mfe": 0.0,
                "mae": 0.0,
            }
        )

    def _failure_class(self, mfe: float, gross: float) -> str:
        f = self.cfg.fail
        entry_max = float(f.get("entry_failure_mfe_max_bp", 1.0))
        exit_min = float(f.get("exit_failure_mfe_min_bp", 5.0))
        if gross > 0.05:
            return "GOOD_ENTRY_GOOD_EXIT"
        if gross < -0.05:
            if mfe < entry_max:
                return "ENTRY_FAILURE"
            if mfe >= exit_min:
                return "EXIT_FAILURE"
            return "ENTRY_FAILURE"
        return "UNKNOWN"

    def _close_virtual(self, bar: Dict[str, Any], res: Dict[str, Any]) -> None:
        assert self.open_trade is not None
        exit_mid = float(bar["close"])
        entry = float(self.open_trade["entry_mid"])
        pnl_jpy = float((res or {}).get("pnl") or ((exit_mid - entry) * 0.001))
        gross_bp = _bp(exit_mid, entry) or 0.0
        net_bp = gross_bp - COST_BP
        mfe = float(self.open_trade["mfe_bp"])
        mae = float(self.open_trade["mae_bp"])
        fail = self._failure_class(mfe, gross_bp)
        row = {
            **self.open_trade,
            "event": "exit",
            "exit_timestamp": _jst(),
            "exit_mid": exit_mid,
            "exit_reason": (res or {}).get("reason"),
            "virtual_pnl_jpy": round(pnl_jpy, 2),
            "virtual_gross_bp": round(gross_bp, 3),
            "virtual_net_bp": round(net_bp, 3),
            "MFE_bp": round(mfe, 3),
            "MAE_bp": round(mae, 3),
            "time_to_MFE": self.open_trade.get("time_to_mfe"),
            "time_to_MAE": self.open_trade.get("time_to_mae"),
            "failure_class": fail,
            "wire": "NO",
        }
        self.strat.record_trade("exit", exit_mid, pnl_jpy, mid_price=exit_mid)
        self.writer.put("virtual_trades", row)
        self.closed_trades.append(row)
        self.open_trade = None

    def _attach_futures(self, mid_now: float, bar: Dict[str, Any]) -> None:
        now_ms = int(bar["start_ms"]) + int(self.cfg.bar_sec * 1000)
        still: List[Dict[str, Any]] = []
        for item in self.pending_futures:
            age_ms = now_ms - int(item["bar_start_ms"])
            entry = float(item["entry_mid"])
            # path extrema
            hi = float(bar["high"])
            lo = float(bar["low"])
            if entry > 0:
                item["mfe"] = max(float(item["mfe"]), (hi / entry - 1.0) * 1e4)
                item["mae"] = min(float(item["mae"]), (lo / entry - 1.0) * 1e4)
            done = True
            for h, filled in list(item["needed"].items()):
                if filled is not None:
                    continue
                if age_ms + 1 >= int(h) * 1000:
                    ret = _bp(mid_now, entry)
                    cost = self.cfg.cost_bp
                    label = "DOWN"
                    if ret is not None and ret > 0:
                        label = "UP_AFTER_COST" if ret > cost else "UP_RAW"
                    item["needed"][h] = {
                        "future_mid": mid_now,
                        "future_return_bp": ret,
                        "label": label,
                    }
                else:
                    done = False
            if done:
                # write outcome row
                futures = {f"h{h}": item["needed"][h] for h in self.cfg.horizons}
                outcome = {
                    "observation_id": item["observation_id"],
                    "kind": item.get("kind", "observation"),
                    "timestamp": _jst(),
                    "entry_mid": entry,
                    "ask_score": item.get("ask_score"),
                    "threshold_pass": item.get("threshold_pass"),
                    "classification": item.get("classification"),
                    "max_favorable_mid_bp": item["mfe"],
                    "max_adverse_mid_bp": item["mae"],
                    "estimated_cost_bp": self.cfg.cost_bp,
                    "cost_note": self.cfg.cost_note,
                    "futures": futures,
                }
                # flatten common horizons
                for h in (30, 60, 180):
                    cell = item["needed"].get(h) or {}
                    outcome[f"future_{h}s_return_bp"] = cell.get("future_return_bp")
                    outcome[f"future_{h}s_label"] = cell.get("label")
                self.writer.put("outcomes", outcome)
                # score calibration monitor
                if item.get("threshold_pass") or (item.get("ask_score") or 0) >= 0.5:
                    bucket = self._score_bucket(float(item.get("ask_score") or 0))
                    st = self.score_bucket_stats.setdefault(bucket, Counter())
                    st["n"] += 1
                    cell60 = item["needed"].get(60) or {}
                    ret60 = cell60.get("future_return_bp")
                    if ret60 is not None:
                        if ret60 > 0:
                            st["up_raw"] += 1
                        if ret60 > self.cfg.cost_bp:
                            st["up_after_cost"] += 1
                        st["sum_ret60"] += ret60
                    st["sum_mfe"] += float(item["mfe"])
                    st["sum_mae"] += float(item["mae"])
                    # success watch: threshold pass + up after cost at 60s
                    if item.get("threshold_pass") and cell60.get("label") == "UP_AFTER_COST":
                        self.success_n += 1
                        self.writer.put(
                            "events",
                            {
                                "ts_jst": _jst(),
                                "type": "SUCCESS_CANDIDATE",
                                "observation_id": item["observation_id"],
                                "ask_score": item.get("ask_score"),
                                "future_60s_return_bp": ret60,
                            },
                        )
            else:
                still.append(item)
        self.pending_futures = still[-5000:]

    def write_summary(self) -> None:
        wins = [t for t in self.closed_trades if float(t.get("virtual_gross_bp") or 0) > 0.05]
        losses = [t for t in self.closed_trades if float(t.get("virtual_gross_bp") or 0) < -0.05]
        gp = sum(float(t.get("virtual_gross_bp") or 0) for t in wins)
        gl = abs(sum(float(t.get("virtual_gross_bp") or 0) for t in losses))
        buckets = {}
        for b, st in self.score_bucket_stats.items():
            n = int(st.get("n") or 0) or 1
            buckets[b] = {
                "observations": int(st.get("n") or 0),
                "up_raw_rate": round(st.get("up_raw", 0) / n, 4),
                "up_after_cost_rate": round(st.get("up_after_cost", 0) / n, 4),
                "avg_future_return_60s": round(st.get("sum_ret60", 0.0) / n, 4),
                "avg_mfe": round(st.get("sum_mfe", 0.0) / n, 4),
                "avg_mae": round(st.get("sum_mae", 0.0) / n, 4),
            }
        # LIVE side-by-side (read-only)
        live_cmp = self._live_compare_readonly()
        entry_v2_counts = getattr(getattr(self, "entry_v2", None), "counts", None)
        summary = {
            "ts_jst": _jst(),
            "mode": "SHADOW_ONLY",
            "wire": "NO",
            "entry_v2_lock": entry_v2_counts,
            "elapsed_sec": round(time.time() - self.start_ts, 1),
            "observations": self.obs_n,
            "candidates": self.cand_n,
            "absorption_events": self.absorb_n,
            "success_events": self.success_n,
            "virtual_trades": len(self.closed_trades),
            "virtual_open": self.open_trade is not None,
            "win": len(wins),
            "loss": len(losses),
            "win_rate": round(len(wins) / max(1, len(wins) + len(losses)), 4),
            "mean_gross_bp": round(
                sum(float(t.get("virtual_gross_bp") or 0) for t in self.closed_trades)
                / max(1, len(self.closed_trades)),
                4,
            ),
            "profit_factor": round(gp / gl, 4) if gl > 0 else None,
            "avg_mfe": round(
                sum(float(t.get("MFE_bp") or 0) for t in self.closed_trades)
                / max(1, len(self.closed_trades)),
                4,
            ),
            "avg_mae": round(
                sum(float(t.get("MAE_bp") or 0) for t in self.closed_trades)
                / max(1, len(self.closed_trades)),
                4,
            ),
            "failure_classes": dict(Counter(t.get("failure_class") for t in self.closed_trades)),
            "score_buckets": buckets,
            "exec_integrity": {
                "unique_total": self.execs.unique_total,
                "duplicate_total": self.execs.duplicate_total,
                "alerts": self.execs.alerts,
                "buy_unique": round(self.execs.buy_unique, 4),
                "sell_unique": round(self.execs.sell_unique, 4),
            },
            "writer": {"written": self.writer.written, "dropped": self.writer.dropped},
            "poll_latency_ms_mean": round(
                sum(self.poll_lat_ms) / max(1, len(self.poll_lat_ms)), 2
            ),
            "live_compare_readonly": live_cmp,
            "threshold_observed_not_changed": THR,
            "notes": [
                "past mid returns are features only",
                "no order API calls",
                "LIVE untouched",
            ],
        }
        path = Path(self.cfg.out_dir) / "summary_latest.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = str(path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        self.writer.put("summaries", summary)

    def _live_compare_readonly(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"live_active": False, "dryrun_tf2bp": None}
        hb = Path(BASE_DIR) / "data" / "tf2bp_live_heartbeat.json"
        stop = Path(BASE_DIR) / "data" / "TF2BP_LIVE_STOP.flag"
        out["live_stop_flag"] = stop.exists()
        if hb.exists():
            try:
                out["live_heartbeat"] = json.loads(hb.read_text())
                age = time.time() - float(out["live_heartbeat"].get("timestamp") or 0)
                out["live_active"] = age < 120 and not stop.exists()
            except Exception:
                pass
        st = Path(BASE_DIR) / "data" / "dryrun_umm_tf2bp_state.json"
        if st.exists():
            try:
                d = json.loads(st.read_text())
                tf = d.get("tf2bp") or {}
                out["dryrun_tf2bp"] = {
                    "total_trades": tf.get("total_trades"),
                    "total_pnl_bp": tf.get("total_pnl_bp"),
                    "position": tf.get("position"),
                    "stats_1h": tf.get("stats_1h"),
                }
            except Exception:
                pass
        return out

    def run(self) -> None:
        os.makedirs(os.path.dirname(self.cfg.log_path), exist_ok=True)
        os.makedirs(self.cfg.out_dir, exist_ok=True)
        self._write_pidfile()
        self.log("=" * 70)
        self.log("TF2BP SHADOW RESEARCH start · WIRE=NO · no orders · LIVE untouched")
        self.log(
            f"pid={os.getpid()} pidfile={PID_PATH} log={self.cfg.log_path}"
        )
        self.log(
            f"out={self.cfg.out_dir} thr_observed={THR} cost_est={self.cfg.cost_bp}bp "
            f"feed={self.cfg.feed_mode} poll={self.cfg.poll}s rest_min={self.cfg.rest_min_interval}s"
        )
        self.log("=" * 70)
        if self.ws is not None:
            self.ws.start()
            # wait briefly for first snapshot before any REST
            deadline = time.time() + 8.0
            while self.running and time.time() < deadline and not self.ws.healthy(self.cfg.ws_stale_sec):
                time.sleep(0.2)
            self.log(
                f"ws bootstrap connected={self.ws.connected} healthy={self.ws.healthy(self.cfg.ws_stale_sec)} "
                f"msgs={self.ws.message_count} err={self.ws.last_error!r}"
            )
        last_summary = 0.0
        last_feed_log = 0.0
        while self.running:
            snap = self.poll_market()
            if snap and snap.get("mid"):
                # Read-path trace only. Does not change the book, the bar, or the decision.
                meta = getattr(self, "_read_meta", None) or {}
                board_updates = meta.get("board_updates")
                prev_updates = getattr(self, "_prev_board_updates", None)
                updates_since = None
                if board_updates is not None and prev_updates is not None:
                    updates_since = int(board_updates) - int(prev_updates)
                if board_updates is not None:
                    self._prev_board_updates = int(board_updates)
                self.writer.put(
                    "book_reads",
                    {
                        "read_wall_ms": int(float(meta.get("read_wall") or snap["ts"]) * 1000),
                        "board_ts_ms": int(float(meta["board_ts"]) * 1000) if meta.get("board_ts") else None,
                        "board_age_ms": meta.get("board_age_ms"),
                        "board_updates": board_updates,
                        "board_updates_since_last_read": updates_since,
                        "ws_message_count": meta.get("message_count"),
                        "ws_connected": meta.get("connected"),
                        "best_bid": snap["best_bid"],
                        "best_ask": snap["best_ask"],
                        "mid": snap["mid"],
                        "bid_sz": snap["bid_sz"],
                        "ask_sz": snap["ask_sz"],
                        "source": self.feed_source,
                        "poll_sleep_sec": max(0.2, min(self.cfg.poll, 1.0)) if self.feed_source == "websocket" else max(self.cfg.poll, self.cfg.rest_min_interval),
                    },
                )
                closed = self._roll_bar(snap)
                if closed is not None:
                    try:
                        self.on_bar_close(closed)
                    except Exception:
                        self.log("on_bar_close error:\n" + traceback.format_exc())
            now = time.time()
            if now - last_summary >= 300.0:
                try:
                    self.write_summary()
                except Exception:
                    self.log("summary error:\n" + traceback.format_exc())
                last_summary = now
            if now - last_feed_log >= 60.0:
                self.log(
                    f"feed_stats source={self.feed_source} ws_ok={self._ws_ok} "
                    f"rest_ok={self._rest_ok} rest_fail={self._rest_fail}"
                )
                last_feed_log = now
            # Shared Feeder / WS path: Consumer ~1s Legacy cadence. STALE: keep probing Feeder.
            # REST (legacy only): honor poll.
            if self.feed_source in ("websocket", "websocket_standby", "shared_feeder", "stale"):
                time.sleep(max(0.2, min(self.cfg.poll, 1.0)))
            else:
                time.sleep(max(self.cfg.poll, self.cfg.rest_min_interval))
        # final
        if self.ws is not None:
            self.ws.stop()
        try:
            self.write_summary()
        except Exception:
            pass
        self.writer.stop()
        self.log("TF2BP SHADOW RESEARCH stopped cleanly")


def main() -> int:
    ap = argparse.ArgumentParser(description="TF2BP Shadow Research (no orders)")
    ap.add_argument("--config", default=CFG_DEFAULT)
    args = ap.parse_args()
    # Safety: refuse if someone tries to enable real trading via env for this process
    if os.environ.get("ENABLE_REAL_TRADING", "").lower() == "true":
        # Do not mutate parent env permanently for other processes; only clear locally
        os.environ["ENABLE_REAL_TRADING"] = "false"
    cfg = ShadowConfig(args.config)
    eng = Tf2bpShadowResearch(cfg)
    eng.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
