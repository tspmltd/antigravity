# -*- coding: utf-8 -*-
"""Feed-stale + bitFlyer maintenance window guards for TF LIVE.

Does not alter fill costs / FORCE_CROSS / HonestPaperBook.
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

JST = timezone(timedelta(hours=9))

# Tape lag (seconds): tip wall_ms vs wall clock
FEED_STALE_S = float(os.environ.get("TF_LIVE_FEED_STALE_S", "10.0"))
FEED_RECOVER_S = float(os.environ.get("TF_LIVE_FEED_RECOVER_S", "5.0"))

# bitFlyer FX daily maintenance window (JST) — operational lock window
MAINT_START_HM = (3, 58)  # inclusive
MAINT_END_HM = (4, 15)  # exclusive

CODE_TAG_PREFIX = os.environ.get("TF_CODE_TAG", "tf_ops_v1")


def _git_short() -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", "/home/azureuser/antigravity", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        return out.decode("utf-8", errors="replace").strip() or "nogit"
    except Exception:
        return "nogit"


_GIT_SHORT = _git_short()


def current_code_tag() -> str:
    return f"{CODE_TAG_PREFIX}+{_GIT_SHORT}"


def tape_lag_s(*, tip_wall_ms: int, now_ts: Optional[float] = None) -> float:
    if tip_wall_ms <= 0:
        return float("inf")
    now = float(now_ts if now_ts is not None else datetime.now(JST).timestamp())
    tip = float(tip_wall_ms) / 1000.0
    return max(0.0, now - tip)


def in_bitflyer_maint_window(now: Optional[datetime] = None) -> bool:
    """True during JST daily FX maintenance window [03:58, 04:15)."""
    dt = now or datetime.now(JST)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    else:
        dt = dt.astimezone(JST)
    mins = dt.hour * 60 + dt.minute
    start = MAINT_START_HM[0] * 60 + MAINT_START_HM[1]
    end = MAINT_END_HM[0] * 60 + MAINT_END_HM[1]
    return start <= mins < end


def eval_ops_pause(
    *,
    tip_wall_ms: int,
    prev_state: str = "OK",
    now_ts: Optional[float] = None,
    now_dt: Optional[datetime] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Return (state, meta). state in {OK, FEED_STALE, MAINT}.

    Hysteresis: leave FEED_STALE only when lag <= FEED_RECOVER_S.
    MAINT takes precedence while in window.
    """
    lag = tape_lag_s(tip_wall_ms=tip_wall_ms, now_ts=now_ts)
    maint = in_bitflyer_maint_window(now_dt)
    meta = {
        "tape_lag_s": round(lag, 3) if lag != float("inf") else None,
        "feed_stale_s": FEED_STALE_S,
        "feed_recover_s": FEED_RECOVER_S,
        "maint": maint,
        "code_tag": current_code_tag(),
    }
    if maint:
        return "MAINT", meta
    if prev_state == "FEED_STALE":
        if lag <= FEED_RECOVER_S:
            return "OK", meta
        return "FEED_STALE", meta
    if lag >= FEED_STALE_S:
        return "FEED_STALE", meta
    return "OK", meta
