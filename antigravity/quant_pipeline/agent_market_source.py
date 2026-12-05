"""
A1 — AgentMarketSource

Agents see market.xxx() only. No bitFlyer sockets, REST, or venue names in the
Agent-facing API. Reads Shared Feeder IPC (latest-state / health / executions).

Market Data Foundation remains FROZEN: this module never opens Public WS and
never falls back to bitFlyer.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
DEFAULT_LATEST = AG / "data" / "market_feeder" / "latest.json"
DEFAULT_HEALTH = AG / "data" / "market_feeder" / "health.json"
DEFAULT_EXECS = AG / "data" / "market_feeder" / "executions.jsonl"


def resolve_feeder_paths(
    latest_path: Optional[Path] = None,
    health_path: Optional[Path] = None,
    exec_path: Optional[Path] = None,
) -> Dict[str, Path]:
    """Resolve Feeder IPC paths for Azure or Local nodes.

    Local Track (Phase 3): point these at a mirrored/synced Feeder tree, e.g.
      AGENT_MARKET_ROOT=/mnt/agy-feeder
      # or explicit:
      AGENT_MARKET_LATEST=/mnt/agy-feeder/latest.json
      AGENT_MARKET_HEALTH=/mnt/agy-feeder/health.json
      AGENT_MARKET_EXECS=/mnt/agy-feeder/executions.jsonl

    Agents still call market.xxx() only — distribution is path/sync, not bitFlyer.
    """
    root_env = os.environ.get("AGENT_MARKET_ROOT", "").strip()
    root = Path(root_env) if root_env else (AG / "data" / "market_feeder")
    latest = Path(
        latest_path
        or os.environ.get("AGENT_MARKET_LATEST", "").strip()
        or (root / "latest.json")
    )
    health = Path(
        health_path
        or os.environ.get("AGENT_MARKET_HEALTH", "").strip()
        or (root / "health.json")
    )
    execs = Path(
        exec_path
        or os.environ.get("AGENT_MARKET_EXECS", "").strip()
        or (root / "executions.jsonl")
    )
    return {"latest": latest, "health": health, "execs": execs}


class AgentMarketSource:
    """Feeder IPC adapter for Agents.

    Surface:
      market.latest()
      market.legacy()
      market.executions()
      market.board_age()
      market.stale()
      market.health()
    """

    def __init__(
        self,
        latest_path: Optional[Path] = None,
        health_path: Optional[Path] = None,
        exec_path: Optional[Path] = None,
        max_stale_ms: float = 5000.0,
        legacy_interval_sec: float = 1.0,
    ):
        paths = resolve_feeder_paths(latest_path, health_path, exec_path)
        self.latest_path = paths["latest"]
        self.health_path = paths["health"]
        self.exec_path = paths["execs"]
        self.max_stale_ms = float(
            os.environ.get("AGENT_MARKET_MAX_STALE_MS", max_stale_ms)
        )
        self.legacy_interval_sec = float(legacy_interval_sec)
        self.last_error = ""
        self._legacy_view: Optional[Dict[str, Any]] = None
        self._last_legacy_mono = 0.0
        self._exec_offset = 0
        if self.exec_path.exists():
            self._exec_offset = self.exec_path.stat().st_size

    def _read_json(self, path: Path) -> Optional[Dict[str, Any]]:
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except Exception as ex:
            self.last_error = f"{path.name}: {ex}"
            return None
        if not isinstance(data, dict):
            self.last_error = f"{path.name}: not object"
            return None
        return data

    def _normalize_view(self, latest: Dict[str, Any], view: str) -> Optional[Dict[str, Any]]:
        board_wall = int(latest.get("board_wall_ms") or 0)
        if board_wall <= 0:
            self.last_error = "no board_wall_ms"
            return None
        now_ms = int(time.time() * 1000)
        age = now_ms - board_wall
        bid = float(latest.get("best_bid") or 0.0)
        ask = float(latest.get("best_ask") or 0.0)
        mid = float(latest.get("mid") or 0.0)
        if mid <= 0 and bid > 0 and ask > 0:
            mid = (bid + ask) / 2.0
        out = {
            "view": view,
            "source": "agent_market_source",
            "symbol": latest.get("symbol"),
            "wall_ms": int(latest.get("wall_ms") or now_ms),
            "board_wall_ms": board_wall,
            "board_age_ms": float(age),
            "best_bid": bid,
            "best_ask": ask,
            "mid": mid,
            "best_bid_size": float(latest.get("best_bid_size") or 0.0),
            "best_ask_size": float(latest.get("best_ask_size") or 0.0),
            "bid_levels": latest.get("bid_levels"),
            "ask_levels": latest.get("ask_levels"),
            "bids": latest.get("bids"),
            "asks": latest.get("asks"),
            "stale": bool(latest.get("stale")) or bool(latest.get("awaiting_snapshot")) or age > self.max_stale_ms,
        }
        self.last_error = ""
        return out

    def latest(self) -> Optional[Dict[str, Any]]:
        """Current Feeder latest-state. None if unreadable (caller treats as STALE)."""
        latest = self._read_json(self.latest_path)
        if latest is None:
            return None
        return self._normalize_view(latest, view="latest")

    def legacy(self, interval_sec: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Consumer-side Legacy window (default 1s). Feeder itself is never throttled."""
        interval = self.legacy_interval_sec if interval_sec is None else float(interval_sec)
        cur = self.latest()
        if cur is None:
            return self._legacy_view
        now = time.monotonic()
        if (now - self._last_legacy_mono) >= interval or self._legacy_view is None:
            self._last_legacy_mono = now
            self._legacy_view = {**cur, "view": "legacy", "cadence_sec": interval}
        return self._legacy_view

    def executions(self, *, drain: bool = True, max_rows: int = 500) -> List[Dict[str, Any]]:
        """New execution rows since last drain (or peek last batch if drain=False)."""
        rows: List[Dict[str, Any]] = []
        if not self.exec_path.exists():
            return rows
        try:
            size = self.exec_path.stat().st_size
            if drain:
                if size < self._exec_offset:
                    self._exec_offset = 0
                start = self._exec_offset
            else:
                # peek: last ~64KB
                start = max(0, size - 65536)
            with self.exec_path.open("r", encoding="utf-8") as handle:
                handle.seek(start)
                if not drain and start > 0:
                    handle.readline()  # drop partial
                while True:
                    line = handle.readline()
                    if not line:
                        break
                    if drain:
                        self._exec_offset = handle.tell()
                    try:
                        item = json.loads(line)
                    except Exception:
                        continue
                    for row in item.get("rows") or []:
                        if isinstance(row, dict):
                            rows.append(row)
                            if len(rows) >= max_rows:
                                return rows
        except Exception as ex:
            self.last_error = f"executions: {ex}"
        return rows

    def board_age(self) -> Optional[float]:
        """Board age in ms from Feeder board_wall_ms. None if unavailable."""
        view = self.latest()
        if view is None:
            return None
        return float(view.get("board_age_ms"))

    def stale(self) -> bool:
        """True when Feeder is unusable for Agent decisions (suppress)."""
        h = self._read_json(self.health_path)
        if h is not None:
            if h.get("stale") or h.get("awaiting_snapshot") or not h.get("connected", True):
                return True
            age = h.get("board_age_ms")
            if age is not None and float(age) > self.max_stale_ms:
                return True
        view = self.latest()
        if view is None:
            return True
        return bool(view.get("stale"))

    def health(self) -> Dict[str, Any]:
        """Feeder health summary for Agents (no venue internals required)."""
        h = self._read_json(self.health_path) or {}
        view = self.latest()
        metrics = h.get("metrics") or {}
        return {
            "source": "agent_market_source",
            "connected": bool(h.get("connected")) if h else False,
            "running": bool(h.get("running")) if h else False,
            "stale": self.stale(),
            "symbol": h.get("symbol") or (view or {}).get("symbol"),
            "board_age_ms": (view or {}).get("board_age_ms", h.get("board_age_ms")),
            "mid": (view or {}).get("mid"),
            "best_bid": (view or {}).get("best_bid"),
            "best_ask": (view or {}).get("best_ask"),
            "drops": int(metrics.get("drops") or 0),
            "reconnects": int(metrics.get("reconnects") or 0),
            "log_drops": int(metrics.get("log_drops") or 0) + int(metrics.get("exec_log_drops") or 0),
            "queue_wait_p99_us": ((metrics.get("queue_wait_us") or {}).get("p99")),
            "last_error": self.last_error,
            "policy": h.get("policy") or {"rest": False, "private_api": False},
        }


_DEFAULT: Optional[AgentMarketSource] = None


def get_default_market() -> AgentMarketSource:
    """Process-wide default. Respects AGENT_MARKET_* env (Local Track)."""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = AgentMarketSource()
    return _DEFAULT


def reset_default_market() -> None:
    """Test / Local relaunch helper — rebuilds default from current env."""
    global _DEFAULT
    _DEFAULT = None
