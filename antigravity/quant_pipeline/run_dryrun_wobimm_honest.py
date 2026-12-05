#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WOBIMM HONEST Dry-Run — queue + cancel RTT fills (CSR-635 · WIRE=NO).

Same frozen quote pins as CSR-634. Two paper lanes on one book:
  OPT    — current DRYRUN fill (book-cross / last-through, no queue)
  HONEST — fill only after queue ahead is consumed, or head-of-book cross.
            Cancel stays fillable for 120ms.

Does not replace the FROZEN benchmark or WOBIMM2. Does not touch LIVE.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.feeder_board_source import (  # noqa: E402
    FeederBoardSource,
    resolve_market_source,
)
from antigravity.quant_pipeline.ingestion import LiveBoardFeed, MarketDataIngestion  # noqa: E402
from antigravity.quant_pipeline.event_bus import EventBus  # noqa: E402
from antigravity.quant_pipeline.parquet_logger import ParquetBatchLogger  # noqa: E402
from antigravity.quant_pipeline.honest_paper_fill import (  # noqa: E402
    CANCEL_RTT_SEC,
    HonestPaperBook,
    optimistic_touch,
)
from antigravity.quant_pipeline.run_dryrun_wobimm import (  # noqa: E402
    DISCORD_WEBHOOK_URL,
    FEEDER_EXECS,
    FEEDER_LATEST,
    JST,
    MMLaneAccounting,
    MMQuote,
    MicrostructureMMManager,
    WOBIMM_BENCHMARK_PIN,
    _append,
    _iso,
    _log,
    _sharpe_dd_from_hist,
    _window_stats_mm,
    assert_wobimm_benchmark_pin,
)

OUT_DIR = AG / "data" / "mm_research" / "wobimm_honest_dryrun"
OUT_DIR.mkdir(parents=True, exist_ok=True)
STATE_PATH = AG / "data" / "dryrun_wobimm_honest_state.json"
PID_PATH = AG / "data" / "dryrun_wobimm_honest.pid"
STOP_FLAG = AG / "data" / "WOBIMM_HONEST_DRYRUN_STOP.flag"
LEDGER_PATH = OUT_DIR / "paired_ledger.jsonl"
REPORT_MINUTE = 9


class WOBIMMHonestDryRun:
    def __init__(
        self,
        symbol: str = "FX_BTC_JPY",
        interval_sec: float = 1.0,
        report_interval_sec: float = 3600.0,
        market_source: Optional[str] = None,
    ) -> None:
        self.symbol = symbol
        self.interval_sec = interval_sec
        self.report_interval_sec = report_interval_sec
        self.market_source = resolve_market_source(market_source)
        self.running = True
        self.t0 = time.time()
        self.last_report = time.time()
        self.last_reported_hour = datetime.now(JST).hour
        self.last_state_save = 0.0

        self.mgr = MicrostructureMMManager(
            gamma=0.5, kappa=0.8, base_spread_bp=1.6, lot_size=0.001, max_inv_btc=0.004
        )
        assert_wobimm_benchmark_pin(self.mgr)
        self.opt = MMLaneAccounting(lane="WOBIMM_OPT")
        self.honest = MMLaneAccounting(lane="WOBIMM_HONEST")
        self.paper = HonestPaperBook(rtt_sec=CANCEL_RTT_SEC)
        self.q_opt = MMQuote()
        self.q_honest = MMQuote()
        self.exec_fp = None
        self._init_exec_stream()

        self.bus = EventBus()
        self.parquet = ParquetBatchLogger(str(OUT_DIR / "ticks"))
        self.ingestion = MarketDataIngestion(self.bus, self.parquet, symbol)
        if self.market_source == "shared_feeder":
            self.feed: Any = FeederBoardSource(self.ingestion)
        else:
            self.feed = LiveBoardFeed(self.ingestion, product_code=symbol)

    def _init_exec_stream(self) -> None:
        try:
            self.exec_fp = open(FEEDER_EXECS, "r", encoding="utf-8")
            self.exec_fp.seek(0, os.SEEK_END)
        except Exception:
            self.exec_fp = None

    def _read_latest_depth(self):
        if not FEEDER_LATEST.exists():
            return [], []
        try:
            raw = json.loads(FEEDER_LATEST.read_text(encoding="utf-8"))
            return raw.get("bids", [])[:10], raw.get("asks", [])[:10]
        except Exception:
            return [], []

    def _poll_executions(self) -> List[Dict[str, Any]]:
        new_execs: List[Dict[str, Any]] = []
        if not self.exec_fp:
            self._init_exec_stream()
        if not self.exec_fp:
            return new_execs
        try:
            while True:
                line = self.exec_fp.readline()
                if not line:
                    break
                row = json.loads(line)
                new_execs.extend(row.get("rows") or [])
        except Exception:
            pass
        return new_execs

    def _fill_opt(
        self,
        quote: MMQuote,
        public_execs: List[Dict[str, Any]],
        best_bid: float,
        best_ask: float,
        now: float,
    ) -> None:
        if quote.has_bid:
            src = optimistic_touch("BUY", quote.bid_price, public_execs, best_bid, best_ask)
            if src:
                tr = self.opt.on_buy_fill(quote.bid_price, quote.bid_size, now)
                if tr:
                    tr["source"] = src
                    _append(LEDGER_PATH, tr)
                    self.opt.history.append(tr)
                    _log(f"[OPT] {'WIN' if tr['is_win'] else 'LOSS'} COVER_SHORT pnl={tr['pnl_bp']:+.2f}bp src={src}")
                quote.has_bid = False
        if quote.has_ask:
            src = optimistic_touch("SELL", quote.ask_price, public_execs, best_bid, best_ask)
            if src:
                tr = self.opt.on_sell_fill(quote.ask_price, quote.ask_size, now)
                if tr:
                    tr["source"] = src
                    _append(LEDGER_PATH, tr)
                    self.opt.history.append(tr)
                    _log(f"[OPT] {'WIN' if tr['is_win'] else 'LOSS'} CLOSE_LONG pnl={tr['pnl_bp']:+.2f}bp src={src}")
                quote.has_ask = False

    def _fill_honest(
        self,
        quote: MMQuote,
        bids: List[Dict[str, float]],
        asks: List[Dict[str, float]],
        public_execs: List[Dict[str, Any]],
        best_bid: float,
        best_ask: float,
        now: float,
    ) -> None:
        self.paper.sync_quote(
            has_bid=quote.has_bid,
            bid_price=quote.bid_price,
            bid_size=quote.bid_size or 0.001,
            has_ask=quote.has_ask,
            ask_price=quote.ask_price,
            ask_size=quote.ask_size or 0.001,
            bids=bids,
            asks=asks,
            now=now,
        )
        for order, src in self.paper.consume(public_execs, best_bid, best_ask, now):
            if order.side == "BUY":
                tr = self.honest.on_buy_fill(order.price, order.size, now)
                action = "COVER_SHORT"
            else:
                tr = self.honest.on_sell_fill(order.price, order.size, now)
                action = "CLOSE_LONG"
            if tr:
                tr["source"] = src
                _append(LEDGER_PATH, tr)
                self.honest.history.append(tr)
                _log(
                    f"[HONEST] {'WIN' if tr['is_win'] else 'LOSS'} {action} "
                    f"pnl={tr['pnl_bp']:+.2f}bp src={src} q={order.queue_left:.4f}"
                )
            if order.side == "BUY":
                quote.has_bid = False
            else:
                quote.has_ask = False

    def _tick(self, snap: Any, now: float) -> None:
        best_bid = float(getattr(snap, "best_bid", 0.0) or 0.0)
        best_ask = float(getattr(snap, "best_ask", 0.0) or 0.0)
        if best_bid <= 0 or best_ask <= 0 or best_ask <= best_bid:
            return
        depth_bids, depth_asks = self._read_latest_depth()
        if not depth_bids or not depth_asks:
            return
        taker_bid_v = float(getattr(snap, "taker_volume_bid", 0.0) or 0.0)
        taker_ask_v = float(getattr(snap, "taker_volume_ask", 0.0) or 0.0)
        imbalance = float(getattr(snap, "imbalance", 0.0) or 0.0)
        ofi = float(taker_bid_v - taker_ask_v) if (taker_bid_v + taker_ask_v) > 0 else (imbalance * 0.1)

        self.q_opt = self.mgr.compute_wobimm_quotes(
            depth_bids, depth_asks, self.opt.inventory, ofi=ofi,
            taker_vol_bid=taker_bid_v, taker_vol_ask=taker_ask_v,
        )
        self.q_honest = self.mgr.compute_wobimm_quotes(
            depth_bids, depth_asks, self.honest.inventory, ofi=ofi,
            taker_vol_bid=taker_bid_v, taker_vol_ask=taker_ask_v,
        )
        if not self.q_opt.has_bid and (
            self.q_opt.pull_reason_bid.startswith("TOXIC") or "ADVERSE" in self.q_opt.pull_reason_bid
        ):
            self.opt.toxicity_pulls += 1
        if not self.q_honest.has_bid and (
            self.q_honest.pull_reason_bid.startswith("TOXIC") or "ADVERSE" in self.q_honest.pull_reason_bid
        ):
            self.honest.toxicity_pulls += 1

        public_execs = self._poll_executions()
        self._fill_opt(self.q_opt, public_execs, best_bid, best_ask, now)
        self._fill_honest(self.q_honest, depth_bids, depth_asks, public_execs, best_bid, best_ask, now)

    def _lane_stats(self, acc: MMLaneAccounting) -> Dict[str, Any]:
        n = acc.total_trades
        wr = (acc.winning_trades / n * 100.0) if n else 0.0
        ev = (acc.total_pnl_bp / n) if n else 0.0
        sd = _sharpe_dd_from_hist(acc.history)
        return {
            "total_trades": n,
            "winning_trades": acc.winning_trades,
            "win_rate_pct": round(wr, 1),
            "pnl_bp": round(acc.total_pnl_bp, 2),
            "pnl_jpy": round(acc.total_pnl_jpy, 1),
            "ev_bp": round(ev, 4),
            "sharpe": sd["sharpe"],
            "max_dd_bp": sd["max_dd_bp"],
            "inventory_btc": round(acc.inventory, 4),
            "max_inventory_btc": round(acc.max_inventory, 4),
            "toxicity_pulls": acc.toxicity_pulls,
            "stats_1h": _window_stats_mm(acc.history, 1.0),
            "stats_24h": _window_stats_mm(acc.history, 24.0),
        }

    def metrics(self) -> Dict[str, Any]:
        opt = self._lane_stats(self.opt)
        hon = self._lane_stats(self.honest)
        comment = (
            f"直近1h: HONEST {hon['stats_1h']['pnl_bp']:+.2f} bp（{hon['stats_1h']['total_trades']}件）· "
            f"OPT {opt['stats_1h']['pnl_bp']:+.2f} bp（{opt['stats_1h']['total_trades']}件）。"
            f"blocked_cross={self.paper.blocked_cross} queue_fills={self.paper.queue_fills} "
            f"head_cross={self.paper.head_cross_fills} rtt_fills={self.paper.rtt_fills}。"
        )
        return {
            "ts_jst": _iso(),
            "model": "WOBIMM_HONEST",
            "csr": "CSR-635",
            "elapsed_hours": round((time.time() - self.t0) / 3600.0, 3),
            "market_source": self.market_source,
            "wire": "NO",
            "stack": "HONEST queue+RTT vs OPT book-cross (CSR-635 · same frozen pins)",
            "pin": dict(WOBIMM_BENCHMARK_PIN),
            "cancel_rtt_sec": CANCEL_RTT_SEC,
            "HONEST": hon,
            "OPT": opt,
            "honest_fill": {
                "blocked_cross": self.paper.blocked_cross,
                "queue_fills": self.paper.queue_fills,
                "head_cross_fills": self.paper.head_cross_fills,
                "rtt_fills": self.paper.rtt_fills,
            },
            "compare": {
                "delta_pnl_bp": round(hon["pnl_bp"] - opt["pnl_bp"], 2),
                "delta_1h_pnl_bp": round(hon["stats_1h"]["pnl_bp"] - opt["stats_1h"]["pnl_bp"], 2),
                "delta_24h_pnl_bp": round(hon["stats_24h"]["pnl_bp"] - opt["stats_24h"]["pnl_bp"], 2),
                "delta_trades": hon["total_trades"] - opt["total_trades"],
            },
            "latest_quotes": {
                "honest": {
                    "bid": self.q_honest.bid_price,
                    "ask": self.q_honest.ask_price,
                    "has_bid": self.q_honest.has_bid,
                    "has_ask": self.q_honest.has_ask,
                    "pull_bid": self.q_honest.pull_reason_bid,
                    "pull_ask": self.q_honest.pull_reason_ask,
                }
            },
            "comment": comment,
        }

    def save_state(self) -> None:
        m = self.metrics()
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(m, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(STATE_PATH)
        self.last_state_save = time.time()

    def send_discord_report(self, kind: str = "hourly") -> None:
        m = self.metrics()
        hon = m["HONEST"]
        opt = m["OPT"]
        cmp = m["compare"]
        title_map = {
            "start": "[START] WOBIMM HONEST paper (CSR-635 · queue+RTT · WIRE=NO)",
            "hourly": f"[HOURLY #{int(m['elapsed_hours'])}] WOBIMM HONEST vs OPT",
            "final": "[FINAL] WOBIMM HONEST 停止",
        }
        color = 0x3498DB if cmp["delta_pnl_bp"] >= 0 else 0xE67E22
        payload = {
            "username": "WOBIMM HONEST",
            "embeds": [
                {
                    "title": title_map.get(kind, f"[REPORT] WOBIMM HONEST {kind}"),
                    "description": (
                        "HONEST = queue + 120ms cancel RTT. OPT = current DRYRUN fill.\n"
                        "Same frozen pins. WIRE=NO · LIVE非触 · FROZEN/WOBIMM2 非置換。"
                    ),
                    "color": color,
                    "fields": [
                        {
                            "name": "1h",
                            "value": (
                                f"• HONEST `{hon['stats_1h']['pnl_bp']:+.2f} bp` "
                                f"({hon['stats_1h']['total_trades']}件 · WR {hon['stats_1h']['win_rate_pct']:.1f}%)\n"
                                f"• OPT `{opt['stats_1h']['pnl_bp']:+.2f} bp` "
                                f"({opt['stats_1h']['total_trades']}件)\n"
                                f"• Δ `{cmp['delta_1h_pnl_bp']:+.2f} bp`"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "累積",
                            "value": (
                                f"• HONEST `{hon['pnl_bp']:+.2f} bp` EV `{hon['ev_bp']:+.2f}` n={hon['total_trades']}\n"
                                f"• OPT `{opt['pnl_bp']:+.2f} bp` EV `{opt['ev_bp']:+.2f}` n={opt['total_trades']}\n"
                                f"• Δ pnl `{cmp['delta_pnl_bp']:+.2f}` · Δ trades `{cmp['delta_trades']}`"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "Fill 内訳",
                            "value": (
                                f"queue={self.paper.queue_fills} · head_cross={self.paper.head_cross_fills} · "
                                f"rtt={self.paper.rtt_fills} · blocked_cross={self.paper.blocked_cross}"
                            ),
                            "inline": False,
                        },
                    ],
                    "footer": {"text": f"Antigravity Quants · CSR-635 HONEST · {m['ts_jst']}"},
                }
            ],
        }
        try:
            req = urllib.request.Request(
                DISCORD_WEBHOOK_URL,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                _log(f"[DISCORD] {kind} report sent (HTTP {resp.status})")
        except Exception as exc:
            _log(f"[DISCORD] Warning: Failed to send report: {exc}")

    def run(self) -> int:
        _log("=== WOBIMM HONEST DryRun START (CSR-635 · WIRE=NO · queue+RTT) ===")
        _log(f"Market source: {self.market_source} | RTT={CANCEL_RTT_SEC:.2f}s | Report :{REPORT_MINUTE:02d}")
        PID_PATH.write_text(f"{os.getpid()}\n", encoding="utf-8")
        self.feed.start()
        self.save_state()
        self.send_discord_report("start")
        last_snap = None
        try:
            while self.running:
                if STOP_FLAG.exists():
                    _log("STOP flag present — exiting")
                    break
                now = time.time()
                try:
                    snap = self.feed.get(timeout=self.interval_sec)
                except Exception:
                    time.sleep(self.interval_sec)
                    continue
                if snap is not None:
                    last_snap = snap
                if last_snap is None:
                    time.sleep(0.2)
                    continue
                if not getattr(last_snap, "best_bid", None) or not getattr(last_snap, "best_ask", None):
                    time.sleep(0.1)
                    continue
                self._tick(last_snap, now)
                if now - self.last_state_save >= 10.0:
                    self.save_state()
                jst_now = datetime.now(JST)
                current_hour = jst_now.hour
                if current_hour != self.last_reported_hour and jst_now.minute >= REPORT_MINUTE:
                    self.send_discord_report("hourly")
                    self.last_reported_hour = current_hour
                    self.last_report = now
                elif now - self.last_report >= self.report_interval_sec:
                    self.send_discord_report("hourly")
                    self.last_reported_hour = current_hour
                    self.last_report = now
                time.sleep(self.interval_sec)
        except KeyboardInterrupt:
            _log("Stopped by operator (SIGINT)")
        except Exception as exc:
            _log(f"Fatal loop exception: {exc}")
            import traceback
            traceback.print_exc()
            return 1
        finally:
            self.send_discord_report("final")
            self.save_state()
            try:
                self.feed.stop()
            except Exception:
                pass
            if self.exec_fp:
                try:
                    self.exec_fp.close()
                except Exception:
                    pass
            if PID_PATH.exists():
                PID_PATH.unlink(missing_ok=True)
            _log("=== WOBIMM HONEST DryRun STOPPED ===")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="WOBIMM HONEST DryRun (CSR-635 · WIRE=NO)")
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--report-interval", type=float, default=3600.0)
    parser.add_argument("--source", type=str, default="shared_feeder")
    args = parser.parse_args()
    runner = WOBIMMHonestDryRun(
        interval_sec=args.interval,
        report_interval_sec=args.report_interval,
        market_source=args.source,
    )

    def _sig_handler(signum, _frame):
        _log(f"signal {signum} — stop")
        runner.running = False

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)
    return runner.run()


if __name__ == "__main__":
    raise SystemExit(main())
