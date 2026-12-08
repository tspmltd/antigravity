# -*- coding: utf-8 -*-
"""Zero-parse TickFrame v1 publisher for market_feeder (Unix SOCK_DGRAM fan-out).

Never blocks the feeder: EAGAIN / ENOENT / missing peers are silent drops.
WIRE=NO — public market data only.
"""
from __future__ import annotations

import errno
import os
import socket
import struct
import time
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence, Tuple

MAGIC = 0x41475931  # 'AGY1'
VERSION = 1
MAX_PRINTS = 16
# < I H B B Q Q Q  + 8*d  + prints
_HDR = struct.Struct("<IHBBQQQdddddddd")
_PRINT = struct.Struct("<Bxxxxxxxdd")  # side u8 + 7 pad + px + sz
HDR_SIZE = _HDR.size  # 96
PRINT_SIZE = _PRINT.size  # 24
MAX_FRAME = HDR_SIZE + MAX_PRINTS * PRINT_SIZE

SIDE_BUY = 1
SIDE_SELL = 2

DEFAULT_PEERS = (
    "/tmp/agy_feeder_shadow.sock",
    "/tmp/agy_feeder_dryrun.sock",
    "/tmp/agy_feeder_live.sock",
)


def pack_tick_frame(
    *,
    seq: int,
    wall_ms: int,
    board_wall_ms: int,
    bb: float,
    ba: float,
    mid: float,
    bb_sz: float,
    ba_sz: float,
    bid_depth5: float,
    ask_depth5: float,
    micro_skew_bp: float,
    prints: Sequence[Tuple[str, float, float]],
) -> bytes:
    n = min(len(prints), MAX_PRINTS)
    buf = bytearray(HDR_SIZE + n * PRINT_SIZE)
    _HDR.pack_into(
        buf,
        0,
        MAGIC,
        VERSION,
        n,
        0,
        int(seq) & 0xFFFFFFFFFFFFFFFF,
        int(wall_ms) & 0xFFFFFFFFFFFFFFFF,
        int(board_wall_ms) & 0xFFFFFFFFFFFFFFFF,
        float(bb),
        float(ba),
        float(mid),
        float(bb_sz),
        float(ba_sz),
        float(bid_depth5),
        float(ask_depth5),
        float(micro_skew_bp),
    )
    off = HDR_SIZE
    for i in range(n):
        side_s, px, sz = prints[i]
        side = SIDE_BUY if str(side_s).upper() == "BUY" else SIDE_SELL
        _PRINT.pack_into(buf, off, side, float(px), float(sz))
        off += PRINT_SIZE
    return bytes(buf)


@dataclass
class TickFrame:
    seq: int
    wall_ms: int
    board_wall_ms: int
    bb: float
    ba: float
    mid: float
    bb_sz: float
    ba_sz: float
    bid_depth5: float
    ask_depth5: float
    micro_skew_bp: float
    prints: List[Tuple[str, float, float]] = field(default_factory=list)

    @property
    def print_buy_qty(self) -> float:
        return float(sum(sz for s, _, sz in self.prints if s == "BUY"))

    @property
    def print_sell_qty(self) -> float:
        return float(sum(sz for s, _, sz in self.prints if s == "SELL"))


def unpack_tick_frame(buf: bytes) -> TickFrame:
    if len(buf) < HDR_SIZE:
        raise ValueError(f"frame too short: {len(buf)}")
    (
        magic,
        ver,
        n,
        _pad,
        seq,
        wall_ms,
        board_wall_ms,
        bb,
        ba,
        mid,
        bb_sz,
        ba_sz,
        bid_depth5,
        ask_depth5,
        micro_skew_bp,
    ) = _HDR.unpack_from(buf, 0)
    if magic != MAGIC:
        raise ValueError(f"bad magic {magic:#x}")
    if ver != VERSION:
        raise ValueError(f"bad ver {ver}")
    n = int(n)
    need = HDR_SIZE + n * PRINT_SIZE
    if len(buf) < need:
        raise ValueError(f"truncated prints: have={len(buf)} need={need}")
    prints: List[Tuple[str, float, float]] = []
    off = HDR_SIZE
    for _ in range(n):
        side_i, px, sz = _PRINT.unpack_from(buf, off)
        side = "BUY" if side_i == SIDE_BUY else "SELL"
        prints.append((side, float(px), float(sz)))
        off += PRINT_SIZE
    return TickFrame(
        seq=int(seq),
        wall_ms=int(wall_ms),
        board_wall_ms=int(board_wall_ms),
        bb=float(bb),
        ba=float(ba),
        mid=float(mid),
        bb_sz=float(bb_sz),
        ba_sz=float(ba_sz),
        bid_depth5=float(bid_depth5),
        ask_depth5=float(ask_depth5),
        micro_skew_bp=float(micro_skew_bp),
        prints=prints,
    )


def _peer_label(path: str) -> str:
    """Stable short label for metrics (basename without .sock)."""
    base = os.path.basename(path or "") or "unknown"
    if base.endswith(".sock"):
        base = base[: -len(".sock")]
    return base or "unknown"


def _drop_reason(err_no: Optional[int]) -> str:
    if err_no == errno.ENOENT:
        return "enoent"
    if err_no in (errno.EAGAIN, errno.EWOULDBLOCK):
        return "eagain"
    if err_no == errno.ECONNREFUSED:
        return "econnrefused"
    if err_no is None:
        return "other"
    return f"errno_{err_no}"


class FeederIpcPublisher:
    """Non-blocking fan-out to peer datagram sockets."""

    def __init__(self, peers: Iterable[str] = DEFAULT_PEERS) -> None:
        self.peers = tuple(peers)
        self.seq = 0
        self.sent = 0
        self.drops = 0  # aggregate (compat)
        self.drops_by_peer: dict[str, int] = {_peer_label(p): 0 for p in self.peers}
        self.drops_by_reason: dict[str, int] = {}
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._sock.setblocking(False)
        # Pending prints coalesced between publishes
        self._pending_prints: List[Tuple[str, float, float]] = []

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass

    def metrics_snapshot(self) -> dict:
        """Observability for health / D2.3 silent peer drop."""
        return {
            "ipc_sent": int(self.sent),
            "ipc_seq": int(self.seq),
            "ipc_drops": int(self.drops),
            "ipc_drops_by_peer": dict(self.drops_by_peer),
            "ipc_drops_by_reason": dict(self.drops_by_reason),
            "ipc_peers": list(self.peers),
        }

    def _record_drop(self, path: str, err_no: Optional[int]) -> None:
        self.drops += 1
        label = _peer_label(path)
        self.drops_by_peer[label] = int(self.drops_by_peer.get(label, 0)) + 1
        reason = _drop_reason(err_no)
        self.drops_by_reason[reason] = int(self.drops_by_reason.get(reason, 0)) + 1

    def buffer_prints(self, rows: Sequence[dict]) -> None:
        for r in rows:
            side = str(r.get("side") or "").upper()
            if side not in ("BUY", "SELL"):
                continue
            try:
                px = float(r.get("price") or 0.0)
                sz = float(r.get("size") or 0.0)
            except (TypeError, ValueError):
                continue
            if px <= 0 or sz <= 0:
                continue
            self._pending_prints.append((side, px, sz))
            if len(self._pending_prints) > 256:
                self._pending_prints = self._pending_prints[-128:]

    def publish_book(
        self,
        *,
        wall_ms: int,
        board_wall_ms: int,
        bb: float,
        ba: float,
        mid: float,
        bb_sz: float,
        ba_sz: float,
        bid_depth5: float,
        ask_depth5: float,
        micro_skew_bp: float,
    ) -> int:
        prints = self._pending_prints[:MAX_PRINTS]
        self._pending_prints.clear()
        self.seq += 1
        frame = pack_tick_frame(
            seq=self.seq,
            wall_ms=wall_ms,
            board_wall_ms=board_wall_ms or wall_ms,
            bb=bb,
            ba=ba,
            mid=mid,
            bb_sz=bb_sz,
            ba_sz=ba_sz,
            bid_depth5=bid_depth5,
            ask_depth5=ask_depth5,
            micro_skew_bp=micro_skew_bp,
            prints=prints,
        )
        ok = 0
        for path in self.peers:
            # Unbound peers (esp. live.sock with no consumer) are skip, not damage.
            # Only count drops for peers that exist but fail (EAGAIN etc.).
            if not os.path.exists(path):
                label = _peer_label(path)
                self.drops_by_reason["skip_unbound"] = (
                    int(self.drops_by_reason.get("skip_unbound", 0)) + 1
                )
                # Keep per-peer skip visible without inflating damage drops.
                key = f"skip_{label}"
                self.drops_by_reason[key] = int(self.drops_by_reason.get(key, 0)) + 1
                continue
            try:
                self._sock.sendto(frame, path)
                ok += 1
            except OSError as exc:
                # ENOENT race / EAGAIN: peer buffer full — drop (counted)
                self._record_drop(path, exc.errno)
                continue
        if ok:
            self.sent += 1
        return ok
