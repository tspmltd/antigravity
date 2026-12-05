#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WOBIMM4x2_PROT LIVE — Unified DRYRUN parity chassis (single-strategy).

Entry/exit/PROT from run_unified_dryrun_platform.decide_strategy for
WOBIMM4x2_PROT only. LIMIT posts; maker-clamped for entry/TP/RESTING;
emergency PROT_CAP / PROT_TIMEOUT / SL use deep-cross LIMIT (never MARKET).
Lot ≤ 0.001 BTC · FX_BTC_JPY.

Cycle-1 exec paths (EXEC_CYCLE_001_PARITY_SYNC):
  2A decide_wobimm4x2_prot — MIN_HOLD / TP_RESTING removed
  2B _deep_cross_limit_px + _post_emergency_deep_cross — SL/PROT
  2C _post entry same-side — no reprice (PULL-only lifecycle)

REAL requires:
  GO_WOBIMM_LIVE.flag status=ACTIVE + strategy=WOBIMM4x2_PROT
  CONFIRM_GO=WOBIMM_LIVE · ENABLE_REAL_TRADING=true · --real --confirm-go WOBIMM
  WOBIMM_LIVE_STOP.flag absent · collateral >= MIN_COLLATERAL_JPY
AUTO_APPLY_LIVE stays false (never written true by this module).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from core.bitflyer_client import BitFlyerClient, OrderSubmitUnknownError  # noqa: E402

from antigravity.quant_pipeline.event_bus import EventBus  # noqa: E402
from antigravity.quant_pipeline.feeder_board_source import (  # noqa: E402
    FeederBoardSource,
    SOURCE_SHARED,
    resolve_market_source,
)
from antigravity.quant_pipeline.ingestion import LiveBoardFeed, MarketDataIngestion  # noqa: E402
from antigravity.quant_pipeline.live_discord import (  # noqa: E402
    live_discord_webhook_url,
    post_live_discord,
)
from antigravity.quant_pipeline.parquet_logger import ParquetBatchLogger  # noqa: E402
from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
    WOBIDirectionalEngine3,
)
from antigravity.quant_pipeline.run_wobimm_live import (  # noqa: E402
    _foreign_pids,
    _parse_venue_net,
    public_maker_fill,
)

JST = timezone(timedelta(hours=9))
PRODUCT = "FX_BTC_JPY"
STRATEGY = "WOBIMM4x2_PROT"
SIZE_BTC = 0.001
MAX_INV_BTC = 0.001
REPRICE_TICK_JPY = 1.0
REPRICE_BP = 1.0
ENTRY_REPRICE_COOLDOWN_SEC = 6.0  # Cycle-1 default; whitelist 2.0–10.0 via live_exec_params.json
TP_BP = 1.5  # Unified DRYRUN TP threshold
MIN_HOLD_SEC = 0.0  # Cycle-1 default; whitelist 0.0–15.0
USE_FIXED_TP_RESTING = False  # Cycle-1: dynamic bb/ba TP
EMERGENCY_CROSS_TICKS = 3  # Cycle-1 deep-cross LIMIT ticks (whitelist 1–5; never MARKET)
EXACT_FLAT_EPS = 1e-7
INV_EPS = 1e-6  # inventory / entry-gate epsilon (Cycle-2 lock)
PARAMS_PATH = AG / "data" / "live_exec_params.json"
PARAMS_RELOAD_SEC = 5.0
CONFIRM_TOKEN = "WOBIMM"
CONFIRM_ENV = "WOBIMM_LIVE"
NEEDLE = "antigravity.quant_pipeline.run_wobimm4x2_prot_live"
FOREIGN_NEEDLES = (
    "antigravity.quant_pipeline.run_wobimm_live",
    "antigravity.quant_pipeline.run_wobimm5_live",
    "antigravity.quant_pipeline.run_tf2b_wobi3_live",
    "antigravity.quant_pipeline.run_ms1_wobi_live",
    "antigravity.quant_pipeline.run_peg2b_live_trial",
    "antigravity.quant_pipeline.run_micro_live_soak_csr574",
)

OUT = AG / "data" / "mm_research" / "wobimm4x2_prot_live"
STATE_PATH = AG / "data" / "wobimm4x2_prot_live_state.json"
PID_PATH = AG / "data" / "wobimm4x2_prot_live.pid"
STOP_FLAG = AG / "data" / "WOBIMM_LIVE_STOP.flag"
GO_FLAG = AG / "data" / "GO_WOBIMM_LIVE.flag"
LEDGER_PATH = OUT / "paired_ledger.jsonl"
AUDIT_PATH = OUT / "audit.jsonl"
FEEDER_LATEST = AG / "data" / "market_feeder" / "latest.json"
FEEDER_EXECS = AG / "data" / "market_feeder" / "executions.jsonl"


def load_live_exec_params(path: Path = PARAMS_PATH) -> Dict[str, Any]:
    """Load whitelist exec params; hard-locks enforced in-process."""
    defaults = {
        "min_hold_sec": float(MIN_HOLD_SEC),
        "use_fixed_tp_resting": bool(USE_FIXED_TP_RESTING),
        "emergency_cross_ticks": int(EMERGENCY_CROSS_TICKS),
        "entry_reprice_cooldown_sec": float(ENTRY_REPRICE_COOLDOWN_SEC),
    }
    if not path.exists():
        return defaults
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        wl = obj.get("whitelist") or {}
        mh = float(wl.get("min_hold_sec", defaults["min_hold_sec"]))
        ticks = int(wl.get("emergency_cross_ticks", defaults["emergency_cross_ticks"]))
        cd = float(
            wl.get(
                "entry_reprice_cooldown_sec",
                defaults["entry_reprice_cooldown_sec"],
            )
        )
        return {
            "min_hold_sec": max(0.0, min(15.0, mh)),
            "use_fixed_tp_resting": bool(
                wl.get("use_fixed_tp_resting", defaults["use_fixed_tp_resting"])
            ),
            "emergency_cross_ticks": max(1, min(5, ticks)),
            "entry_reprice_cooldown_sec": max(2.0, min(10.0, cd)),
            "cycle_id": obj.get("cycle_id"),
        }
    except Exception as exc:
        _log(f"[{STRATEGY}] PARAMS_LOAD_ERR {exc}")
        return defaults

POS_POLL_SEC = 15.0
POS_POLL_ACTIVE_SEC = 4.0  # in-position poll; must not starve EXIT order slot
COLLATERAL_POLL_SEC = 30.0
MIN_ORDER_INTERVAL_SEC = 2.0  # POST/cancel only — polls use last_poll_ts
MIN_POLL_INTERVAL_SEC = 0.5  # soft floor between read-only GETs
EXIT_ORDER_WAIT_SEC = 0.5  # EXIT/risk-close: wait for order slot, never silent-drop
MIN_COLLATERAL_JPY = 2000.0
STOP_PNL_JPY = -300.0
STOP_PNL_BP = -80.0
STOP_CONSEC_LOSS = 8  # was 4; DRYRUN n=3302 max streak=10, ge4 episodes=69
MAX_API_ERRORS = 8
OPTIMISTIC_FILL_SOURCES = frozenset({"BOOK_CROSS", "BOARD_TRADE"})
AUTO_APPLY_LIVE = False  # hard lock — never promote other strategies
assert AUTO_APPLY_LIVE is False


@dataclass
class PosState:
    side: str  # BUY | SELL
    entry_price: float
    entry_time: float
    adverse_warned: bool = False
    adverse_warn_t: float = 0.0
    mfe_bp: float = 0.0


def _iso() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _log(msg: str) -> None:
    print(f"[{_iso()}] {msg}", flush=True)


def _append(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _write_json(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _clamp_maker(side: str, px: float, bb: float, ba: float) -> Optional[float]:
    """Return maker-safe LIMIT price or None if book invalid."""
    if bb <= 0 or ba <= 0 or ba <= bb:
        return None
    side_u = side.upper()
    if side_u == "BUY":
        return float(min(int(round(px)), int(bb)))
    if side_u == "SELL":
        return float(max(int(round(px)), int(ba)))
    return None


def _tp_limit_px(pos: PosState, bb: float, ba: float) -> float:
    """Fixed +TP_BP park (only when use_fixed_tp_resting=True)."""
    if pos.side == "BUY":
        raw = float(pos.entry_price) * (1.0 + TP_BP * 1e-4)
        return float(max(int(round(raw)), int(ba))) if ba > 0 else float(int(round(raw)))
    raw = float(pos.entry_price) * (1.0 - TP_BP * 1e-4)
    return float(min(int(round(raw)), int(bb))) if bb > 0 else float(int(round(raw)))


def _deep_cross_limit_px(
    side: str,
    bb: float,
    ba: float,
    *,
    ticks: int = EMERGENCY_CROSS_TICKS,
) -> Optional[float]:
    """Deep-cross LIMIT beyond touch (still LIMIT, never MARKET).

    SELL below best bid / BUY above best ask to raise fill probability.
    """
    if bb <= 0 or ba <= 0 or ba <= bb:
        return None
    side_u = side.upper()
    t = max(1, min(5, int(ticks)))
    if side_u == "SELL":
        return float(int(bb) - t)
    if side_u == "BUY":
        return float(int(ba) + t)
    return None


def decide_wobimm4x2_prot(
    *,
    pos: Optional[PosState],
    now: float,
    mid: float,
    bb: float,
    ba: float,
    wobi: float,
    ofi: float,
    micro_skew_bp: float,
    l1_ratio: float,
    tb_200ms: float,
    ta_200ms: float,
    min_hold_sec: float = MIN_HOLD_SEC,
    tp_bp: float = TP_BP,
    use_fixed_tp_resting: bool = USE_FIXED_TP_RESTING,
) -> Tuple[Optional[str], Optional[float], str, bool]:
    """Parity with Unified DRYRUN WOBIMM4x2_PROT (+ optional bounded min-hold).

    Returns (side, price, reason, emergency_touch).
    emergency_touch=True → deep-cross LIMIT path; else maker-clamp.
    """
    if pos is not None:
        age = now - pos.entry_time
        if pos.side == "BUY":
            ret_bp = ((mid - pos.entry_price) / pos.entry_price * 1e4) if pos.entry_price > 0 else 0.0
        else:
            ret_bp = ((pos.entry_price - mid) / pos.entry_price * 1e4) if pos.entry_price > 0 else 0.0
        pos.mfe_bp = max(float(pos.mfe_bp), float(ret_bp))

        if ret_bp >= float(tp_bp):
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            return exit_side, exit_px, f"TP (ret={ret_bp:+.2f}bp age={age:.1f}s)", False

        # PROT triple-confluence + CAP / TIMEOUT / RESTING_LOCK
        if not pos.adverse_warned:
            if pos.side == "BUY":
                if micro_skew_bp <= -0.40 and l1_ratio <= 0.15 and ta_200ms >= 0.008:
                    pos.adverse_warned = True
                    pos.adverse_warn_t = now
            else:
                if micro_skew_bp >= 0.40 and l1_ratio >= 0.85 and tb_200ms >= 0.008:
                    pos.adverse_warned = True
                    pos.adverse_warn_t = now

        if pos.adverse_warned:
            warn_age = now - pos.adverse_warn_t
            if ret_bp <= -3.5:
                exit_side = "SELL" if pos.side == "BUY" else "BUY"
                exit_px = bb if exit_side == "SELL" else ba
                return (
                    exit_side,
                    exit_px,
                    f"PROT_CAP_EXIT (ret={ret_bp:+.2f}bp warn_age={warn_age:.1f}s)",
                    True,
                )
            if warn_age >= 2.0 and ret_bp <= -2.0:
                exit_side = "SELL" if pos.side == "BUY" else "BUY"
                exit_px = bb if exit_side == "SELL" else ba
                return (
                    exit_side,
                    exit_px,
                    f"PROT_TIMEOUT_EXIT (ret={ret_bp:+.2f}bp)",
                    True,
                )
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            return exit_side, exit_px, "PROT_RESTING_LOCK", False

        if ret_bp <= -4.0 or age >= 90.0:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = bb if exit_side == "SELL" else ba
            return exit_side, exit_px, f"SL (ret={ret_bp:+.2f}bp age={age:.1f}s)", True

        # Bounded optional min-hold + fixed TP park (whitelist; Cycle-1 off)
        if bool(use_fixed_tp_resting) and float(min_hold_sec) > 0 and age < float(min_hold_sec):
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = _tp_limit_px(pos, bb, ba)
            return (
                exit_side,
                exit_px,
                f"TP_RESTING (age={age:.1f}s<{float(min_hold_sec):.0f}s ret={ret_bp:+.2f}bp)",
                False,
            )

        if age >= 25.0 and (
            (pos.side == "BUY" and ofi < -0.10) or (pos.side == "SELL" and ofi > 0.10)
        ):
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            return exit_side, exit_px, f"SOFT_EXIT (ret={ret_bp:+.2f}bp age={age:.1f}s)", False

        # Cycle-2: suppress RESTING_EXIT (micro-loss cut) until min_hold_sec.
        # TP / SL / PROT above always pass at age=0.
        if float(min_hold_sec) > 0.0 and age < float(min_hold_sec):
            return (
                None,
                None,
                f"HOLD (age={age:.1f}s<{float(min_hold_sec):.1f}s ret={ret_bp:+.2f}bp)",
                False,
            )

        exit_side = "SELL" if pos.side == "BUY" else "BUY"
        exit_px = ba if exit_side == "SELL" else bb
        return exit_side, exit_px, "RESTING_EXIT", False

    # Entry — WOBIMM4x2
    if wobi >= 0.20 and ofi >= 0.0:
        return "BUY", bb, "WOBIMM4x2_BUY", False
    if wobi <= -0.20 and ofi <= 0.0:
        return "SELL", ba, "WOBIMM4x2_SELL", False
    return None, None, "PULL", False


def refuse_real_gates(confirm_go: str) -> Optional[str]:
    if confirm_go != CONFIRM_TOKEN:
        return f"REFUSE: --confirm-go must be {CONFIRM_TOKEN}"
    if os.environ.get("CONFIRM_GO") != CONFIRM_ENV:
        return f"REFUSE: set CONFIRM_GO={CONFIRM_ENV}"
    if os.environ.get("ENABLE_REAL_TRADING", "false").lower() != "true":
        return "REFUSE: ENABLE_REAL_TRADING is not true"
    if os.environ.get("AUTO_APPLY_LIVE", "false").lower() in ("1", "true", "yes"):
        return "REFUSE: AUTO_APPLY_LIVE must remain false"
    if STOP_FLAG.exists():
        return f"REFUSE: STOP flag present ({STOP_FLAG})"
    if not GO_FLAG.exists():
        return f"REFUSE: {GO_FLAG} missing"
    try:
        txt = GO_FLAG.read_text(encoding="utf-8")
    except Exception as exc:
        return f"REFUSE: cannot read GO flag: {exc}"
    if "status=ACTIVE" not in txt:
        return f"REFUSE: {GO_FLAG} is not status=ACTIVE"
    if f"strategy={STRATEGY}" not in txt:
        return f"REFUSE: GO flag strategy must be {STRATEGY}"
    live_strat = os.environ.get("LIVE_STRATEGY", STRATEGY)
    if live_strat != STRATEGY:
        return f"REFUSE: LIVE_STRATEGY={live_strat} != {STRATEGY}"
    return None


def refuse_size(size: float) -> Optional[str]:
    if float(size) > SIZE_BTC + 1e-12:
        return f"REFUSE: SIZE must be <= {SIZE_BTC}"
    return None


def refuse_concurrent() -> Optional[str]:
    if _foreign_pids(NEEDLE):
        return f"REFUSE: {STRATEGY} live already running"
    for n in FOREIGN_NEEDLES:
        if _foreign_pids(n):
            return f"REFUSE: other LIVE active ({n.split('.')[-1]})"
    return None


def _fallback_go_off(reason: str) -> None:
    """Cancel path already done by caller; mark GO STOPPED (LIVE OFF)."""
    try:
        body = (
            f"GO WOBIMM LIVE\n"
            f"status=STOPPED\n"
            f"set=0\n"
            f"operator=kill_switch\n"
            f"reason={reason}\n"
            f"strategy={STRATEGY}\n"
            f"size={SIZE_BTC}\n"
            f"wire=YES\n"
            f"maker=LIMIT\n"
            f"stopped_jst={datetime.now(JST).strftime('%Y-%m-%dT%H:%M:%S%z')}\n"
        )
        GO_FLAG.write_text(body, encoding="utf-8")
        STOP_FLAG.write_text(
            f"STOP {datetime.now(JST).strftime('%Y-%m-%dT%H:%M:%S%z')} {reason}\n",
            encoding="utf-8",
        )
    except Exception as exc:
        _log(f"[{STRATEGY}] GO_OFF_WRITE_ERR {exc}")


class Wobimm4x2ProtLive:
    LANE = STRATEGY

    def __init__(
        self,
        *,
        size: float = SIZE_BTC,
        interval_sec: float = 1.0,
        market_source: Optional[str] = None,
        report_interval_sec: float = 3600.0,
        real: bool = False,
        max_runtime_sec: float = 0.0,
    ) -> None:
        bad = refuse_size(size)
        if bad:
            raise ValueError(bad)
        self.size = float(size)
        self.interval_sec = float(interval_sec)
        self.market_source = resolve_market_source(market_source)
        self.report_interval_sec = float(report_interval_sec)
        self.real = bool(real)
        self.max_runtime_sec = float(max_runtime_sec or 0.0)
        self.running = True
        self.stop_reason = ""
        self.t0 = time.time()
        self.last_reported_hour = datetime.now(JST).hour
        self.last_state_save = 0.0
        self.last_order_ts = 0.0  # sendchildorder / cancel only
        self.last_poll_ts = 0.0  # getpositions / getcollateral / getchildorders
        self.last_pos_poll = 0.0
        self.last_col_poll = 0.0

        self.confirmed_net = 0.0
        self.local_net = 0.0  # fill-based estimate; Discord prefers venue confirmed_net
        self.venue_net = 0.0
        self.venue_avg = 0.0
        self.pos: Optional[PosState] = None
        self.working_side: Optional[str] = None
        self.working_px = 0.0
        self.working_id = ""
        self.working_why = ""
        self.working_emergency = False
        self.working_posted_ts = 0.0
        self.last_entry_oid = ""
        self.last_exit_oid = ""
        self.cancel_pending = False
        self.pending_exit_tag = ""
        self.pending_fill = False  # entry in-flight until venue/fill confirm
        self.unconfirmed_order = False
        self.inventory_mismatch = False
        self.halt_new_entries = False
        self.collateral = 0.0
        self.collateral_ok = not real  # DRY skips collateral gate

        self.posts = 0
        self.cancels = 0
        self.fills = 0
        self.rejects = 0
        self.api_errors = 0
        self.blocked_posts = 0
        self.consec_losses = 0
        self.pnl_bp = 0.0
        self.pnl_jpy = 0.0
        self.trades = 0
        self.wins = 0
        self.history: List[Dict[str, Any]] = self._load_ledger()
        if self.history:
            self.pnl_bp = sum(float(r.get("pnl_bp") or 0.0) for r in self.history)
            self.pnl_jpy = sum(float(r.get("pnl_jpy") or 0.0) for r in self.history)
            self.trades = len(self.history)
            self.wins = sum(1 for r in self.history if r.get("is_win"))
            for r in reversed(self.history):
                if r.get("is_win"):
                    break
                self.consec_losses += 1

        self.last_params_load = 0.0
        self.exec_cycle_id = "EXEC_CYCLE_001_PARITY_SYNC"
        self.min_hold_sec = float(MIN_HOLD_SEC)
        self.use_fixed_tp_resting = bool(USE_FIXED_TP_RESTING)
        self.emergency_cross_ticks = int(EMERGENCY_CROSS_TICKS)
        self.entry_reprice_cooldown_sec = float(ENTRY_REPRICE_COOLDOWN_SEC)
        self._reload_exec_params(force=True)

        self.recent_execs: List[Tuple[float, str, float]] = []
        self.engine = WOBIDirectionalEngine3(
            depth_k=6, lambda_decay=0.5, alpha=1.0, beta=0.5, gamma=0.3
        )
        self.bus = EventBus()
        self.logger = ParquetBatchLogger(flush_interval_sec=60.0, batch_size=200)
        self.ingestion = MarketDataIngestion(self.bus, self.logger, product_code=PRODUCT)
        if self.market_source == SOURCE_SHARED:
            self.feed: Any = FeederBoardSource(self.ingestion)
        else:
            self.feed = LiveBoardFeed(self.ingestion, product_code=PRODUCT)
        self.exec_fp: Optional[Any] = None
        self._init_exec_stream()

        if self.real:
            self.client = BitFlyerClient(
                enable_real_trading=True, max_order_size=self.size
            )
        else:
            os.environ["ENABLE_REAL_TRADING"] = "false"
            self.client = BitFlyerClient(
                enable_real_trading=False, max_order_size=self.size
            )

        OUT.mkdir(parents=True, exist_ok=True)
        PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
        _write_json(PID_PATH.with_suffix(".json"), {"pid": os.getpid(), "ts": _iso()})

    def request_stop(self, reason: str) -> None:
        self.stop_reason = str(reason or "stop")
        self.running = False

    def _load_ledger(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        if not LEDGER_PATH.exists():
            return rows
        try:
            for line in LEDGER_PATH.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    rows.append(json.loads(line))
        except Exception:
            pass
        return rows

    def _init_exec_stream(self) -> None:
        if FEEDER_EXECS.exists():
            try:
                self.exec_fp = open(FEEDER_EXECS, "r", encoding="utf-8")
                self.exec_fp.seek(0, 2)
            except Exception as exc:
                _log(f"[{self.LANE}] exec stream: {exc}")

    def _poll_execs(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        if not self.exec_fp:
            self._init_exec_stream()
        if not self.exec_fp:
            return out
        try:
            while True:
                line = self.exec_fp.readline()
                if not line:
                    break
                row = json.loads(line)
                out.extend(row.get("rows") or [])
        except Exception:
            pass
        return out

    def _ingest_exec_flow(self, execs: List[Dict[str, Any]], now: float) -> None:
        for ex in execs:
            try:
                px = float(ex.get("price") or 0.0)
                sz = float(ex.get("size") or 0.0)
                side = str(ex.get("side") or "").upper()
            except Exception:
                continue
            if px <= 0 or sz <= 0 or side not in ("BUY", "SELL"):
                continue
            self.recent_execs.append((now, side, sz))
        cutoff = now - 2.0
        self.recent_execs = [e for e in self.recent_execs if e[0] >= cutoff]

    def _depth(self) -> Tuple[List[Dict[str, float]], List[Dict[str, float]]]:
        if not FEEDER_LATEST.exists():
            return [], []
        try:
            raw = json.loads(FEEDER_LATEST.read_text(encoding="utf-8"))
            return list(raw.get("bids") or [])[:10], list(raw.get("asks") or [])[:10]
        except Exception:
            return [], []

    def _is_flat(self) -> bool:
        return abs(self.confirmed_net) <= INV_EPS

    def _pos_side(self) -> Optional[str]:
        # Any residual inventory (incl. partial < SIZE_BTC) is directional.
        if self.confirmed_net > INV_EPS:
            return "BUY"
        if self.confirmed_net < -INV_EPS:
            return "SELL"
        return None

    def _entry_gate_ok(self) -> bool:
        """Strict entry gate: flat + no working + no venue orders + no pending fill."""
        if abs(float(self.confirmed_net)) > INV_EPS:
            return False
        if self.working_id:
            return False
        if bool(getattr(self, "pending_fill", False)) or bool(
            getattr(self, "unconfirmed_order", False)
        ):
            return False
        if bool(getattr(self, "halt_new_entries", False)):
            return False
        if bool(getattr(self, "inventory_mismatch", False)):
            return False
        if self.cancel_pending:
            return False
        n_act = self._count_active_orders()
        if n_act != 0:
            return False
        return True

    def _protect_inventory(self, now: float, *, why: str = "inv_protect") -> bool:
        """If |net| > SIZE_BTC or residual dust, halt entries and reduce-only flatten.

        Returns True if protection fired.
        """
        abs_net = abs(float(self.confirmed_net))
        if abs_net <= INV_EPS:
            return False
        oversize = abs_net > float(self.size) + INV_EPS
        residual = INV_EPS < abs_net < float(self.size) - INV_EPS
        if not (oversize or residual):
            return False
        self.halt_new_entries = True
        tag = "oversize_gt_size" if oversize else "residual_partial"
        _log(
            f"[{self.LANE}] INV_PROTECT {tag} net={self.confirmed_net:+.6f} "
            f"size={self.size} why={why}"
        )
        _append(
            AUDIT_PATH,
            {
                "event": "INV_PROTECT",
                "ts": _iso(),
                "tag": tag,
                "confirmed_net": float(self.confirmed_net),
                "venue_net": float(self.venue_net),
                "local_net": float(getattr(self, "local_net", 0.0)),
                "why": why,
            },
        )
        self._emergency_cancel_all(f"{why}:{tag}")
        side = "SELL" if self.confirmed_net > 0 else "BUY"
        if self.pos is None or self.pos.side != ("BUY" if side == "SELL" else "SELL"):
            # pos.side is inventory side; exit is opposite
            inv_side = "BUY" if self.confirmed_net > 0 else "SELL"
            self.pos = PosState(
                side=inv_side,
                entry_price=float(self.venue_avg or self.working_px or 0.0) or 1.0,
                entry_time=now,
            )
        bids, asks = self._depth()
        bb = float(bids[0]["price"]) if bids else 0.0
        ba = float(asks[0]["price"]) if asks else 0.0
        qty = min(abs_net, float(SIZE_BTC))
        self.pending_exit_tag = f"INV_PROTECT:{tag}"
        self._post_emergency_deep_cross(
            side, bb, ba, f"INV_PROTECT {tag} net={self.confirmed_net:+.6f}", now, size=qty
        )
        return True

    def _reload_exec_params(self, *, force: bool = False) -> None:
        now = time.time()
        if (
            not force
            and self.last_params_load > 0
            and (now - self.last_params_load) < PARAMS_RELOAD_SEC
        ):
            return
        p = load_live_exec_params()
        self.min_hold_sec = float(p["min_hold_sec"])
        self.use_fixed_tp_resting = bool(p["use_fixed_tp_resting"])
        self.emergency_cross_ticks = int(p["emergency_cross_ticks"])
        self.entry_reprice_cooldown_sec = float(p["entry_reprice_cooldown_sec"])
        if p.get("cycle_id"):
            self.exec_cycle_id = str(p["cycle_id"])
        self.last_params_load = now

    def _can_order(self, now: float) -> bool:
        return (now - self.last_order_ts) >= MIN_ORDER_INTERVAL_SEC

    def _wait_for_order_slot(self, now: float, *, timeout_sec: float) -> float:
        """Block briefly until order slot free. Returns wall time after wait."""
        deadline = now + max(0.0, float(timeout_sec))
        t = now
        while t < deadline:
            if self._can_order(t):
                return t
            time.sleep(0.05)
            t = time.time()
        return t

    def _mark_order(self, now: float) -> None:
        self.last_order_ts = float(now)

    def _mark_poll(self, now: float) -> None:
        self.last_poll_ts = float(now)

    def _clear_working(self) -> None:
        self.working_side = None
        self.working_px = 0.0
        self.working_id = ""
        self.working_why = ""
        self.working_emergency = False
        self.working_posted_ts = 0.0

    def _is_entry_why(self, why: str) -> bool:
        w = str(why or "")
        return w.startswith("WOBIMM4x2_BUY") or w.startswith("WOBIMM4x2_SELL")

    def _resolve_fill_px(
        self,
        acceptance_id: Optional[str],
        fallback: float,
        *,
        forbid_eq: Optional[float] = None,
    ) -> Tuple[float, str]:
        """VWAP from getexecutions by acceptance_id. Fallback only if fetch fails.

        If forbid_eq is set (exit path), refuse returning that price when a better
        venue source exists — prevents entry_px == exit_px collapse.
        """
        fb = float(fallback or 0.0)
        oid = str(acceptance_id or "")
        if self.real and oid:
            try:
                path = (
                    f"/v1/me/getexecutions?product_code={PRODUCT}"
                    f"&child_order_acceptance_id={oid}"
                )
                execs = self.client._request("GET", path)
                self._mark_poll(time.time())
                if isinstance(execs, list) and execs:
                    qty = sum(float(e.get("size") or 0.0) for e in execs)
                    if qty > 0:
                        vwap = sum(
                            float(e.get("price") or 0.0) * float(e.get("size") or 0.0)
                            for e in execs
                        ) / qty
                        if vwap > 0:
                            return float(vwap), "GETEXECUTIONS"
            except Exception as exc:
                _log(f"[{self.LANE}] GETEXECUTIONS_ERR id={oid} {exc}")
        if forbid_eq is not None and fb > 0 and abs(fb - float(forbid_eq)) < 1e-9:
            # last resort: venue avg if distinct
            if self.venue_avg > 0 and abs(self.venue_avg - float(forbid_eq)) >= 1e-9:
                return float(self.venue_avg), "VENUE_AVG_FALLBACK"
            return fb, "FALLBACK_EQ_ENTRY"
        return fb, "FALLBACK"

    def _count_active_orders(self) -> int:
        if not self.real:
            return 1 if self.working_id else 0
        try:
            ords = self.client.get_child_orders(PRODUCT, child_order_state="ACTIVE")
            if isinstance(ords, list):
                return len(ords)
            return -1
        except Exception as exc:
            self.api_errors += 1
            _log(f"[{self.LANE}] ACTIVE_ORDERS_ERR {exc}")
            return -1

    def _is_exit_why(self, why: str) -> bool:
        w = str(why or "")
        return (
            w.startswith("TP ")
            or w.startswith("TP_RESTING")
            or w.startswith("SL ")
            or w.startswith("SOFT_EXIT")
            or w.startswith("PROT_")
            or w.startswith("RESTING_EXIT")
            or w.startswith("FLATTEN")
            or "EXIT" in w.upper()
        )

    def _emergency_cancel_all(self, why: str) -> None:
        _log(f"[{self.LANE}] CANCEL_ALL ({why})")
        if self.real:
            try:
                now = time.time()
                now = self._wait_for_order_slot(now, timeout_sec=EXIT_ORDER_WAIT_SEC)
                self.client.cancel_all_child_orders(PRODUCT)
                self._mark_order(now)
            except Exception as exc:
                self.api_errors += 1
                _log(f"[{self.LANE}] CANCEL_ALL_ERR {exc}")
        self._clear_working()
        self.cancel_pending = bool(self.real)
        self.cancels += 1
        _append(AUDIT_PATH, {"event": "CANCEL_ALL", "ts": _iso(), "why": why, "real": self.real})

    def _check_collateral(self, now: float, *, force: bool = False) -> bool:
        if not self.real:
            self.collateral_ok = True
            return True
        if not force and self.last_col_poll > 0 and (now - self.last_col_poll) < COLLATERAL_POLL_SEC:
            return self.collateral_ok
        # Read-only poll — never consumes order slot (last_order_ts).
        if (
            not force
            and self.last_poll_ts > 0
            and (now - self.last_poll_ts) < MIN_POLL_INTERVAL_SEC
            and self.last_col_poll > 0
        ):
            return self.collateral_ok
        try:
            col = self.client.get_collateral() or {}
            self.collateral = float(col.get("collateral") or 0.0)
            self.last_col_poll = now
            self._mark_poll(now)
            self.collateral_ok = self.collateral >= MIN_COLLATERAL_JPY
            _log(
                f"[{self.LANE}] COLLATERAL collateral={self.collateral:.1f} "
                f"open_pnl={float(col.get('open_position_pnl') or 0.0):.1f} "
                f"require={float(col.get('require_collateral') or 0.0):.1f} "
                f"keep_rate={float(col.get('keep_rate') or 0.0):.4f} "
                f"ok={self.collateral_ok}"
            )
            _append(
                AUDIT_PATH,
                {
                    "event": "COLLATERAL",
                    "ts": _iso(),
                    "collateral": self.collateral,
                    "open_position_pnl": col.get("open_position_pnl"),
                    "require_collateral": col.get("require_collateral"),
                    "keep_rate": col.get("keep_rate"),
                    "ok": self.collateral_ok,
                },
            )
        except Exception as exc:
            self.api_errors += 1
            _log(f"[{self.LANE}] COLLATERAL_ERR {exc}")
            return self.collateral_ok
        return self.collateral_ok

    def _post(
        self,
        side: str,
        px: float,
        why: str,
        now: float,
        *,
        emergency: bool = False,
        allow_after_cancel: bool = False,
        size: Optional[float] = None,
    ) -> None:
        side_u = side.upper()
        if side_u not in ("BUY", "SELL"):
            return
        if self.cancel_pending and not (emergency and allow_after_cancel):
            self.blocked_posts += 1
            return
        is_exit = bool(emergency) or self._is_exit_why(why) or (not self._is_flat())
        is_entry = self._is_entry_why(why) and self._is_flat()
        order_sz = float(self.size if size is None else size)
        if order_sz <= 0 or order_sz > float(SIZE_BTC) + 1e-12:
            self.blocked_posts += 1
            _log(f"[{self.LANE}] REFUSE_SIZE order_sz={order_sz} cap={SIZE_BTC}")
            return

        # Entry intents never open/add risk unless flat + strict gate.
        if self._is_entry_why(why) and not emergency:
            if (not self._is_flat()) or (not self._entry_gate_ok()):
                self.blocked_posts += 1
                _log(f"[{self.LANE}] ENTRY_GATE_BLOCK why={why}")
                return
            is_entry = True
            is_exit = False

        # 2C: entry same-side reprice gated by entry_reprice_cooldown_sec (whitelist).
        if (
            self.working_id
            and is_entry
            and self.working_side == side_u
            and self._is_entry_why(self.working_why)
            and not emergency
            and self.working_posted_ts > 0
            and (now - self.working_posted_ts) < float(self.entry_reprice_cooldown_sec)
        ):
            self.blocked_posts += 1
            return

        if self.working_id and self.working_side == side_u and not emergency:
            band = max(
                REPRICE_TICK_JPY,
                abs(float(self.working_px) or float(px)) * REPRICE_BP * 1e-4,
            )
            if abs(self.working_px - float(px)) < band - 1e-12:
                return

        if self.working_id:
            self._cancel("replace_wait", now)
            if not emergency:
                self.blocked_posts += 1
                return
            # emergency: fall through and post after cancel in same call
            if allow_after_cancel:
                self.cancel_pending = False

        if not self._can_order(now):
            if is_exit or emergency:
                now = self._wait_for_order_slot(now, timeout_sec=EXIT_ORDER_WAIT_SEC)
                if not self._can_order(now):
                    _log(f"[{self.LANE}] EXIT_ORDER_WAIT_TIMEOUT why={why}")
                    self.blocked_posts += 1
                    return
            else:
                self.blocked_posts += 1
                return

        if self.real:
            n_act = self._count_active_orders()
            self._mark_poll(time.time())
            if n_act < 0:
                self.blocked_posts += 1
                return
            if n_act > 0:
                self._emergency_cancel_all(f"pre_post_{side_u}")
                if emergency and allow_after_cancel:
                    self.cancel_pending = False
                else:
                    self.blocked_posts += 1
                    return

        px_i = int(round(px))
        if px_i <= 0:
            return
        oid = ""
        try:
            if self.real:
                res = self.client.send_order(
                    PRODUCT, side_u, order_sz, "LIMIT", price=px_i
                )
                oid = str((res or {}).get("child_order_acceptance_id") or "")
                if not oid:
                    self.rejects += 1
                    _append(
                        AUDIT_PATH,
                        {"event": "ORDER_REJECT", "ts": _iso(), "data": res, "why": why},
                    )
                    _log(f"[{self.LANE}] REJECT {side_u} @ {px_i} ({why})")
                    return
            else:
                oid = f"SIM-{side_u}-{int(time.time() * 1000)}"
        except OrderSubmitUnknownError as exc:
            self.api_errors += 1
            self.cancel_pending = True
            _append(AUDIT_PATH, {"event": "ORDER_UNKNOWN", "ts": _iso(), "err": str(exc)})
            _log(f"[{self.LANE}] ORDER_UNKNOWN {exc}")
            return
        except Exception as exc:
            self.api_errors += 1
            self.rejects += 1
            _append(AUDIT_PATH, {"event": "ORDER_ERROR", "ts": _iso(), "err": str(exc)})
            _log(f"[{self.LANE}] ORDER_ERROR {exc}")
            return

        self._mark_order(time.time())
        self.working_side = side_u
        self.working_px = float(px_i)
        self.working_id = oid
        self.working_why = why
        self.working_emergency = bool(emergency)
        self.working_posted_ts = time.time()
        if is_entry:
            self.last_entry_oid = oid
            self.pending_fill = True
            self.unconfirmed_order = True
        if is_exit:
            self.last_exit_oid = oid
        self.cancel_pending = False
        self.posts += 1
        _append(
            AUDIT_PATH,
            {
                "event": "ORDER_POSTED",
                "ts": _iso(),
                "side": side_u,
                "px": px_i,
                "size": order_sz,
                "id": oid,
                "why": why,
                "emergency": bool(emergency),
                "exit": bool(is_exit),
                "real": self.real,
            },
        )
        mode = "REAL" if self.real else "DRY"
        _log(
            f"[{self.LANE}] POST[{mode}] LIMIT {side_u} {order_sz} @ {px_i:,.0f} "
            f"({why}) id={oid}"
        )

    def _cancel(self, why: str, now: float) -> None:
        if not self.working_id:
            return
        oid = self.working_id
        side = self.working_side
        if self.real:
            try:
                now = self._wait_for_order_slot(now, timeout_sec=EXIT_ORDER_WAIT_SEC)
                self.client.cancel_child_order(PRODUCT, oid)
                self._mark_order(now)
            except Exception as exc:
                self.api_errors += 1
                _log(f"[{self.LANE}] CANCEL_ERR {exc}")
        _log(f"[{self.LANE}] CANCEL {side} ({why}) id={oid}")
        self.cancels += 1
        was_entry = self._is_entry_why(str(self.working_why or why))
        _append(
            AUDIT_PATH,
            {"event": "ORDER_CANCEL", "ts": _iso(), "side": side, "id": oid, "why": why},
        )
        self._clear_working()
        self.cancel_pending = bool(self.real)
        if was_entry and abs(float(self.confirmed_net)) <= INV_EPS:
            self.pending_fill = False
            self.unconfirmed_order = False

    def _on_entry_fill(
        self,
        side: str,
        px: float,
        src: str,
        now: float,
        *,
        acceptance_id: Optional[str] = None,
    ) -> None:
        side_u = side.upper()
        oid = acceptance_id or self.working_id or self.last_entry_oid
        fill_px, px_src = self._resolve_fill_px(oid, float(px))
        if oid:
            self.last_entry_oid = str(oid)
        self.fills += 1
        signed = self.size if side_u == "BUY" else -self.size
        self.confirmed_net = signed
        self.local_net = float(signed)
        self.pos = PosState(side=side_u, entry_price=float(fill_px), entry_time=now)
        if not self.real:
            self.venue_net = signed
            self.venue_avg = float(fill_px)
        self._clear_working()
        self.pending_fill = False
        self.unconfirmed_order = False
        _log(
            f"[{self.LANE}] FILL_ENTRY {side_u} @ {fill_px:,.0f} "
            f"src={src} px_src={px_src} oid={oid or '-'}"
        )
        _append(
            AUDIT_PATH,
            {
                "event": "FILL_ENTRY",
                "ts": _iso(),
                "side": side_u,
                "px": fill_px,
                "src": src,
                "px_src": px_src,
                "oid": oid,
            },
        )

    def _on_exit_fill(
        self,
        side: str,
        px: float,
        src: str,
        now: float,
        *,
        acceptance_id: Optional[str] = None,
    ) -> None:
        if self.pos is None:
            self.confirmed_net = 0.0
            self._clear_working()
            return
        entry = float(self.pos.entry_price or 0.0)
        oid = acceptance_id or self.working_id or self.last_exit_oid
        fill_px, px_src = self._resolve_fill_px(
            oid, float(px), forbid_eq=entry if entry > 0 else None
        )
        if oid:
            self.last_exit_oid = str(oid)
        if self.pos.side == "BUY":
            pnl_bp = ((fill_px / entry) - 1.0) * 1e4 if entry > 0 else 0.0
        else:
            pnl_bp = ((entry / fill_px) - 1.0) * 1e4 if fill_px > 0 else 0.0
        pnl_j = pnl_bp * entry * self.size / 1e4 if entry > 0 else 0.0
        tag = self.pending_exit_tag or self.working_why or "EXIT"
        row = {
            "ts": now,
            "lane": self.LANE,
            "entry_side": self.pos.side,
            "exit_side": side.upper(),
            "entry_px": entry,
            "fill_price": fill_px,
            "pnl_bp": round(pnl_bp, 2),
            "pnl_jpy": round(pnl_j, 1),
            "is_win": pnl_bp > 0,
            "exit_reason": tag,
            "fill_src": src,
            "px_src": px_src,
            "entry_oid": self.last_entry_oid,
            "exit_oid": oid,
            "real": self.real,
        }
        _append(LEDGER_PATH, row)
        self.history.append(row)
        self.trades += 1
        self.fills += 1
        if pnl_bp > 0:
            self.wins += 1
            self.consec_losses = 0
        else:
            self.consec_losses += 1
        self.pnl_bp += pnl_bp
        self.pnl_jpy += pnl_j
        _log(
            f"[{self.LANE}] FILL_EXIT pnl={pnl_bp:+.2f}bp ({pnl_j:+.1f}JPY) "
            f"tag={tag} src={src} px_src={px_src} entry={entry:.0f} exit={fill_px:.0f} "
            f"consec_loss={self.consec_losses}"
        )
        self.confirmed_net = 0.0
        self.local_net = 0.0
        self.pos = None
        self.pending_exit_tag = ""
        self.pending_fill = False
        self.unconfirmed_order = False
        if not self.real:
            self.venue_net = 0.0
            self.venue_avg = 0.0
        self._clear_working()

    def _maybe_fill(self, execs: List[Dict[str, Any]], bid: float, ask: float, now: float) -> None:
        if not self.working_side or not self.working_id:
            return
        hit = public_maker_fill(
            side=self.working_side,
            price=self.working_px,
            acceptance_id=self.working_id,
            public_execs=execs,
            best_bid=bid,
            best_ask=ask,
            allow_book=True,
        )
        if not hit:
            return
        src, _sz = hit
        if self.real and src in OPTIMISTIC_FILL_SOURCES:
            return
        oid = self.working_id
        if self._is_flat():
            self._on_entry_fill(self.working_side, self.working_px, src, now, acceptance_id=oid)
        else:
            self._on_exit_fill(self.working_side, self.working_px, src, now, acceptance_id=oid)

    def _reconcile_venue(self, now: float) -> None:
        if not self.real:
            if self.cancel_pending and not self.working_id:
                self.cancel_pending = False
            return
        need_fast = bool(
            self.working_id
            or self.cancel_pending
            or abs(self.confirmed_net) > EXACT_FLAT_EPS
            or abs(self.venue_net) > EXACT_FLAT_EPS
        )
        interval = POS_POLL_ACTIVE_SEC if need_fast else POS_POLL_SEC
        if (now - self.last_pos_poll) < interval and self.last_pos_poll > 0:
            return
        self.last_pos_poll = now
        try:
            rows = self.client.get_positions(PRODUCT) or []
            net, avg = _parse_venue_net(rows)
            self._mark_poll(now)  # read-only — must NOT touch last_order_ts
        except Exception as exc:
            self.api_errors += 1
            _log(f"[{self.LANE}] POS_POLL_ERR {exc}")
            return
        prev = self.confirmed_net
        self.venue_net = float(net)
        self.venue_avg = float(avg)
        self.confirmed_net = float(net)

        if self.cancel_pending and not self.working_id:
            n_act = self._count_active_orders()
            if n_act == 0:
                self.cancel_pending = False

        # Adopt / flatten transitions (update local_net before mismatch check)
        if abs(prev) <= INV_EPS and abs(self.confirmed_net) >= self.size - INV_EPS:
            side = "BUY" if self.confirmed_net > 0 else "SELL"
            oid = self.working_id or self.last_entry_oid
            raw_px = float(avg or self.working_px or 0.0)
            fill_px, px_src = self._resolve_fill_px(oid, raw_px)
            if oid:
                self.last_entry_oid = str(oid)
            self.pos = PosState(
                side=side,
                entry_price=float(fill_px),
                entry_time=now,
            )
            self.local_net = float(self.confirmed_net)
            self._clear_working()
            self.cancel_pending = False
            self.pending_fill = False
            self.unconfirmed_order = False
            _log(
                f"[{self.LANE}] RECONCILE adopt {side} net={net:+.4f} "
                f"@ {fill_px:.0f} px_src={px_src}"
            )
        elif abs(prev) >= self.size - INV_EPS and abs(self.confirmed_net) <= INV_EPS:
            if self.pos is not None:
                oid = self.working_id or self.last_exit_oid
                raw_px = float(self.working_px or avg or 0.0)
                exit_side = "SELL" if self.pos.side == "BUY" else "BUY"
                self._on_exit_fill(
                    exit_side, raw_px, "VENUE_FLAT", now, acceptance_id=oid
                )
            else:
                self.confirmed_net = 0.0
                self.local_net = 0.0
                self._clear_working()
                self.cancel_pending = False
                self.pending_fill = False
                self.unconfirmed_order = False

        local = float(getattr(self, "local_net", 0.0))
        if abs(local - float(self.venue_net)) > INV_EPS:
            if not bool(getattr(self, "inventory_mismatch", False)):
                _log(
                    f"[{self.LANE}] inventory_mismatch local={local:+.6f} "
                    f"venue={float(self.venue_net):+.6f}"
                )
                _append(
                    AUDIT_PATH,
                    {
                        "event": "inventory_mismatch",
                        "ts": _iso(),
                        "local_net": local,
                        "venue_net": float(self.venue_net),
                        "confirmed_net": float(self.confirmed_net),
                    },
                )
            self.inventory_mismatch = True
            self.halt_new_entries = True
        else:
            self.inventory_mismatch = False

        # SIZE_BTC oversize / residual partial → halt + reduce-only flatten (never MARKET)
        if abs(self.confirmed_net) > MAX_INV_BTC + INV_EPS or (
            INV_EPS < abs(self.confirmed_net) < float(self.size) - INV_EPS
        ) or abs(self.confirmed_net) > float(self.size) + INV_EPS:
            self._protect_inventory(now, why="reconcile")
        elif (
            bool(getattr(self, "halt_new_entries", False))
            and abs(self.confirmed_net) <= INV_EPS
            and self._count_active_orders() == 0
            and not bool(getattr(self, "inventory_mismatch", False))
        ):
            self.halt_new_entries = False

    def _kill_check(self) -> Optional[str]:
        if self.pnl_jpy <= STOP_PNL_JPY:
            return f"STOP_PNL_JPY {self.pnl_jpy:.1f}<={STOP_PNL_JPY}"
        if self.pnl_bp <= STOP_PNL_BP:
            return f"STOP_PNL_BP {self.pnl_bp:.1f}<={STOP_PNL_BP}"
        if self.consec_losses >= STOP_CONSEC_LOSS:
            return f"STOP_CONSEC_LOSS {self.consec_losses}>={STOP_CONSEC_LOSS}"
        if self.api_errors >= MAX_API_ERRORS:
            return f"MAX_API_ERRORS {self.api_errors}>={MAX_API_ERRORS}"
        if self.real and self.last_col_poll > 0 and self.collateral < MIN_COLLATERAL_JPY:
            return f"COLLATERAL {self.collateral:.1f}<{MIN_COLLATERAL_JPY}"
        return None

    def metrics(self) -> Dict[str, Any]:
        n = self.trades
        return {
            "ts_jst": _iso(),
            "model": self.LANE,
            "strategy": STRATEGY,
            "mode": "LIVE" if self.real else "DRY_RUN",
            "wire": "YES" if self.real else "NO",
            "maker": "LIMIT",
            "size": self.size,
            "elapsed_hours": round((time.time() - self.t0) / 3600.0, 3),
            "pnl_bp": round(self.pnl_bp, 2),
            "pnl_jpy": round(self.pnl_jpy, 1),
            "ev_bp": round(self.pnl_bp / n, 4) if n else 0.0,
            "win_rate_pct": round(100.0 * self.wins / n, 1) if n else 0.0,
            "total_trades": n,
            "confirmed_net": round(self.confirmed_net, 8),
            "venue_net": round(self.venue_net, 8),
            "local_net": round(float(getattr(self, "local_net", 0.0)), 8),
            "inventory_mismatch": bool(getattr(self, "inventory_mismatch", False)),
            "pending_fill": bool(getattr(self, "pending_fill", False)),
            "pos_side": None if self.pos is None else self.pos.side,
            "entry_px": None if self.pos is None else self.pos.entry_price,
            "working": self.working_side,
            "working_px": self.working_px,
            "working_why": self.working_why,
            "posts": self.posts,
            "cancels": self.cancels,
            "fills": self.fills,
            "rejects": self.rejects,
            "api_errors": self.api_errors,
            "consec_losses": self.consec_losses,
            "collateral": self.collateral,
            "collateral_ok": self.collateral_ok,
            "AUTO_APPLY_LIVE": False,
            "exec_cycle_id": getattr(self, "exec_cycle_id", ""),
            "exec_params": {
                "min_hold_sec": float(getattr(self, "min_hold_sec", MIN_HOLD_SEC)),
                "use_fixed_tp_resting": bool(
                    getattr(self, "use_fixed_tp_resting", USE_FIXED_TP_RESTING)
                ),
                "emergency_cross_ticks": int(
                    getattr(self, "emergency_cross_ticks", EMERGENCY_CROSS_TICKS)
                ),
                "entry_reprice_cooldown_sec": float(
                    getattr(
                        self,
                        "entry_reprice_cooldown_sec",
                        ENTRY_REPRICE_COOLDOWN_SEC,
                    )
                ),
            },
            "kill": {
                "STOP_PNL_JPY": STOP_PNL_JPY,
                "STOP_PNL_BP": STOP_PNL_BP,
                "STOP_CONSEC_LOSS": STOP_CONSEC_LOSS,
                "MAX_API_ERRORS": MAX_API_ERRORS,
                "MIN_COLLATERAL_JPY": MIN_COLLATERAL_JPY,
            },
        }

    def save_state(self) -> None:
        self.last_state_save = time.time()
        _write_json(STATE_PATH, self.metrics())

    def send_discord(self, kind: str = "hourly") -> None:
        m = self.metrics()
        color = 0x2ECC71 if float(m["pnl_bp"]) >= 0 else 0xE67E22
        title = {
            "start": f"[START] {self.LANE} ({m['mode']})",
            "hourly": f"[HOURLY] {self.LANE} {m['mode']}",
            "final": f"[FINAL] {self.LANE} stop={self.stop_reason or '-'}",
        }.get(kind, f"{self.LANE} {kind}")
        payload = {
            "username": self.LANE,
            "embeds": [
                {
                    "title": title,
                    "description": (
                        f"`{STRATEGY}` · LIMIT · lot=`{self.size}` · "
                        f"mode=`{m['mode']}` · wire=`{m['wire']}` · AUTO_APPLY_LIVE=`false`"
                    ),
                    "color": color,
                    "fields": [
                        {
                            "name": "PnL",
                            "value": (
                                f"`{m['pnl_bp']:+.2f}bp` / `{m['pnl_jpy']:+.1f}JPY` · "
                                f"n={m['total_trades']} · WR `{m['win_rate_pct']:.1f}%`"
                            ),
                            "inline": False,
                        },
                        {
                            "name": "Pos / quote",
                            "value": (
                                f"net=`{m['venue_net']:+.4f}` (venue) · "
                                f"local=`{m.get('local_net', 0.0):+.4f}` · "
                                f"mismatch=`{m.get('inventory_mismatch', False)}` · "
                                f"working=`{m['working'] or 'NONE'}` @ `{m['working_px']}` · "
                                f"collateral=`{m['collateral']:.1f}`"
                            ),
                            "inline": False,
                        },
                    ],
                    "footer": {"text": f"Antigravity · {m['ts_jst']}"},
                }
            ],
        }
        try:
            post_live_discord(payload)
            _log(f"[{self.LANE}] discord {kind} → {live_discord_webhook_url()[:48]}…")
        except Exception as exc:
            _log(f"[{self.LANE}] discord err: {exc}")

    def _post_emergency_deep_cross(
        self,
        side: str,
        bb: float,
        ba: float,
        why: str,
        now: float,
        *,
        size: Optional[float] = None,
    ) -> None:
        """2B: cancel resting, then deep-cross LIMIT (never MARKET)."""
        touch = bb if side.upper() == "SELL" else ba
        deep = _deep_cross_limit_px(
            side, bb, ba, ticks=int(self.emergency_cross_ticks)
        )
        if deep is None or deep <= 0:
            deep = float(int(round(touch))) if touch > 0 else 0.0
        if deep <= 0:
            return
        cross_slip_bp = 0.0
        if touch > 0:
            if side.upper() == "SELL":
                cross_slip_bp = (touch - deep) / touch * 1e4
            else:
                cross_slip_bp = (deep - touch) / touch * 1e4
        order_sz = float(self.size if size is None else size)
        _append(
            AUDIT_PATH,
            {
                "event": "EMERGENCY_DEEP_CROSS",
                "ts": _iso(),
                "side": side.upper(),
                "touch_px": touch,
                "deep_px": deep,
                "size": order_sz,
                "cross_ticks": int(self.emergency_cross_ticks),
                "cross_slip_bp": cross_slip_bp,
                "why": why,
                "order_type": "LIMIT",
            },
        )
        if self.working_id:
            self._cancel(f"emergency_pre:{why}", now)
        if self.real:
            try:
                now = self._wait_for_order_slot(now, timeout_sec=EXIT_ORDER_WAIT_SEC)
                self.client.cancel_all_child_orders(PRODUCT)
                self._mark_order(now)
                self.cancels += 1
            except Exception as exc:
                self.api_errors += 1
                _log(f"[{self.LANE}] EMERGENCY_CANCEL_ALL_ERR {exc}")
        self.cancel_pending = False
        self._clear_working()
        # Risk exit: do not inherit cancel-burst rate-limit gap (still LIMIT only).
        now_post = time.time()
        self.last_order_ts = now_post - MIN_ORDER_INTERVAL_SEC
        self._post(
            side,
            deep,
            why,
            now_post,
            emergency=True,
            allow_after_cancel=True,
            size=order_sz,
        )

    def flatten(self, reason: str = "") -> Dict[str, Any]:
        now = time.time()
        if self.real and not self._is_flat() and self.pos is not None:
            bids, asks = self._depth()
            bb = float(bids[0]["price"]) if bids else 0.0
            ba = float(asks[0]["price"]) if asks else 0.0
            exit_side = "SELL" if self.pos.side == "BUY" else "BUY"
            self.pending_exit_tag = f"FLATTEN:{reason}"
            self._post_emergency_deep_cross(
                exit_side, bb, ba, f"FLATTEN {reason}", now
            )
        else:
            self._emergency_cancel_all(f"flatten:{reason}")
        return {
            "flat_ok": self._is_flat() and not self.working_id,
            "confirmed_net": self.confirmed_net,
            "reason": reason,
        }

    def _tick(self, snap: Any, now: float) -> None:
        bid = float(getattr(snap, "best_bid", 0.0) or 0.0)
        ask = float(getattr(snap, "best_ask", 0.0) or 0.0)
        if bid <= 0 or ask <= 0:
            return
        mid = float(getattr(snap, "mid_price", 0.0) or 0.0) or (bid + ask) / 2.0
        bids, asks = self._depth()
        eng = self.engine.update_and_evaluate(bids, asks, bid, ask, now=now) or {}
        wobi = float(eng.get("wobi") or 0.0)
        ofi = float(eng.get("recent_ofi") or 0.0)

        bb_sz = float(bids[0].get("size") or 0.0) if bids else 0.0
        ba_sz = float(asks[0].get("size") or 0.0) if asks else 0.0
        l1_ratio = bb_sz / (bb_sz + ba_sz + 1e-12)
        # micro price skew
        micro_px = (bid * ba_sz + ask * bb_sz) / (bb_sz + ba_sz + 1e-12)
        micro_skew_bp = (micro_px - mid) / mid * 1e4 if mid > 0 else 0.0

        execs = self._poll_execs()
        self._ingest_exec_flow(execs, now)
        tb_200ms = sum(sz for t, s, sz in self.recent_execs if now - t <= 0.20 and s == "BUY")
        ta_200ms = sum(sz for t, s, sz in self.recent_execs if now - t <= 0.20 and s == "SELL")

        self._maybe_fill(execs, bid, ask, now)
        self._reconcile_venue(now)
        self._check_collateral(now)
        self._reload_exec_params()

        if self.cancel_pending:
            return

        # Sync pos object with net if drifted
        side = self._pos_side()
        if side is None:
            self.pos = None
        elif self.pos is None or self.pos.side != side:
            self.pos = PosState(
                side=side,
                entry_price=float(self.venue_avg or mid),
                entry_time=now,
            )

        # Residual / oversize lock — block new risk until flat
        if self._protect_inventory(now, why="tick"):
            return

        side_d, px_d, reason, emergency = decide_wobimm4x2_prot(
            pos=self.pos,
            now=now,
            mid=mid,
            bb=bid,
            ba=ask,
            wobi=wobi,
            ofi=ofi,
            micro_skew_bp=micro_skew_bp,
            l1_ratio=l1_ratio,
            tb_200ms=tb_200ms,
            ta_200ms=ta_200ms,
            min_hold_sec=float(self.min_hold_sec),
            use_fixed_tp_resting=bool(self.use_fixed_tp_resting),
        )

        if side_d is None or px_d is None:
            if self.working_id and self._is_flat():
                self._cancel(f"pull:{reason}", now)
            return

        if self._is_flat():
            if self.halt_new_entries or not self.collateral_ok:
                return
            if not self._entry_gate_ok():
                return
            clamped = _clamp_maker(side_d, float(px_d), bid, ask)
            if clamped is None:
                return
            self._post(side_d, clamped, reason, now, emergency=False)
            return

        # In position — exit path
        self.pending_exit_tag = reason
        if emergency:
            # 2B: immediate cancel + deep-cross LIMIT (never MARKET)
            self._post_emergency_deep_cross(side_d, bid, ask, reason, now)
            return

        clamped = _clamp_maker(side_d, float(px_d), bid, ask)
        if clamped is None:
            return
        px_use = clamped
        # PROT_RESTING_LOCK: hold resting TP; no flicker cancel.
        if reason == "PROT_RESTING_LOCK" and self.working_id and self.working_side == side_d:
            band = max(
                REPRICE_TICK_JPY,
                abs(float(self.working_px) or float(px_use)) * max(REPRICE_BP, 2.0) * 1e-4,
            )
            if abs(self.working_px - float(px_use)) < band - 1e-12:
                return
        self._post(side_d, px_use, reason, now, emergency=False)

    def run(self) -> int:
        mode = "REAL" if self.real else "DRY_RUN"
        _log(
            f"=== {self.LANE} START mode={mode} size={self.size} "
            f"source={self.market_source} AUTO_APPLY_LIVE=false ==="
        )
        if self.real:
            ok = self._check_collateral(time.time(), force=True)
            if not ok:
                _log(
                    f"[{self.LANE}] REFUSE start: collateral "
                    f"{self.collateral:.1f} < {MIN_COLLATERAL_JPY}"
                )
                self.request_stop("collateral_gate")
                return 2
            _log(f"[{self.LANE}] COLLATERAL_GATE_PASS collateral={self.collateral:.1f}")
        try:
            self.feed.start()
            _log(f"[{self.LANE}] board feed started source={self.market_source}")
        except Exception as exc:
            _log(f"[{self.LANE}] feed.start: {exc}")
        self.save_state()
        try:
            self.send_discord("start")
        except Exception:
            pass
        last_snap = None
        try:
            while self.running:
                if STOP_FLAG.exists():
                    self.request_stop("operator_stop_flag")
                    break
                if self.max_runtime_sec > 0 and (time.time() - self.t0) >= self.max_runtime_sec:
                    self.request_stop(f"max_runtime={self.max_runtime_sec}")
                    break
                kill = self._kill_check()
                if kill:
                    _log(f"[{self.LANE}] KILL_SWITCH {kill}")
                    self._emergency_cancel_all(kill)
                    if self.real:
                        _fallback_go_off(kill)
                    self.request_stop(kill)
                    break
                try:
                    snap = self.feed.get(timeout=self.interval_sec)
                except Exception:
                    time.sleep(self.interval_sec)
                    continue
                if snap is not None:
                    last_snap = snap
                    if getattr(self, "_first_snap_logged", False) is False:
                        _log(
                            f"[{self.LANE}] FIRST_BOARD "
                            f"bid={getattr(snap,'best_bid',0)} "
                            f"ask={getattr(snap,'best_ask',0)}"
                        )
                        self._first_snap_logged = True
                if last_snap is None:
                    time.sleep(0.2)
                    continue
                try:
                    self._tick(last_snap, time.time())
                except Exception as exc:
                    _log(f"[{self.LANE}] tick exception: {exc}")
                if time.time() - self.last_state_save >= 10.0:
                    self.save_state()
                jst_now = datetime.now(JST)
                if jst_now.hour != self.last_reported_hour and jst_now.minute >= 7:
                    self.send_discord("hourly")
                    self.last_reported_hour = jst_now.hour
                time.sleep(self.interval_sec)
        except KeyboardInterrupt:
            self.request_stop("SIGINT")
        finally:
            flat = self.flatten(self.stop_reason or "shutdown")
            self.save_state()
            try:
                self.send_discord("final")
            except Exception:
                pass
            try:
                self.feed.stop()
            except Exception:
                pass
            if self.exec_fp:
                self.exec_fp.close()
            PID_PATH.unlink(missing_ok=True)
            _log(
                f"=== {self.LANE} STOPPED reason={self.stop_reason} "
                f"flat={flat.get('flat_ok')} ==="
            )
        return 0 if flat.get("flat_ok") else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="WOBIMM4x2_PROT LIVE (Unified parity · LIMIT · 0.001)"
    )
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--report-interval", type=float, default=3600.0)
    parser.add_argument("--source", type=str, default="shared_feeder")
    parser.add_argument("--size", type=float, default=SIZE_BTC)
    parser.add_argument("--real", action="store_true")
    parser.add_argument("--confirm-go", default="")
    parser.add_argument("--max-runtime-sec", type=float, default=0.0)
    args = parser.parse_args()

    bad = refuse_concurrent()
    if bad:
        print(bad, file=sys.stderr)
        return 2
    bad = refuse_size(args.size)
    if bad:
        print(bad, file=sys.stderr)
        return 2
    if args.real:
        reason = refuse_real_gates(str(args.confirm_go or ""))
        if reason:
            print(reason, file=sys.stderr)
            return 2
    else:
        os.environ["ENABLE_REAL_TRADING"] = "false"

    runner = Wobimm4x2ProtLive(
        real=bool(args.real),
        size=float(args.size),
        interval_sec=float(args.interval),
        report_interval_sec=float(args.report_interval),
        market_source=args.source,
        max_runtime_sec=float(args.max_runtime_sec or 0.0),
    )

    def _sig(signum, _frame):
        runner.request_stop(f"signal_{signum}")

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    return runner.run()


if __name__ == "__main__":
    raise SystemExit(main())
