"""
D4 SHADOW Dual View — Feeder IPC reader.

D4-A: OBSERVE compare (legacy WS touch vs Feeder touch)
D4-B: FORM Dual View from Feeder latest-state on the Consumer side
  - Legacy View: 1s cadence (Consumer responsibility — Feeder stays event/latest)
  - Latest View: current Feeder snapshot
Never feeds strategy decisions. Never opens bitFlyer sockets.
Never 1s-throttles the Shared Feeder process.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
DEFAULT_LATEST = AG / "data" / "market_feeder" / "latest.json"
DEFAULT_HEALTH = AG / "data" / "market_feeder" / "health.json"
DEFAULT_EXECS = AG / "data" / "market_feeder" / "executions.jsonl"


class FeederDualViewObserve:
    """Sample Feeder IPC for Dual View. No trading path."""

    def __init__(
        self,
        latest_path: Path = DEFAULT_LATEST,
        health_path: Path = DEFAULT_HEALTH,
        max_stale_ms: float = 5000.0,
        legacy_interval_sec: float = 1.0,
    ):
        self.latest_path = Path(latest_path)
        self.health_path = Path(health_path)
        self.max_stale_ms = float(max_stale_ms)
        self.legacy_interval_sec = float(legacy_interval_sec)
        self.samples = 0
        self.stale_hits = 0
        self.empty = 0
        self.last_board_wall_ms = 0
        self.last_error = ""
        self._legacy_view: Optional[Dict[str, Any]] = None
        self._latest_view: Optional[Dict[str, Any]] = None
        self._last_legacy_mono = 0.0
        self.legacy_emits = 0
        self.latest_emits = 0

    def _read_latest(self, require_new_board: bool) -> Optional[Dict[str, Any]]:
        try:
            latest = json.loads(self.latest_path.read_text(encoding="utf-8"))
        except Exception as ex:
            self.empty += 1
            self.last_error = f"latest: {ex}"
            return None
        if not isinstance(latest, dict):
            self.empty += 1
            return None
        if latest.get("stale") or latest.get("awaiting_snapshot") or latest.get("rest"):
            self.stale_hits += 1
            self.last_error = "feeder stale/rest"
            return None
        board_wall = int(latest.get("board_wall_ms") or 0)
        if board_wall <= 0:
            self.empty += 1
            return None
        age = int(time.time() * 1000) - board_wall
        if age > self.max_stale_ms:
            self.stale_hits += 1
            self.last_error = f"age {age}ms"
            return None
        if require_new_board and board_wall == self.last_board_wall_ms:
            return None
        if board_wall != self.last_board_wall_ms:
            self.last_board_wall_ms = board_wall
            self.samples += 1
        self.last_error = ""
        return {
            "source": "shared_feeder",
            "board_wall_ms": board_wall,
            "wall_ms": int(latest.get("wall_ms") or 0),
            "best_bid": float(latest.get("best_bid") or 0.0),
            "best_ask": float(latest.get("best_ask") or 0.0),
            "mid": float(latest.get("mid") or 0.0),
            "board_age_ms": age,
            "rest": bool(latest.get("rest")),
            "bid_levels": latest.get("bid_levels"),
            "ask_levels": latest.get("ask_levels"),
        }

    def poll(self) -> Optional[Dict[str, Any]]:
        """D4-A: new Feeder board only (for compare logs)."""
        return self._read_latest(require_new_board=True)

    def form_views(self) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """D4-B: Consumer-side Dual View from Feeder.

        Returns (legacy_view_or_None_if_not_due, latest_view, record_for_log).
        Feeder process is never paced — only this Consumer samples Legacy at 1s.
        """
        cur = self._read_latest(require_new_board=False)
        if cur is None:
            return None, self._latest_view, None
        self._latest_view = {
            "view": "latest",
            "cadence": "event_current",
            **cur,
        }
        self.latest_emits += 1
        now = time.monotonic()
        legacy_out = None
        if (now - self._last_legacy_mono) >= self.legacy_interval_sec:
            self._last_legacy_mono = now
            self._legacy_view = {
                "view": "legacy",
                "cadence": "1s_consumer",
                **cur,
            }
            self.legacy_emits += 1
            legacy_out = self._legacy_view
        record = {
            "legacy_view": self._legacy_view,
            "latest_view": self._latest_view,
            "legacy_emitted": legacy_out is not None,
            "primary_decisions": "shadow_ws_legacy",  # D4-B: WS still primary
        }
        return legacy_out, self._latest_view, record

    def compare_touch(
        self,
        legacy_bid: float,
        legacy_ask: float,
        feeder: Dict[str, Any],
        eps: float = 0.1,
    ) -> Dict[str, Any]:
        f_bid = float(feeder.get("best_bid") or 0.0)
        f_ask = float(feeder.get("best_ask") or 0.0)
        exact = abs(legacy_bid - f_bid) <= eps and abs(legacy_ask - f_ask) <= eps
        return {
            "exact_touch": exact,
            "legacy_bid": legacy_bid,
            "legacy_ask": legacy_ask,
            "feeder_bid": f_bid,
            "feeder_ask": f_ask,
            "feeder_board_wall_ms": feeder.get("board_wall_ms"),
            "feeder_board_age_ms": feeder.get("board_age_ms"),
        }


class FeederShadowPrimary:
    """D4-C: SHADOW primary board+execs from Shared Feeder IPC.

    Consumer-side Legacy cadence is the SHADOW poll loop (~1s).
    Feeder process is never 1s-throttled. No bitFlyer sockets here.
    """

    def __init__(
        self,
        latest_path: Path = DEFAULT_LATEST,
        exec_path: Path = DEFAULT_EXECS,
        max_stale_ms: float = 5000.0,
    ):
        self.latest_path = Path(latest_path)
        self.exec_path = Path(exec_path)
        self.max_stale_ms = float(max_stale_ms)
        self.last_error = ""
        self._exec_offset = 0
        self._last_board_wall_ms = 0
        self._board_updates = 0
        if self.exec_path.exists():
            self._exec_offset = self.exec_path.stat().st_size

    def snapshot(self) -> Optional[Tuple[Dict[str, Any], list, Dict[str, Any]]]:
        """Return (board, exec_rows, meta) or None if Feeder unusable."""
        try:
            latest = json.loads(self.latest_path.read_text(encoding="utf-8"))
        except Exception as ex:
            self.last_error = f"latest: {ex}"
            return None
        if not isinstance(latest, dict):
            self.last_error = "latest not object"
            return None
        if latest.get("stale") or latest.get("awaiting_snapshot") or latest.get("rest"):
            self.last_error = "feeder stale/rest"
            return None
        board_wall = int(latest.get("board_wall_ms") or 0)
        if board_wall <= 0:
            self.last_error = "no board_wall_ms"
            return None
        now_ms = int(time.time() * 1000)
        age = now_ms - board_wall
        if age > self.max_stale_ms:
            self.last_error = f"age {age}ms"
            return None
        bids = latest.get("bids") or []
        asks = latest.get("asks") or []
        if not bids and not asks:
            self.last_error = "empty book"
            return None
        if board_wall != self._last_board_wall_ms:
            self._last_board_wall_ms = board_wall
            self._board_updates += 1
        best_bid = float(bids[0][0] if isinstance(bids[0], (list, tuple)) else bids[0].get("price") or 0)
        best_ask = float(asks[0][0] if isinstance(asks[0], (list, tuple)) else asks[0].get("price") or 0)
        # Normalize levels to {price,size}
        def _lvl(x: Any) -> Optional[Dict[str, float]]:
            if isinstance(x, (list, tuple)) and len(x) >= 2:
                px, sz = float(x[0]), float(x[1])
            elif isinstance(x, dict):
                px, sz = float(x.get("price") or 0), float(x.get("size") or 0)
            else:
                return None
            if px <= 0 or sz <= 0:
                return None
            return {"price": px, "size": sz}

        nbids = [v for v in (_lvl(x) for x in bids) if v]
        nasks = [v for v in (_lvl(x) for x in asks) if v]
        if not nbids or not nasks:
            self.last_error = "no touch"
            return None
        mid = float(latest.get("mid") or 0.0) or (nbids[0]["price"] + nasks[0]["price"]) / 2.0
        board = {"mid_price": mid, "bids": nbids, "asks": nasks}
        exec_rows = self._drain_execs()
        read_wall = time.time()
        meta = {
            "read_wall": read_wall,
            "board_ts": board_wall / 1000.0,
            "board_age_ms": float(age),
            "board_updates": self._board_updates,
            "message_count": None,
            "connected": True,
            "primary": "shared_feeder",
            "view": "legacy_1s_consumer",
            "best_bid": best_bid,
            "best_ask": best_ask,
        }
        self.last_error = ""
        return board, exec_rows, meta

    def _drain_execs(self) -> list:
        rows: list = []
        if not self.exec_path.exists():
            return rows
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
                        if isinstance(row, dict):
                            rows.append(row)
        except Exception as ex:
            self.last_error = f"exec: {ex}"
        return rows
