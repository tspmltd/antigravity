#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Hourly HONEST Discord: 1h + since 00:00 JST. WIRE=NO. Does not touch LIVE."""
from __future__ import annotations

import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone

AG = os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity")
if AG not in sys.path:
    sys.path.insert(0, AG)

from antigravity.quant_pipeline.honest_discord import post_honest_hourly

JST = timezone(timedelta(hours=9))
LOG_PATH = os.path.join(AG, "logs", "hourly_honest_reporter.log")


def _log(msg: str) -> None:
    line = f"[{datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S JST')}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def run() -> int:
    _log("HONEST hourly reporter START (1h + 00:00 JST · dedicated webhook)")
    try:
        ok = post_honest_hourly("start")
        _log(f"startup send {'OK' if ok else 'FAIL'}")
    except Exception as exc:
        _log(f"startup send err: {exc}")
    last_hour = datetime.now(JST).hour

    def _stop(signum, _frame):
        _log(f"signal {signum} — exit")
        sys.exit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    while True:
        now = datetime.now(JST)
        if now.hour != last_hour:
            try:
                ok = post_honest_hourly("hourly")
                _log(f"hourly send {'OK' if ok else 'FAIL'} at {now.strftime('%H:%M:%S')}")
            except Exception as exc:
                _log(f"hourly send err: {exc}")
            last_hour = now.hour
        time.sleep(15.0)


if __name__ == "__main__":
    sys.exit(run() or 0)
