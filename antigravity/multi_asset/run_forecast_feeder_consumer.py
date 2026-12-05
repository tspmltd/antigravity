"""
Local-1 Forecast Feeder Consumer — soak / read confirmation.

Periodically reads market.xxx() via AgentMarketSource. Does not place orders.
Optional: if FORECAST_SOAK_DEMO_EVENT=1, builds a dry TOB forecast with injected
JP price (never uses BTC mid for equity) to stamp market_read.

  AGENT_MARKET_ROOT=/path/to/feeder_mirror \\
    python3 -m antigravity.multi_asset.run_forecast_feeder_consumer --hours 3
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from antigravity.quant_pipeline.agent_market_source import reset_default_market
from antigravity.multi_asset.alpha_opportunity_engine import ForecastAgent
from antigravity.multi_asset.forecast_agent_market import get_forecast_market
from antigravity.multi_asset.schemas import MacroImpact
from news_pipeline.market_impact_scorer import MarketEvent


def _jst() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def main() -> int:
    ap = argparse.ArgumentParser(description="Forecast Feeder consumer soak (no orders)")
    ap.add_argument("--hours", type=float, default=3.0)
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--demo-forecast-every", type=float, default=300.0,
                    help="seconds between optional demo forecast stamps (0=off)")
    args = ap.parse_args()

    reset_default_market()
    root = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
    out_dir = root / "data" / "local1_forecast"
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = root / "logs" / "local1_forecast_consumer.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(msg: str) -> None:
        line = f"[{_jst()}] {msg}"
        print(line, flush=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    deadline = time.time() + max(60.0, args.hours * 3600.0)
    last_demo = 0.0
    n = 0
    stale_n = 0
    log(
        f"FORECAST feeder consumer start hours={args.hours} interval={args.interval}s "
        f"AGENT_MARKET_ROOT={os.environ.get('AGENT_MARKET_ROOT', '')!r} trading=False"
    )
    samples = out_dir / f"reads_{time.strftime('%Y%m%d')}.jsonl"

    while time.time() < deadline:
        mkt = ForecastAgent.read_market(market=get_forecast_market())
        n += 1
        if mkt.get("stale"):
            stale_n += 1
        rec = {
            "ts_jst": _jst(),
            "n": n,
            "via": mkt.get("via"),
            "stale": mkt.get("stale"),
            "mid": mkt.get("mid"),
            "last": mkt.get("last"),
            "board_age_ms": mkt.get("board_age_ms"),
            "connected": mkt.get("connected"),
            "available": mkt.get("available"),
        }
        with samples.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if n == 1 or n % 12 == 0:
            log(
                f"read n={n} stale={rec['stale']} mid={rec['mid']} "
                f"board_age_ms={rec['board_age_ms']} stale_hits={stale_n}"
            )

        if args.demo_forecast_every > 0 and (time.time() - last_demo) >= args.demo_forecast_every:
            last_demo = time.time()
            event = MarketEvent(
                event_type="TOB",
                name="LOCAL1_SOAK",
                symbol="6335",
                headline_metric="公開買付 買付価格2500円 (プレミアム+25.0%)",
            )
            macro = MacroImpact(
                impact_score=75,
                level="WARNING",
                primary_event="TOB",
                opportunity_score=95,
                opportunity_type="TOB_ARBITRAGE",
                is_special_event=True,
            )
            fc = ForecastAgent.generate_forecast(
                event, macro, current_market_price=2000.0, market=get_forecast_market()
            )
            if fc is not None:
                log(
                    f"demo_forecast current_price={fc.current_price} "
                    f"market_read={fc.market_read} trading=False"
                )

        time.sleep(max(1.0, args.interval))

    summary = {
        "ts_jst": _jst(),
        "reads": n,
        "stale_hits": stale_n,
        "stale_rate": (stale_n / n) if n else None,
        "samples": str(samples),
    }
    (out_dir / "soak_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    log(f"FORECAST feeder consumer done {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
