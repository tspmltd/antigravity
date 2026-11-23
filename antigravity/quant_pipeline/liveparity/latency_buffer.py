# -*- coding: utf-8 -*-
"""LatencyBuffer — order ack / cancel RTT delays matching LIVE OMS scale.

Paper-only. Does not touch venue or Unified DRYRUN state.
WIRE=NO.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class PendingAction:
    kind: str  # "post" | "cancel"
    ready_at: float
    payload: dict


class LatencyBuffer:
    """Hold posts/cancels until ack/cancel RTT elapses."""

    def __init__(
        self,
        post_ack_sec: float = 0.08,
        cancel_rtt_sec: float = 0.12,
    ) -> None:
        self.post_ack_sec = float(post_ack_sec)
        self.cancel_rtt_sec = float(cancel_rtt_sec)
        self._pending: list[PendingAction] = []

    def enqueue_post(self, now: float, payload: dict) -> PendingAction:
        act = PendingAction("post", now + self.post_ack_sec, dict(payload))
        self._pending.append(act)
        return act

    def enqueue_cancel(self, now: float, payload: dict) -> PendingAction:
        act = PendingAction("cancel", now + self.cancel_rtt_sec, dict(payload))
        self._pending.append(act)
        return act

    def pop_ready(self, now: float) -> list[PendingAction]:
        ready = [a for a in self._pending if a.ready_at <= now]
        if ready:
            ready_ids = {id(a) for a in ready}
            self._pending = [a for a in self._pending if id(a) not in ready_ids]
        return ready

    def pending_count(self) -> int:
        return len(self._pending)

    def clear(self) -> None:
        self._pending.clear()
