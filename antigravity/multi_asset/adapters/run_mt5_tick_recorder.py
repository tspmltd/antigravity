"""
antigravity/multi_asset/adapters/run_mt5_tick_recorder.py
================================================================================
発注なし: MT5 Tick → Parquet 常駐レコーダ

  # paper（この Linux ホスト既定 · MetaTrader5 無し）
  PYTHONPATH=. ./venv/bin/python3 -m antigravity.multi_asset.adapters.run_mt5_tick_recorder \\
      --symbols USDJPY,EURJPY --seconds 30

  # Windows + MT5 デモ接続後
  ENABLE_MT5_REAL=true MT5_LOGIN=... MT5_PASSWORD=... MT5_SERVER=... \\
  PYTHONPATH=. python -m antigravity.multi_asset.adapters.run_mt5_tick_recorder \\
      --symbols USDJPY --seconds 0

--seconds 0 で無限常駐。Ctrl+C で安全停止・flush。
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from typing import List

from antigravity.multi_asset.adapters.mt5_market_ingestion import MT5MarketDataIngestion

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("mt5_tick_recorder")


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="MT5 tick → Parquet (no orders)")
    ap.add_argument(
        "--symbols",
        type=str,
        default=os.getenv("MT5_RECORD_SYMBOLS", "USDJPY"),
        help="comma-separated symbols",
    )
    ap.add_argument(
        "--seconds",
        type=float,
        default=float(os.getenv("MT5_RECORD_SECONDS", "60")),
        help="run duration; 0 = forever",
    )
    ap.add_argument(
        "--real",
        action="store_true",
        help="force ENABLE_MT5_REAL attempt (still no orders)",
    )
    ap.add_argument(
        "--poll",
        type=float,
        default=None,
        help="override MT5_TICK_POLL_SEC",
    )
    args = ap.parse_args(argv)

    if args.poll is not None:
        os.environ["MT5_TICK_POLL_SEC"] = str(args.poll)

    symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    enable_real = True if args.real else None  # None → env / adapter default

    ingest = MT5MarketDataIngestion(symbols=symbols, enable_real=enable_real)
    stop = {"flag": False}

    def _sig(*_a):
        stop["flag"] = True
        logger.info("signal received → stopping")

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    ingest.start()
    t0 = time.time()
    try:
        while not stop["flag"]:
            if args.seconds > 0 and (time.time() - t0) >= args.seconds:
                break
            time.sleep(0.5)
    finally:
        ingest.stop()

    snap = ingest.snapshot()
    logger.info(f"done snapshot={snap}")
    print(snap)
    return 0


if __name__ == "__main__":
    sys.exit(main())
