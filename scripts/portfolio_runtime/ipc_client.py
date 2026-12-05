# -*- coding: utf-8 -*-
"""TickFrame v1 Unix datagram client for runtime100 consumers."""
from __future__ import annotations

import os
import socket
import time
from pathlib import Path
from typing import Optional, Tuple

from antigravity.quant_pipeline.feeder_ipc import (
    MAX_FRAME,
    TickFrame,
    unpack_tick_frame,
)

DEFAULT_SHADOW_SOCK = "/tmp/agy_feeder_shadow.sock"
DEFAULT_LIVE_SOCK = "/tmp/agy_feeder_live.sock"
DEFAULT_DRYRUN_SOCK = "/tmp/agy_feeder_dryrun.sock"


class FeederIpcClient:
    def __init__(self, path: str = DEFAULT_SHADOW_SOCK, *, recv_buf: int = 1 << 20) -> None:
        self.path = str(path)
        self._sock: Optional[socket.socket] = None
        self.frames = 0
        self.last_seq = 0
        self.gaps = 0
        self._bind()
        if recv_buf > 0 and self._sock is not None:
            try:
                self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, int(recv_buf))
            except OSError:
                pass

    def _bind(self) -> None:
        p = Path(self.path)
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.bind(self.path)
        try:
            os.chmod(self.path, 0o666)
        except OSError:
            pass
        sock.setblocking(False)
        self._sock = sock

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        try:
            if Path(self.path).exists():
                Path(self.path).unlink()
        except OSError:
            pass

    def recv(self, timeout_ms: float = 50.0) -> Optional[TickFrame]:
        if self._sock is None:
            return None
        self._sock.settimeout(max(0.0, float(timeout_ms) / 1000.0))
        try:
            data, _ = self._sock.recvfrom(MAX_FRAME)
        except (socket.timeout, BlockingIOError):
            return None
        except OSError:
            return None
        try:
            fr = unpack_tick_frame(data)
        except ValueError:
            return None
        self.frames += 1
        if self.last_seq and fr.seq > self.last_seq + 1:
            self.gaps += int(fr.seq - self.last_seq - 1)
        self.last_seq = fr.seq
        return fr

    def drain(self, max_n: int = 64) -> Optional[TickFrame]:
        """Read available frames; return the latest (coalesce)."""
        last: Optional[TickFrame] = None
        for _ in range(max_n):
            fr = self.recv(timeout_ms=0.0)
            if fr is None:
                break
            last = fr
        return last


def ipc_roundtrip_bench(n: int = 200) -> dict:
    """Local loopback RTT bench (publisher sendto bound client)."""
    from antigravity.quant_pipeline.feeder_ipc import FeederIpcPublisher, pack_tick_frame

    path = "/tmp/agy_feeder_bench.sock"
    client = FeederIpcClient(path)
    pub = FeederIpcPublisher(peers=(path,))
    rtts = []
    try:
        for i in range(int(n)):
            t0 = time.perf_counter()
            pub.publish_book(
                wall_ms=int(time.time() * 1000),
                board_wall_ms=int(time.time() * 1000),
                bb=1.0,
                ba=1.1,
                mid=1.05,
                bb_sz=0.1,
                ba_sz=0.1,
                bid_depth5=1.0,
                ask_depth5=1.0,
                micro_skew_bp=0.0,
            )
            fr = None
            for _ in range(50):
                fr = client.recv(timeout_ms=5.0)
                if fr is not None:
                    break
            dt = (time.perf_counter() - t0) * 1000.0
            if fr is not None:
                rtts.append(dt)
        rtts.sort()
        if not rtts:
            return {"n": 0, "p50": None, "p95": None}
        def pct(p):
            return rtts[min(len(rtts) - 1, int(p / 100.0 * (len(rtts) - 1)))]
        return {"n": len(rtts), "p50": pct(50), "p95": pct(95), "max": rtts[-1]}
    finally:
        pub.close()
        client.close()
