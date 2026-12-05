#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TrendFollow + 4AGENT Council state writer (WIRE=NO).

Uses real DuckDBOptimizerAgent with async librarian (non-blocking).
Keeps agents_council_state.json fresh for TF1A ENTER v2.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from dotenv import load_dotenv

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))
load_dotenv(AG / ".env")
os.environ.setdefault("ADVERSE_RESEARCH_MODE", "shadow_on")
os.environ.setdefault("ENABLE_REAL_TRADING", "false")

from antigravity.quant_pipeline.agents.adverse_agent import AdverseResearchAgent  # noqa: E402
from antigravity.quant_pipeline.agents.duckdb_optimizer_agent import DuckDBOptimizerAgent  # noqa: E402
from antigravity.quant_pipeline.agents.microstructure_agent import MicrostructureAgent  # noqa: E402
from antigravity.quant_pipeline.agents.trend_agent import TrendFollowAgent  # noqa: E402
from antigravity.quant_pipeline.council_coordinator import FourAgentsCouncil  # noqa: E402
from antigravity.quant_pipeline.event_bus import EventBus  # noqa: E402
from antigravity.quant_pipeline.ingestion import MarketDataIngestion  # noqa: E402
from antigravity.quant_pipeline.parquet_logger import ParquetBatchLogger  # noqa: E402


class _NoopNotifier:
    """Truthy stub so FourAgentsCouncil does not construct QuantDiscordNotifier."""

    def __getattr__(self, _name: str):
        def _drop(*_a, **_k):
            return None

        return _drop


def main() -> int:
    ap = argparse.ArgumentParser(description="TrendFollow council feeder (WIRE=NO)")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--symbol", default="FX_BTC_JPY")
    args = ap.parse_args()

    print("=" * 72, flush=True)
    print(" TrendFollow Council Feeder · WIRE=NO · DuckDB async librarian", flush=True)
    print(f" symbol={args.symbol} interval={args.interval}s", flush=True)
    print("=" * 72, flush=True)

    bus = EventBus()
    logger = ParquetBatchLogger(flush_interval_sec=60.0, batch_size=50)
    trend = TrendFollowAgent(bus)
    micro = MicrostructureAgent(bus)
    adverse = AdverseResearchAgent(bus)
    duckdb = DuckDBOptimizerAgent(bus)
    council = FourAgentsCouncil(
        bus=bus,
        micro_agent=micro,
        trend_agent=trend,
        duckdb_agent=duckdb,
        adverse_agent=adverse,
        notifier=_NoopNotifier(),
    )
    ingestion = MarketDataIngestion(bus, logger, product_code=args.symbol)

    stop = {"flag": False}

    def _sig(signum, _frame):
        print(f"[feeder] signal {signum}", flush=True)
        stop["flag"] = True

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    last_hb = 0.0
    try:
        while not stop["flag"]:
            snap = ingestion.poll_once()
            if snap:
                verdict = council.deliberate()
                now = time.time()
                if now - last_hb >= 30.0:
                    last_hb = now
                    t = trend.latest_state or {}
                    d = duckdb.latest_conclusion
                    print(
                        f"[{datetime.now().strftime('%H:%M:%S')}] mid={snap.mid_price:,.0f} "
                        f"trend={t.get('trend_direction')}/{t.get('regime_tag')} "
                        f"str={t.get('trend_strength')} "
                        f"duckdb={getattr(d, 'verdict', None)} "
                        f"final={(verdict.final_action if verdict else 'n/a')}",
                        flush=True,
                    )
            time.sleep(args.interval)
    except Exception as exc:
        print(f"[feeder] fatal error: {exc}", flush=True)
        try:
            from antigravity.risk_guard.notifier import DiscordNotifier
            DiscordNotifier().send_system_down_alert(
                service_name="TrendFollow Council Feeder (DuckDB/Trend/Micro)",
                reason=f"未処理例外によりフィーダーが停止しました: {exc}",
                log_snippet=str(exc),
                auto_recovery_status="Watchdog による自動再起動・復旧待ち",
            )
        except Exception:
            pass
        raise
    finally:
        logger.stop()
        print("[feeder] stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
