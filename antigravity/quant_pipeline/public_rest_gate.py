"""
bitFlyer Public REST budget (cross-process).

Dryrun prefers WebSocket; Shadow historically polled board+executions every 1s
and tripped HTTP 429. This gate serializes public REST across local processes
and applies exponential backoff on 429 / 503.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
STATE_PATH = BASE_DIR / "data" / "public_rest_gate.json"
LOCK_PATH = BASE_DIR / "data" / "public_rest_gate.lock"

# Defaults tuned for bitFlyer public API when WS is primary.
DEFAULT_MIN_INTERVAL_SEC = 1.25
DEFAULT_MAX_BACKOFF_SEC = 60.0


class PublicRestGate:
    def __init__(
        self,
        min_interval_sec: float = DEFAULT_MIN_INTERVAL_SEC,
        max_backoff_sec: float = DEFAULT_MAX_BACKOFF_SEC,
        user_agent: str = "antigravity-public-rest/1",
    ):
        self.min_interval_sec = float(min_interval_sec)
        self.max_backoff_sec = float(max_backoff_sec)
        self.user_agent = user_agent
        self._local = threading.Lock()
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)

    def _with_file_lock(self):
        import fcntl

        class _Lock:
            def __init__(self, path: Path):
                self.path = path
                self.fd = None

            def __enter__(self):
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.fd = open(self.path, "a+", encoding="utf-8")
                fcntl.flock(self.fd.fileno(), fcntl.LOCK_EX)
                return self.fd

            def __exit__(self, *exc):
                try:
                    fcntl.flock(self.fd.fileno(), fcntl.LOCK_UN)
                finally:
                    self.fd.close()

        return _Lock(LOCK_PATH)

    def _load(self, fd) -> dict:
        fd.seek(0)
        raw = fd.read().strip()
        if not raw:
            return {"last_ok_ts": 0.0, "backoff_until": 0.0, "backoff_sec": 0.0, "n_429": 0, "n_ok": 0}
        try:
            return json.loads(raw)
        except Exception:
            return {"last_ok_ts": 0.0, "backoff_until": 0.0, "backoff_sec": 0.0, "n_429": 0, "n_ok": 0}

    def _save(self, fd, st: dict) -> None:
        fd.seek(0)
        fd.truncate()
        fd.write(json.dumps(st))
        fd.flush()

    def wait_turn(self) -> None:
        """Block until this process may issue one public REST call."""
        while True:
            with self._local:
                with self._with_file_lock() as fd:
                    st = self._load(fd)
                    now = time.time()
                    wait = 0.0
                    if st.get("backoff_until", 0) > now:
                        wait = max(wait, float(st["backoff_until"]) - now)
                    gap = self.min_interval_sec - (now - float(st.get("last_ok_ts") or 0.0))
                    if gap > wait:
                        wait = gap
                    if wait <= 0:
                        # reserve slot immediately to serialize concurrent waiters
                        st["last_ok_ts"] = now
                        self._save(fd, st)
                        return
            time.sleep(min(wait, 1.0))

    def note_success(self) -> None:
        with self._local:
            with self._with_file_lock() as fd:
                st = self._load(fd)
                st["last_ok_ts"] = time.time()
                st["backoff_sec"] = 0.0
                st["backoff_until"] = 0.0
                st["n_ok"] = int(st.get("n_ok") or 0) + 1
                self._save(fd, st)

    def note_rate_limit(self) -> float:
        """Record 429/503; return backoff seconds applied."""
        with self._local:
            with self._with_file_lock() as fd:
                st = self._load(fd)
                prev = float(st.get("backoff_sec") or 0.0)
                nxt = 2.0 if prev <= 0 else min(self.max_backoff_sec, prev * 2.0)
                st["backoff_sec"] = nxt
                st["backoff_until"] = time.time() + nxt
                st["n_429"] = int(st.get("n_429") or 0) + 1
                self._save(fd, st)
                return nxt

    def fetch_json(self, url: str, timeout: float = 4.0) -> Any:
        self.wait_turn()
        req = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.note_success()
            return data
        except urllib.error.HTTPError as ex:
            if ex.code in (429, 503):
                bo = self.note_rate_limit()
                raise RuntimeError(f"HTTP {ex.code} (backoff {bo:.1f}s)") from ex
            raise


_GATE: Optional[PublicRestGate] = None
_GATE_LOCK = threading.Lock()


def get_public_rest_gate(
    min_interval_sec: Optional[float] = None,
) -> PublicRestGate:
    global _GATE
    with _GATE_LOCK:
        if _GATE is None:
            env_min = os.environ.get("PUBLIC_REST_MIN_INTERVAL_SEC")
            mi = float(min_interval_sec) if min_interval_sec is not None else (
                float(env_min) if env_min else DEFAULT_MIN_INTERVAL_SEC
            )
            _GATE = PublicRestGate(min_interval_sec=mi)
        elif min_interval_sec is not None:
            # Take the stricter (larger) interval requested by any caller.
            _GATE.min_interval_sec = max(_GATE.min_interval_sec, float(min_interval_sec))
        return _GATE


def fetch_public_json(url: str, timeout: float = 4.0, user_agent: Optional[str] = None) -> Any:
    gate = get_public_rest_gate()
    if user_agent:
        gate.user_agent = user_agent
    return gate.fetch_json(url, timeout=timeout)
