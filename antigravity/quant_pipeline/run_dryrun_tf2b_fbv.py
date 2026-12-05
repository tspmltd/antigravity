#!/usr/bin/env python3
"""TF2B_FBV Dry-Run — TF2BP Baseline + Fake Breakout Veto Bypass (Liquidity Truth).

DRYRUN only · WIRE=NO · ENABLE_REAL_TRADING untouched.
Paired observation:
  - TF2BP_CTRL: frozen baseline (no FakeBO gate)
  - TF2B_FBV:   same baseline entry, but FakeBO veto + LiquidityTruth bypass

Discord: periodic multicast report.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.event_bus import EventBus  # noqa: E402
from antigravity.quant_pipeline.feeder_board_source import (  # noqa: E402
    FeederBoardSource,
    resolve_market_source,
    SOURCE_SHARED,
)
from antigravity.quant_pipeline.ingestion import MarketDataIngestion, LiveBoardFeed  # noqa: E402
from antigravity.quant_pipeline.liquidity_truth_layer import LiquidityTruthLayer  # noqa: E402
from antigravity.quant_pipeline.parquet_logger import ParquetBatchLogger  # noqa: E402
from antigravity.quant_pipeline.quant_discord_notifier import QuantDiscordNotifier  # noqa: E402
from antigravity.strategies.tf2bp_strategy import TF2BPStrategy  # noqa: E402

JST = timezone(timedelta(hours=9))
OUT = AG / "data" / "mm_research" / "tf2b_fbv_dryrun"
STATE_PATH = AG / "data" / "dryrun_tf2b_fbv_state.json"
PID_PATH = AG / "data" / "dryrun_tf2b_fbv.pid"
LOG_PATH = AG / "logs" / "dryrun_tf2b_fbv.log"
AUDIT_PATH = OUT / "audit.jsonl"
SPECIMEN_PATH = OUT / "bypass_specimens.jsonl"
CONFIG_PATH = AG / "configs" / "umm_tf2bp_config.json"
STOP_FLAG = AG / "data" / "TF2B_FBV_DRYRUN_STOP.flag"
HORIZONS_S = (5, 10, 20, 30)


def _jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _iso() -> str:
    return datetime.now(JST).isoformat(timespec="seconds")


def _append_audit(row: Dict[str, Any]) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with AUDIT_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _log(msg: str) -> None:
    line = f"[{_jst()}] {msg}"
    print(line, flush=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def _load_tf2bp_cfg() -> Dict[str, Any]:
    if CONFIG_PATH.exists():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            return dict(data.get("tf2bp_config") or {})
        except Exception:
            pass
    return {}


class Tf2bFbvDryRun:
    def __init__(
        self,
        *,
        symbol: str = "FX_BTC_JPY",
        interval_sec: float = 1.0,
        report_interval_sec: float = 900.0,
        market_source: str = "shared_feeder",
    ):
        self.symbol = symbol
        self.interval_sec = float(interval_sec)
        self.report_interval_sec = float(report_interval_sec)
        self.market_source = resolve_market_source(market_source)
        self.running = True
        self.t0 = time.time()
        self.last_report = self.t0
        self.last_state_save = 0.0

        cfg = _load_tf2bp_cfg()
        self.ctrl = TF2BPStrategy(cfg)
        self.fbv = TF2BPStrategy(cfg)
        self.truth = LiquidityTruthLayer(
            cushion_core_min=21.0,
            adverse_taker_max=0.20,
            penetration_max=3.0,
            sma30_min=-0.08,
        )
        self.notifier = QuantDiscordNotifier()
        self.bus = EventBus()
        self.logger = ParquetBatchLogger(flush_interval_sec=60.0, batch_size=200)
        self.ingestion = MarketDataIngestion(self.bus, self.logger, product_code=symbol)
        self.feed: Any = None
        if self.market_source == SOURCE_SHARED:
            self.feed = FeederBoardSource(self.ingestion)
        else:
            self.feed = LiveBoardFeed(self.ingestion, product_code=symbol)

        # net_drift history for sma30: (ts, refill-cancel)
        self._drift: Deque[Tuple[float, float]] = deque(maxlen=4000)
        # (ts, refill, cancel) for refill_persistence after bypass
        self._rc: Deque[Tuple[float, float, float]] = deque(maxlen=8000)
        # online Momentum Truth specimen (修繕1/2) — one open bypass path at a time
        self._pending_bypass: Optional[Dict[str, Any]] = None

        self.stats = {
            "signals": 0,
            "entries_ctrl": 0,
            "entries_fbv": 0,
            "fakebo_hits": 0,
            "veto_held": 0,
            "bypass_allowed": 0,
            "exits_ctrl": 0,
            "exits_fbv": 0,
            "specimens_finalized": 0,
        }

    def stop(self, *_args) -> None:
        self.running = False

    def _sma30(self, now: float) -> float:
        vals = [v for t, v in self._drift if now - t <= 30.0]
        if not vals:
            return 0.0
        return float(sum(vals) / len(vals))

    def _fake_breakout(self, snap) -> bool:
        cancel = float(getattr(snap, "cancel_rate", 0.0) or 0.0)
        agg = float(getattr(snap, "taker_aggressiveness", 0.0) or 0.0)
        return bool(cancel >= 0.55 and agg < 0.15)

    def _refill_persistence(self, t0: float, t1: float) -> float:
        rows = [r for r in self._rc if t0 <= r[0] <= t1]
        if not rows:
            return 0.0
        ok = sum(1 for _, refill, cancel in rows if refill >= cancel)
        return float(ok / len(rows))

    def _snap_feat(self, snap, side: str, entry_px: float, entry_ts: float, now: float) -> Dict[str, Any]:
        mid = float(snap.mid_price or 0.0)
        if side == "buy":
            ret = (mid - entry_px) / entry_px * 1e4 if entry_px else 0.0
            taker = float(getattr(snap, "taker_volume_ask", 0.0) or 0.0)
        else:
            ret = (entry_px - mid) / entry_px * 1e4 if entry_px else 0.0
            taker = float(getattr(snap, "taker_volume_bid", 0.0) or 0.0)
        return {
            "ts": _iso(),
            "mid": mid,
            "return_bp": round(ret, 4),
            "micro_dev": round(float(getattr(snap, "micro_dev", 0.0) or 0.0), 6),
            "imbalance": round(float(getattr(snap, "imbalance", 0.0) or 0.0), 6),
            "sma30": round(self._sma30(now), 4),
            "taker_volume": round(taker, 6),
            "refill_persistence": round(self._refill_persistence(entry_ts, now), 4),
        }

    def _deltas_from_horizons(self, horizons: Dict[str, Any]) -> Dict[str, Any]:
        h5 = horizons.get("5") or {}
        h10 = horizons.get("10") or {}
        h20 = horizons.get("20") or {}

        def d(a, b, key):
            if not a or not b or a.get(key) is None or b.get(key) is None:
                return None
            return round(float(b[key]) - float(a[key]), 6)

        return {
            "delta_sma30_10s": d(h5, h10, "sma30"),
            "delta_sma30_20s": d(h5, h20, "sma30"),
            "delta_refill_10s": d(h5, h10, "refill_persistence"),
            "delta_refill_20s": d(h5, h20, "refill_persistence"),
            "delta_micro_dev_20s": d(h5, h20, "micro_dev"),
        }

    def _open_bypass_specimen(self, side: str, price: float, now: float, truth: Any, snap) -> None:
        self._pending_bypass = {
            "id": f"BYPASS_{int(now)}",
            "opened_ts": _iso(),
            "entry_ts_unix": now,
            "side": side,
            "entry_price": float(price),
            "truth": {
                "cluster": getattr(truth, "cluster_type", None),
                "survivor_core": getattr(truth, "survivor_core", None),
                "metrics": getattr(truth, "metrics", None),
            },
            "fakebo": {
                "cancel_rate": float(getattr(snap, "cancel_rate", 0.0) or 0.0),
                "taker_aggressiveness": float(getattr(snap, "taker_aggressiveness", 0.0) or 0.0),
            },
            "horizons": {},
            "finalized": False,
        }

    def _update_bypass_specimen(self, snap, now: float) -> None:
        p = self._pending_bypass
        if not p or p.get("finalized"):
            return
        entry_ts = float(p["entry_ts_unix"])
        age = now - entry_ts
        for h in HORIZONS_S:
            key = str(h)
            if key in p["horizons"]:
                continue
            if age + 0.25 >= float(h):
                p["horizons"][key] = self._snap_feat(
                    snap, str(p["side"]), float(p["entry_price"]), entry_ts, now
                )

    def _finalize_bypass_specimen(self, pnl_bp: float, exit_reason: str, exit_fill: float) -> None:
        p = self._pending_bypass
        if not p:
            return
        p["final_pnl_bp"] = float(pnl_bp)
        p["exit_reason"] = str(exit_reason)
        p["exit_fill"] = float(exit_fill)
        p["exit_ts"] = _iso()
        p["label"] = "GOOD_BYPASS" if float(pnl_bp) > 0 else "BAD_BYPASS"
        p["deltas"] = self._deltas_from_horizons(p.get("horizons") or {})
        p["finalized"] = True
        OUT.mkdir(parents=True, exist_ok=True)
        with SPECIMEN_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
        self.stats["specimens_finalized"] = int(self.stats.get("specimens_finalized") or 0) + 1
        _append_audit({"event": "BYPASS_SPECIMEN", "ts": _iso(), "data": {
            "id": p.get("id"), "label": p.get("label"), "final_pnl_bp": p.get("final_pnl_bp"),
            "deltas": p.get("deltas"), "horizons": p.get("horizons"),
        }})
        _log(
            f"[SPECIMEN] {p.get('label')} pnl={float(pnl_bp):+.2f}bp "
            f"Δsma30_20={ (p.get('deltas') or {}).get('delta_sma30_20s') } "
            f"Δrefill_20={ (p.get('deltas') or {}).get('delta_refill_20s') }"
        )
        self._pending_bypass = None

    def _truth_for_side(self, snap, side: str, now: float):
        if side == "buy":
            cushion = float(getattr(snap, "total_bid_depth", 0.0) or snap.bid_depth_1 or 0.0)
            adverse = float(snap.taker_volume_ask or 0.0)
            d1 = float(snap.bid_depth_1 or 0.0)
        else:
            cushion = float(getattr(snap, "total_ask_depth", 0.0) or snap.ask_depth_1 or 0.0)
            adverse = float(snap.taker_volume_bid or 0.0)
            d1 = float(snap.ask_depth_1 or 0.0)
        pen = adverse / (d1 + 1e-5)
        return self.truth.evaluate(
            cushion_btc=cushion,
            adverse_taker_btc=adverse,
            penetration=pen,
            sma30=self._sma30(now),
            bid_depth_1=d1,
        )

    def _apply_action(self, name: str, strat: TF2BPStrategy, res: Dict[str, Any], snap, now: float) -> None:
        action = res.get("action", "hold")
        if action in ("buy", "sell") and not strat.position_side:
            if name == "TF2B_FBV":
                self.stats["signals"] += 1
                fake = self._fake_breakout(snap)
                if fake:
                    self.stats["fakebo_hits"] += 1
                    v = self._truth_for_side(snap, action, now)
                    if not v.should_bypass_veto:
                        self.stats["veto_held"] += 1
                        _append_audit(
                            {
                                "event": "FAKEBO_VETO_HELD",
                                "ts": _iso(),
                                "data": {
                                    "side": action,
                                    "cluster": v.cluster_type,
                                    "metrics": v.metrics,
                                    "reason": res.get("reason"),
                                },
                            }
                        )
                        return
                    self.stats["bypass_allowed"] += 1
                    _append_audit(
                        {
                            "event": "FAKEBO_VETO_BYPASS",
                            "ts": _iso(),
                            "data": {
                                "side": action,
                                "cluster": v.cluster_type,
                                "metrics": v.metrics,
                                "reason": res.get("reason"),
                            },
                        }
                    )
                    res = dict(res)
                    res["reason"] = f"{res.get('reason')} [FBV_BYPASS:{v.cluster_type}]"
                    res["_fbv_bypass_truth"] = v
            fill = float(res.get("entry_price") or snap.mid_price)
            strat.record_trade(action, fill, 0.0, mid_price=float(snap.mid_price or fill))
            if name == "TF2B_FBV":
                self.stats["entries_fbv"] += 1
                if res.get("_fbv_bypass_truth") is not None:
                    self._open_bypass_specimen(
                        action, fill, now, res["_fbv_bypass_truth"], snap
                    )
            else:
                self.stats["entries_ctrl"] += 1
            _append_audit(
                {
                    "event": "ENTRY",
                    "ts": _iso(),
                    "data": {"lane": name, "side": action, "price": fill, "reason": res.get("reason")},
                }
            )
            _log(f"[{name}] ENTRY {action.upper()} @ {fill:,.0f} ({res.get('reason')})")
        elif action in ("exit", "cancel") and strat.position_side:
            fill = float(snap.mid_price or 0.0)
            pnl = float(res.get("pnl") or res.get("expected_pnl") or 0.0)
            reason = str(res.get("reason") or action)
            strat.record_trade(action, fill, pnl, mid_price=float(snap.mid_price or fill))
            if name == "TF2B_FBV":
                self.stats["exits_fbv"] += 1
            else:
                self.stats["exits_ctrl"] += 1
            last = strat.trades_history[-1] if strat.trades_history else {}
            _append_audit(
                {
                    "event": "EXIT",
                    "ts": _iso(),
                    "data": {
                        "lane": name,
                        "reason": reason,
                        "pnl_bp": last.get("pnl_bp"),
                        "pnl_jpy": last.get("pnl_jpy"),
                        "fill_price": fill,
                    },
                }
            )
            _log(f"[{name}] EXIT {reason} pnl={float(last.get('pnl_bp') or 0):+.2f}bp")
            if name == "TF2B_FBV" and self._pending_bypass is not None:
                self._finalize_bypass_specimen(
                    float(last.get("pnl_bp") or 0.0), reason, fill
                )

    def _tick_pair(self, snap, now: float) -> None:
        cancel = float(getattr(snap, "cancel_rate", 0.0) or 0.0)
        refill = float(getattr(snap, "refill_rate", 0.0) or 0.0)
        self._drift.append((now, refill - cancel))
        self._rc.append((now, refill, cancel))

        common = dict(
            mid_price=float(snap.mid_price or 0.0),
            best_bid=float(snap.best_bid or 0.0),
            best_ask=float(snap.best_ask or 0.0),
            taker_vol_bid=float(snap.taker_volume_bid or 0.0),
            taker_vol_ask=float(snap.taker_volume_ask or 0.0),
            bid_depth_1=float(snap.bid_depth_1 or 0.0),
            ask_depth_1=float(snap.ask_depth_1 or 0.0),
            now=now,
        )

        for name, strat in (("TF2BP_CTRL", self.ctrl), ("TF2B_FBV", self.fbv)):
            res = strat.on_tick(**common)
            self._apply_action(name, strat, res, snap, now)
        self._update_bypass_specimen(snap, now)

    def metrics(self) -> Dict[str, Any]:
        def _lane(strat: TF2BPStrategy) -> Dict[str, Any]:
            n = int(strat.total_trades)
            wr = (strat.win_trades / n) if n else 0.0
            ev = (strat.total_pnl_bp / n) if n else 0.0
            return {
                "trades": n,
                "wins": int(strat.win_trades),
                "win_rate": round(wr, 4),
                "pnl_bp": round(float(strat.total_pnl_bp), 4),
                "pnl_jpy": round(float(strat.total_pnl), 2),
                "ev_bp": round(ev, 4),
                "position": strat.position_side or "FLAT",
            }

        ctrl = _lane(self.ctrl)
        fbv = _lane(self.fbv)
        return {
            "ts_jst": _jst(),
            "elapsed_hours": round((time.time() - self.t0) / 3600.0, 3),
            "market_source": self.market_source,
            "wire": "NO",
            "lane": "TF2B_FBV",
            "TF2BP_CTRL": ctrl,
            "TF2B_FBV": fbv,
            "delta_pnl_bp": round(fbv["pnl_bp"] - ctrl["pnl_bp"], 4),
            "delta_ev_bp": round(fbv["ev_bp"] - ctrl["ev_bp"], 4),
            "gate": dict(self.stats),
            "collect": {
                "target_n_bypass": 30,
                "bypass_allowed": int(self.stats.get("bypass_allowed") or 0),
                "specimens_finalized": int(self.stats.get("specimens_finalized") or 0),
                "gate_impl_allowed": False,
                "note": "修繕4 gate forbidden until n>=30",
            },
            "truth_thresholds": {
                "cushion_core_min": self.truth.cushion_core_min,
                "adverse_taker_max": self.truth.adverse_taker_max,
                "penetration_max": self.truth.penetration_max,
                "sma30_min": self.truth.sma30_min,
            },
        }

    def save_state(self) -> None:
        m = self.metrics()
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(m, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, STATE_PATH)
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "LANE_LOCK.json").write_text(
            json.dumps(
                {
                    "lane": "TF2B_FBV",
                    "status": "RUNNING" if self.running else "STOPPED",
                    "wire": "NO",
                    "started_jst": datetime.fromtimestamp(self.t0, JST).strftime("%Y-%m-%d %H:%M:%S JST"),
                    "pid": os.getpid(),
                    "metrics": m,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    def report(self, *, kind: str = "periodic") -> None:
        m = self.metrics()
        try:
            self.notifier.post_tf2b_fbv_dryrun(m, kind=kind)
        except Exception as exc:
            _log(f"discord warn: {exc}")
        _append_audit({"event": "REPORT", "ts": _iso(), "data": m})
        _log(
            f"[REPORT/{kind}] FBV pnl={m['TF2B_FBV']['pnl_bp']:+.2f}bp "
            f"CTRL={m['TF2BP_CTRL']['pnl_bp']:+.2f}bp Δ={m['delta_pnl_bp']:+.2f} "
            f"bypass={m['gate']['bypass_allowed']} veto={m['gate']['veto_held']}"
        )

    def run(self) -> int:
        OUT.mkdir(parents=True, exist_ok=True)
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        signal.signal(signal.SIGINT, self.stop)
        signal.signal(signal.SIGTERM, self.stop)

        _log(
            f"START TF2B_FBV dryrun source={self.market_source} "
            f"report={self.report_interval_sec}s WIRE=NO"
        )
        self.feed.start()
        self.report(kind="start")
        last_snap = None
        try:
            while self.running:
                if STOP_FLAG.exists():
                    _log("stop_flag")
                    break
                now = time.time()
                snap = None
                if isinstance(self.feed, FeederBoardSource):
                    snap = self.feed.get(timeout=self.interval_sec)
                else:
                    # LiveBoardFeed path: poll via ingestion if available
                    try:
                        snap = self.feed.get(timeout=self.interval_sec)  # type: ignore[attr-defined]
                    except Exception:
                        time.sleep(self.interval_sec)
                        continue
                if snap is not None:
                    last_snap = snap
                if last_snap is None:
                    time.sleep(0.2)
                    continue
                if not (last_snap.best_bid and last_snap.best_ask and last_snap.best_bid < last_snap.best_ask):
                    time.sleep(0.2)
                    continue
                self._tick_pair(last_snap, now)
                if now - self.last_state_save >= 10.0:
                    self.save_state()
                    self.last_state_save = now
                if now - self.last_report >= self.report_interval_sec:
                    self.report(kind="periodic")
                    self.last_report = now
                time.sleep(0.05)
        finally:
            try:
                self.feed.stop()
            except Exception:
                pass
            self.running = False
            self.save_state()
            self.report(kind="final")
            if PID_PATH.exists():
                try:
                    PID_PATH.unlink()
                except Exception:
                    pass
            lock = OUT / "LANE_LOCK.json"
            if lock.exists():
                try:
                    d = json.loads(lock.read_text(encoding="utf-8"))
                    d["status"] = "STOPPED"
                    d["stopped_jst"] = _jst()
                    lock.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                except Exception:
                    pass
            _log("STOPPED TF2B_FBV dryrun")
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="TF2B_FBV Dry-Run (FakeBO Veto Bypass)")
    ap.add_argument("--symbol", default="FX_BTC_JPY")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--report-interval", type=float, default=900.0)
    ap.add_argument("--market-source", default=os.environ.get("MARKET_SOURCE", "shared_feeder"))
    args = ap.parse_args()
    # refuse duplicate
    me = os.getpid()
    needle = "antigravity.quant_pipeline.run_dryrun_tf2b_fbv"
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
        except OSError:
            continue
        if needle in cmd and "python" in cmd:
            print(f"REFUSE: already running pid={pid}", file=sys.stderr)
            return 2
    os.environ["ENABLE_REAL_TRADING"] = "false"
    runner = Tf2bFbvDryRun(
        symbol=args.symbol,
        interval_sec=args.interval,
        report_interval_sec=args.report_interval,
        market_source=args.market_source,
    )
    return runner.run()


if __name__ == "__main__":
    raise SystemExit(main())
