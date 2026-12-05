#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WOBIMM LIVE — Microstructure Pure Maker MM (WIRE=YES).

Two-sided LIMIT maker quoting. Never writes ENABLE_REAL_TRADING into .env.
Unwind and flatten stay LIMIT reduce-only except ESCALATE: one GET-confirmed
MARKET of the full venue_net after stuck reduce-only (CSR-636). No resend.
CSR-637: COVER_WAIT (short cover delay up to 10s during buy pressure) + BUY_WAIT,
Priority Cancel rate limits (0.3s interval / 120 per 5m), and instant reconciliation
(30s settle / optimistic ghost purge / priority pos poll).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
import urllib.request
from collections import deque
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
    resolve_market_source,
    SOURCE_SHARED,
)
from antigravity.quant_pipeline.ingestion import LiveBoardFeed, MarketDataIngestion  # noqa: E402
from antigravity.quant_pipeline.parquet_logger import ParquetBatchLogger  # noqa: E402
from antigravity.quant_pipeline.quant_discord_notifier import QuantDiscordNotifier  # noqa: E402
from antigravity.quant_pipeline.run_dryrun_wobimm import (  # noqa: E402
    DISCORD_WEBHOOK_URL,
    MMLaneAccounting,
    MMQuote,
    MicrostructureMMManager,
    _sharpe_dd_from_hist,
    _window_stats_mm,
)

JST = timezone(timedelta(hours=9))
OUT = AG / "data" / "mm_research" / "wobimm_live"
STATE_PATH = AG / "data" / "wobimm_live_state.json"
PID_PATH = AG / "data" / "wobimm_live.pid"
STOP_FLAG = AG / "data" / "WOBIMM_LIVE_STOP.flag"
GO_FLAG = AG / "data" / "GO_WOBIMM_LIVE.flag"
LEDGER_PATH = OUT / "paired_ledger.jsonl"
AUDIT_PATH = OUT / "audit.jsonl"
FLATTEN_LAST_PATH = OUT / "flatten_last.json"
FEEDER_LATEST = AG / "data" / "market_feeder" / "latest.json"
FEEDER_EXECS = AG / "data" / "market_feeder" / "executions.jsonl"

CONFIRM_TOKEN = "WOBIMM"
CONFIRM_ENV = "WOBIMM_LIVE"
NEEDLE = "antigravity.quant_pipeline.run_wobimm_live"
SOAK_NEEDLE = "antigravity.quant_pipeline.run_micro_live_soak_csr574"
PEG_NEEDLE = "antigravity.quant_pipeline.run_peg2b_live_trial"

SIZE_BTC = 0.001
MAX_INV_BTC = 0.004
MIN_QUOTE_LIFE_SEC = 20.0
REPLACE_COOLDOWN_SEC = 2.0
POST_COOLDOWN_PER_SIDE_SEC = 60.0
WALL_THROUGH_BP = 0.5
WALL_REPLACE_BP = 2.0
NAV_YANK_REASONS = frozenset({
    "SHIELD_WALL_COLLAPSE",
    "TARGET_DRIFT",
    "EXCESSIVE_DISTANCE_DECAY",
})
TOXIC_COOLDOWN_SEC = 15.0
GHOST_OID_TTL_SEC = 90.0
MIN_API_INTERVAL_SEC = 2.0
MIN_API_INTERVAL_CANCEL_SEC = 0.3
FEEDER_STALE_SEC = 8.0
POS_POLL_SEC = 300.0
COLLATERAL_POLL_SEC = 300.0
RATE_BACKOFF_SEC = 120.0
STOP_PNL_JPY = -300.0
STOP_PNL_BP = -80.0
FLATTEN_RETRY = 6
STOP_CONSEC_LOSS = 8  # aligned with WOBIMM4x2_PROT LIVE (DRYRUN streak stats)
LOSS_REST_SEC = 600.0
REST_PNL_SEC = 1800.0
REST_API_SEC = 60.0
REST_INV_SEC = 600.0
REST_MISMATCH_SEC = 30.0
REST_COLLATERAL_SEC = 600.0
OPTIMISTIC_FILL_SOURCES = frozenset({"BOOK_CROSS", "BOARD_TRADE"})
MAX_API_ERRORS = 8
MAX_REJECTS = 5
MIN_COLLATERAL_JPY = 2000.0
MAX_REQ_PER_3S = 1
MAX_REQ_PER_60S = 10
MAX_REQ_PER_300S = 30
MAX_PRIORITY_REQ_PER_3S = 4
MAX_PRIORITY_REQ_PER_60S = 30
MAX_PRIORITY_REQ_PER_300S = 120
HYSTERESIS_RESUME_WOBI = 0.20
HYSTERESIS_RESUME_OFI = 0.03
WALL_MIN_SIZE = 0.08
STALE_QUOTE_BP = 2.0
STALE_DISTANCE_SPREAD_MULT = 2.0
VENUE_RECONCILE_SEC = 30.0
UNWIND_COOLDOWN_SEC = 30.0
ESCALATE_MAKER_SEC = 30.0
ESCALATE_UNWIND_HITS = 3
ESCALATE_ADVERSE_BP = 10.0
BUY_WAIT_WOBI = -0.15
BUY_WAIT_OFI = -0.02
BUY_WAIT_TAKER_ASK = 0.12
BUY_WAIT_TAKER_RATIO = 2.0
COVER_WAIT_WOBI = 0.15
COVER_WAIT_OFI = 0.02
COVER_WAIT_TIMEOUT_SEC = 10.0
TICK_JPY = 1.0


def find_wall_price(levels: List[Dict[str, float]], min_size: float = WALL_MIN_SIZE) -> float:
    for lvl in levels[:5]:
        if float(lvl.get("size", 0.0)) >= min_size:
            return float(lvl["price"])
    return float(levels[0]["price"]) if levels else 0.0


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


def _foreign_pids(needle: str) -> List[int]:
    me = os.getpid()
    found: List[int] = []
    proc = Path("/proc")
    if not proc.is_dir():
        return found
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
        exe = Path(parts[0]).name if parts else ""
        if not exe.startswith("python"):
            continue
        if "-m" in parts and needle in parts:
            found.append(pid)
    return found


def _parse_venue_net(rows: List[Dict[str, Any]]) -> Tuple[float, float]:
    net = 0.0
    notional = 0.0
    for p in rows or []:
        side = (p.get("side") or "").upper()
        sz = float(p.get("size") or 0.0)
        px = float(p.get("price") or 0.0)
        if side == "BUY":
            net += sz
            notional += sz * px
        elif side == "SELL":
            net -= sz
            notional -= sz * px
    avg = (notional / net) if abs(net) > 1e-12 else 0.0
    return net, avg


def _position_sign(net: float) -> int:
    if net > 1e-8:
        return 1
    if net < -1e-8:
        return -1
    return 0


def enforce_maker_only(quote: MMQuote, best_bid: float, best_ask: float) -> MMQuote:
    """Never post a LIMIT that would take liquidity."""
    if best_bid <= 0 or best_ask <= 0 or best_ask <= best_bid:
        quote.has_bid = False
        quote.has_ask = False
        quote.pull_reason_bid = quote.pull_reason_bid or "INVALID_BOOK"
        quote.pull_reason_ask = quote.pull_reason_ask or "INVALID_BOOK"
        return quote
    if quote.has_bid and quote.bid_price >= best_ask:
        quote.has_bid = False
        quote.pull_reason_bid = f"MAKER_GUARD bid={quote.bid_price:.0f}>=ask={best_ask:.0f}"
    if quote.has_ask and quote.ask_price <= best_bid:
        quote.has_ask = False
        quote.pull_reason_ask = f"MAKER_GUARD ask={quote.ask_price:.0f}<=bid={best_bid:.0f}"
    if quote.has_bid and quote.has_ask and quote.bid_price >= quote.ask_price:
        quote.has_bid = False
        quote.has_ask = False
        quote.pull_reason_bid = "CROSSED_OWN_QUOTES"
        quote.pull_reason_ask = "CROSSED_OWN_QUOTES"
    return quote


def is_quote_crossed(side: str, price: float, best_bid: float, best_ask: float) -> bool:
    """True when the public book has traded through our maker quote."""
    side_u = side.upper()
    if side_u == "BUY" and best_ask > 0 and best_ask <= price:
        return True
    if side_u == "SELL" and best_bid > 0 and best_bid >= price:
        return True
    return False


def public_trade_through(side: str, price: float, public_execs: List[Dict[str, Any]]) -> bool:
    """DRYRUN board imitation: a public print went through our quote price."""
    side_u = side.upper()
    for ex in public_execs:
        try:
            px = float(ex.get("price") or 0.0)
            ex_side = str(ex.get("side") or "").upper()
        except Exception:
            continue
        if px <= 0:
            continue
        if side_u == "BUY" and ex_side == "SELL" and px <= price + 1e-12:
            return True
        if side_u == "SELL" and ex_side == "BUY" and px >= price - 1e-12:
            return True
    return False


def public_maker_fill(
    *,
    side: str,
    price: float,
    acceptance_id: str,
    public_execs: List[Dict[str, Any]],
    best_bid: float,
    best_ask: float,
    allow_book: bool = True,
    allow_book_cross: Optional[bool] = None,
) -> Optional[Tuple[str, float]]:
    """Same board-imitation fill as DRYRUN WOBIMM.

    1. PUBLIC_OID — our acceptance id is on the public print (exact size)
    2. BOOK_CROSS — best opposite quote traded through our price
    3. BOARD_TRADE — public print went through our price (OID may be missing)
    Ghost / cancelled quotes pass allow_book=False so only OID can settle them.
    """
    if allow_book_cross is not None:
        allow_book = allow_book_cross
    oid = str(acceptance_id or "")
    side_u = side.upper()
    for ex in public_execs:
        if not oid:
            continue
        buy_id = str(ex.get("buy_child_order_acceptance_id") or "")
        sell_id = str(ex.get("sell_child_order_acceptance_id") or "")
        matched = (side_u == "BUY" and buy_id == oid) or (side_u == "SELL" and sell_id == oid)
        if matched:
            try:
                sz = float(ex.get("size") or 0.0)
            except Exception:
                sz = 0.0
            return "PUBLIC_OID", sz
    if not allow_book:
        return None
    if is_quote_crossed(side_u, price, best_bid, best_ask):
        return "BOOK_CROSS", 0.0
    if public_trade_through(side_u, price, public_execs):
        return "BOARD_TRADE", 0.0
    return None


def is_margin_insufficient(err: Any) -> bool:
    msg = str(err)
    return "Margin amount is insufficient" in msg or "status\":-205" in msg or "status:-205" in msg


def assert_wobimm_limit(order_type: str) -> str:
    ot = str(order_type or "").upper()
    if ot != "LIMIT":
        raise ValueError(f"REFUSE: WOBIMM live quoting allows LIMIT only, got {order_type}")
    return ot


def unrealized_adverse_bp(net: float, entry_px: float, mid: float) -> Optional[float]:
    """Mark-to-mid adverse selection in bp. None when mark is unavailable."""
    if abs(net) < 1e-8 or entry_px <= 0 or mid <= 0:
        return None
    if net > 0:
        return (entry_px - mid) / entry_px * 10000.0
    return (mid - entry_px) / entry_px * 10000.0


def decide_escalate(
    *,
    unwind_now: bool,
    unwind_hits: int,
    armed_age_sec: float,
    adverse_bp: Optional[float],
    market_sent: bool,
) -> Optional[str]:
    """ESCALATE box only. INSTANT_PULL / quiet maker never reach MARKET.

    Same box for CLOSE_LONG (net>0) and COVER_SHORT (net<0).
    Once UNWIND has armed (hits>=3), dwell + adverse is enough — unwind_now
    may drop on the fire tick without blocking the sweep.
    """
    if market_sent:
        return None
    if unwind_hits < ESCALATE_UNWIND_HITS:
        return None
    if adverse_bp is None:
        return None
    if armed_age_sec >= ESCALATE_MAKER_SEC and adverse_bp >= ESCALATE_ADVERSE_BP:
        return "MARKET"
    return None


def decide_cover_wait(
    *,
    venue_net: float,
    short_hold_sec: float,
    wobi: float,
    ofi: float,
    lot_size: float = SIZE_BTC,
    timeout_sec: float = COVER_WAIT_TIMEOUT_SEC,
) -> bool:
    """Delay cover bid while buy pressure persists up to timeout (WOBIMM2 / CSR-633/637)."""
    if venue_net > -lot_size * 0.5:
        return False
    if short_hold_sec >= timeout_sec:
        return False
    return wobi > COVER_WAIT_WOBI or ofi > COVER_WAIT_OFI


def decide_buy_wait(
    *,
    venue_net: float,
    reduce_only_side: Optional[str],
    wobi: float,
    ofi: float,
    taker_vol_bid: float,
    taker_vol_ask: float,
) -> bool:
    """Skip new BUY while sell momentum. Never blocks COVER_SHORT reduce-only."""
    if reduce_only_side == "BUY":
        return False
    if venue_net < -1e-8:
        return False
    sell_aggr = (
        taker_vol_ask >= BUY_WAIT_TAKER_ASK
        and taker_vol_ask > BUY_WAIT_TAKER_RATIO * max(0.01, taker_vol_bid)
    )
    return wobi < BUY_WAIT_WOBI or ofi < BUY_WAIT_OFI or sell_aggr


def escalate_action(net: float) -> str:
    if net > 1e-8:
        return "CLOSE_LONG"
    if net < -1e-8:
        return "COVER_SHORT"
    return "FLAT"


def escalate_sweep_size(
    net: float,
    lot: float = SIZE_BTC,
    max_inv: float = MAX_INV_BTC,
) -> float:
    """Full venue_net sweep, lot-rounded, capped at max_inv. Never 1-lot clip."""
    raw = min(abs(float(net)), float(max_inv))
    if raw + 1e-12 < float(lot) * 0.5:
        return 0.0
    lots = max(1, int(round(raw / float(lot))))
    return min(float(max_inv), lots * float(lot))


def aggressive_unwind_limit_px(
    side: str,
    book_bid: float,
    book_ask: float,
    opp_levels: Optional[List[Dict[str, float]]] = None,
    own_levels: Optional[List[Dict[str, float]]] = None,
    tick: float = TICK_JPY,
) -> Tuple[float, str]:
    """Maker-only aggressive exit for UNWIND hits 1–2.

    Candidates: 1-tick inside (almost-cross), in front of the opposite wall,
    and 1-tick improve on our own side. Pick the most aggressive price that
    still stays maker (SELL > bid, BUY < ask).
    """
    side_u = side.upper()
    if book_bid <= 0 or book_ask <= 0 or book_ask <= book_bid:
        return 0.0, "INVALID_BOOK"
    wall_opp = find_wall_price(opp_levels or [], WALL_MIN_SIZE)
    wall_own = find_wall_price(own_levels or [], WALL_MIN_SIZE)
    if side_u == "SELL":
        candidates = [book_bid + tick, book_ask - tick]
        if wall_opp > 0:
            candidates.append(wall_opp + tick)
        if wall_own > 0:
            candidates.append(wall_own - tick)
        valid = [p for p in candidates if book_bid + 1e-9 < p <= book_ask + 1e-9]
        if not valid:
            return float(book_ask), "UNWIND_JOIN"
        px = min(valid)
        reason = "UNWIND_AGGRESSIVE_INSIDE"
        if wall_opp > 0 and abs(px - (wall_opp + tick)) <= 0.51:
            reason = "UNWIND_AGGRESSIVE_WALL"
        elif abs(px - (book_ask - tick)) <= 0.51 and abs(px - (book_bid + tick)) > 0.51:
            reason = "UNWIND_AGGRESSIVE_IMPROVE"
        return float(px), reason
    candidates = [book_ask - tick, book_bid + tick]
    if wall_opp > 0:
        candidates.append(wall_opp - tick)
    if wall_own > 0:
        candidates.append(wall_own + tick)
    valid = [p for p in candidates if book_bid - 1e-9 <= p < book_ask - 1e-9]
    if not valid:
        return float(book_bid), "UNWIND_JOIN"
    px = max(valid)
    reason = "UNWIND_AGGRESSIVE_INSIDE"
    if wall_opp > 0 and abs(px - (wall_opp - tick)) <= 0.51:
        reason = "UNWIND_AGGRESSIVE_WALL"
    elif abs(px - (book_bid + tick)) <= 0.51 and abs(px - (book_ask - tick)) > 0.51:
        reason = "UNWIND_AGGRESSIVE_IMPROVE"
    return float(px), reason


@dataclass
class WorkingOrder:
    side: str
    price: float
    size: float
    acceptance_id: str
    posted_at: float
    wall_price: float = 0.0
    remaining: float = 0.0
    ghost: bool = False
    expires_at: float = 0.0
    optimistic: bool = False


def order_remaining(order: WorkingOrder) -> float:
    if order.optimistic and order.remaining <= 1e-12:
        # Predicted fill: still live on venue until cancel is sent.
        return 0.0 if order.expires_at > 1e-12 else order.size
    return order.remaining if order.remaining > 1e-12 else order.size


def quote_stale(
    working_px: float,
    target_px: float,
    working_wall: float = 0.0,
    target_wall: float = 0.0,
    stale_bp: float = STALE_QUOTE_BP,
) -> bool:
    """True when the resting quote no longer matches the live book target."""
    if target_px <= 0:
        return True
    mid = 0.5 * (abs(working_px) + abs(target_px))
    if mid > 0 and abs(working_px - target_px) / mid * 10000.0 >= stale_bp:
        return True
    if working_wall > 0 and target_wall > 0:
        wmid = 0.5 * (working_wall + target_wall)
        if wmid > 0 and abs(working_wall - target_wall) / wmid * 10000.0 >= stale_bp:
            return True
    return False


def board_distance_stale(
    side: str,
    working_px: float,
    best_bid: float,
    best_ask: float,
    spread_mult: float = STALE_DISTANCE_SPREAD_MULT,
) -> bool:
    """BUY left behind the bid, or SELL left above the ask, by more than spread*N."""
    if best_bid <= 0 or best_ask <= best_bid or working_px <= 0:
        return False
    limit = (best_ask - best_bid) * spread_mult
    if side.upper() == "BUY":
        return (best_bid - working_px) > limit
    return (working_px - best_ask) > limit


def wall_collapsed(
    side: str,
    working_wall: float,
    levels: Optional[List[Dict[str, float]]],
    min_size: float = WALL_MIN_SIZE,
    through_bp: float = WALL_THROUGH_BP,
    replace_bp: float = WALL_REPLACE_BP,
) -> bool:
    """True when the shield is gone, or the book traded through it by through_bp.

    A 1-yen flicker or a nearby replacement wall (within replace_bp) is not
    collapse. CSR-639: stop SHIELD_WALL cancel storms on FX tick noise.
    """
    if working_wall <= 0 or not levels:
        return False
    replace_px = abs(working_wall) * float(replace_bp) / 10000.0
    through_px = abs(working_wall) * float(through_bp) / 10000.0
    found = False
    for lvl in levels[:5]:
        px = float(lvl.get("price") or 0.0)
        sz = float(lvl.get("size") or 0.0)
        if px <= 0:
            continue
        if abs(px - working_wall) <= replace_px and sz >= min_size:
            found = True
            break
    if not found:
        return True
    top = float(levels[0].get("price") or 0.0)
    if top <= 0:
        return True
    if side.upper() == "BUY" and top < working_wall - through_px:
        return True
    if side.upper() == "SELL" and top > working_wall + through_px:
        return True
    return False


def lifecycle_yank_allowed(
    reason: Optional[str],
    posted_at: float,
    now: float,
    min_life: float = MIN_QUOTE_LIFE_SEC,
) -> bool:
    """Navigation yanks wait out MIN_QUOTE_LIFE. Toxic yanks fire immediately."""
    if not reason:
        return False
    if reason in NAV_YANK_REASONS:
        return (now - posted_at) >= float(min_life)
    return True


def reserved_size(orders: List[WorkingOrder], side: str) -> float:
    """Unfilled same-side size that can still become inventory (live + ghost)."""
    side_u = side.upper()
    total = 0.0
    for order in orders:
        if order.side.upper() == side_u:
            rem = order_remaining(order)
            if rem > 1e-12:
                total += rem
    return total


def worst_case_net(
    confirmed: float,
    orders: List[WorkingOrder],
    side: str,
    extra: float = 0.0,
) -> float:
    """Inventory if confirmed fills plus all same-side pending (and extra) fill."""
    side_u = side.upper()
    if side_u == "BUY":
        return confirmed + reserved_size(orders, "BUY") + extra
    return confirmed - reserved_size(orders, "SELL") - extra


def exceeds_inv_cap(
    confirmed: float,
    orders: List[WorkingOrder],
    side: str,
    extra: float = 0.0,
    cap: float = MAX_INV_BTC,
) -> bool:
    return abs(worst_case_net(confirmed, orders, side, extra)) > cap + 1e-8


class WOBIMMLiveRunner:
    def __init__(
        self,
        *,
        real: bool,
        interval_sec: float = 1.0,
        report_interval_sec: float = 3600.0,
        size: float = SIZE_BTC,
        symbol: str = "FX_BTC_JPY",
        market_source: Optional[str] = None,
        out_dir: Optional[Path] = None,
        state_path: Optional[Path] = None,
    ) -> None:
        if size > SIZE_BTC + 1e-12:
            raise ValueError(f"REFUSE: size {size} > {SIZE_BTC}")
        self.real = real
        self.interval_sec = interval_sec
        self.report_interval_sec = report_interval_sec
        self.size = size
        self.product = symbol
        self.market_source = resolve_market_source(market_source or "shared_feeder")
        self.out_dir = Path(out_dir) if out_dir else OUT
        self.state_path = Path(state_path) if state_path else STATE_PATH
        self.pid_path = self.out_dir / "wobimm_live.pid"
        self.audit_path = self.out_dir / "audit.jsonl"
        self.ledger_path = self.out_dir / "paired_ledger.jsonl"
        self.flatten_last_path = self.out_dir / "flatten_last.json"
        self.running = True
        self.stop_reason = ""
        self.t0 = time.time()
        self.last_report = time.time()
        self.last_reported_hour = datetime.now(JST).hour
        self.last_state_save = 0.0
        self.last_pos_poll = 0.0
        self.last_col_poll = 0.0
        self.api_backoff_until = 0.0
        self.last_api_ts = 0.0
        self.last_order_ts = 0.0  # POST/cancel only — polls must not starve orders
        self.last_poll_ts = 0.0
        self.exec_fp: Optional[Any] = None
        self._init_exec_stream()
        self.api_errors = 0
        self.rejects = 0
        self.posts = 0
        self.cancels = 0
        self.fills = 0
        self.toxicity_pulls = 0
        self.ml_bid_vetoes = 0
        self.ml_ask_vetoes = 0
        self.last_ml: Dict[str, Any] = {}
        self.maker_guards = 0
        self.consec_losses = 0
        self.venue_net = 0.0
        self.venue_avg = 0.0
        self.collateral = 0.0
        self.bid: Optional[WorkingOrder] = None
        self.ask: Optional[WorkingOrder] = None
        self.manager = MicrostructureMMManager(
            gamma=0.5,
            kappa=0.8,
            base_spread_bp=1.6,
            lot_size=size,
            max_inv_btc=MAX_INV_BTC,
            toxic_wobi_threshold=0.40,
            toxic_ofi_threshold=0.06,
        )
        from antigravity.quant_pipeline.live_ml_overlay import LiveMlOverlay  # noqa: E402

        self.ml = LiveMlOverlay()
        _log(
            f"[ML] overlay ready axe={self.ml.axe is not None} "
            f"seva_models={list(getattr(self.ml.seva, 'models', {}) or {})}"
        )
        self.acc = MMLaneAccounting(lane="WOBIMM_LIVE", lot_size=size, max_inventory=0.0)
        self.client = BitFlyerClient(enable_real_trading=real, max_order_size=MAX_INV_BTC)
        self.notifier = QuantDiscordNotifier()
        self.bus = EventBus()
        self.logger = ParquetBatchLogger(flush_interval_sec=60.0, batch_size=200)
        self.ingestion = MarketDataIngestion(self.bus, self.logger, product_code=symbol)
        if self.market_source == SOURCE_SHARED:
            self.feed: Any = FeederBoardSource(self.ingestion)
        else:
            self.feed = LiveBoardFeed(self.ingestion, product_code=symbol)
        self.curr_quote = MMQuote()
        self.request_history: deque[float] = deque(maxlen=400)
        self.pull_cooldown_bid_until = 0.0
        self.pull_cooldown_ask_until = 0.0
        self.is_toxic_bid = False
        self.is_toxic_ask = False
        self.last_post_ts: Dict[str, float] = {"BUY": 0.0, "SELL": 0.0}
        self.side_post_cooldown_until: Dict[str, float] = {"BUY": 0.0, "SELL": 0.0}
        self.side_replace_ok: Dict[str, bool] = {"BUY": False, "SELL": False}
        self.ghosts: List[WorkingOrder] = []
        self.loss_rest_until = 0.0
        self.rest_reason = ""
        self.pnl_rest_line_bp = STOP_PNL_BP
        self.pnl_rest_line_jpy = STOP_PNL_JPY
        self.venue_unsynced = False
        self._rest_lock = False
        self.last_venue_recon = 0.0
        self.venue_active_by_side: Dict[str, int] = {"BUY": 0, "SELL": 0}
        self.verify_venue_on_flatten: bool = bool(real)
        self.pnl_halt = False
        self.pnl_halt_reason = ""
        self.unwind_cooldown_until = 0.0
        self.reduce_only_side: Optional[str] = None
        self.reduce_only_reason = ""
        self.reduce_armed_at = 0.0
        self.unwind_hits = 0
        self.escalate_market_sent = False
        self.escalate_markets = 0
        self.buy_waits = 0
        self.cover_waits = 0
        self.short_since: Optional[float] = None
        self.quote_holds = 0
        self.replace_posts = 0

    def _init_exec_stream(self) -> None:
        if not FEEDER_EXECS.exists():
            return
        try:
            self.exec_fp = open(FEEDER_EXECS, "r", encoding="utf-8")
            self.exec_fp.seek(0, 2)
        except Exception as exc:
            _log(f"executions.jsonl open failed: {exc}")
            self.exec_fp = None

    def _poll_executions(self) -> List[Dict[str, Any]]:
        if not self.exec_fp:
            self._init_exec_stream()
        if not self.exec_fp:
            return []
        out: List[Dict[str, Any]] = []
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

    def _prune_ghosts(self, now: Optional[float] = None) -> None:
        ts = float(now or time.time())
        # remaining=0 optimistic ghosts stay until PUBLIC_OID or cancel.
        # expires_at<=0 means "hold" (do not drop just because inventory was predicted).
        self.ghosts = [
            g
            for g in self.ghosts
            if g.acceptance_id and (g.expires_at <= 1e-12 or g.expires_at > ts)
        ]

    def _park_ghost(self, working: WorkingOrder) -> None:
        remain = working.remaining if working.remaining > 1e-12 else working.size
        if remain <= 1e-12 or not working.acceptance_id:
            return
        self.ghosts.append(
            WorkingOrder(
                side=working.side,
                price=working.price,
                size=working.size,
                acceptance_id=working.acceptance_id,
                posted_at=working.posted_at,
                wall_price=working.wall_price,
                remaining=remain,
                ghost=True,
                expires_at=time.time() + GHOST_OID_TTL_SEC,
            )
        )

    def _tracked_orders(self) -> List[WorkingOrder]:
        self._prune_ghosts()
        live = [w for w in (self.bid, self.ask) if w is not None]
        seen = {w.acceptance_id for w in live}
        return live + [g for g in self.ghosts if g.acceptance_id not in seen]

    def _would_exceed_cap(self, side: str, extra: Optional[float] = None) -> bool:
        add = self.size if extra is None else extra
        return exceeds_inv_cap(self.venue_net, self._tracked_orders(), side, add)

    def _side_blocked(self, side: str) -> bool:
        """One live OID per side. Venue leftovers also block a new post."""
        side_u = side.upper()
        if self.venue_active_by_side.get(side_u, 0) >= 1 and self._working(side_u) is None:
            return True
        for order in self._tracked_orders():
            if order.side.upper() != side_u:
                continue
            if not order.ghost:
                return True
            if order.optimistic and order.expires_at <= 1e-12:
                return True
        return False

    def _request_cancel(self, working: WorkingOrder, where: str) -> bool:
        oid = working.acceptance_id
        if not oid:
            return True
        if working.expires_at > 1e-12 and working.ghost:
            return True
        if self.real:
            if not self._can_call_api(priority=True):
                _log(f"cancel rate-throttled for {oid} ({where})")
                return False
            try:
                self._record_api_call()
                self.client.cancel_child_order(self.product, oid)
                self.cancels += 1
            except Exception as exc:
                msg = str(exc)
                if "429" in msg or "Over API" in msg:
                    self._note_429("cancel", msg)
                    return False
                self.api_errors += 1
                _log(f"cancel warn {oid}: {exc}")
                return False
        else:
            self.cancels += 1
        working.expires_at = time.time() + GHOST_OID_TTL_SEC
        if not working.ghost:
            self._park_ghost(working)
            self._clear_working(working.side)
        _append(self.audit_path, {"event": "CANCEL", "ts": _iso(), "side": working.side, "id": oid, "where": where})
        _log(f"[WOBIMM_LIVE] CANCEL {working.side} {oid} ({where})")
        return True

    def _flush_pending_cancels(self) -> None:
        for order in self._tracked_orders():
            if order.optimistic and order.expires_at <= 1e-12:
                if self._request_cancel(order, "predicted_fill_retry"):
                    return

    def _keep_oids(self) -> set:
        return {w.acceptance_id for w in (self.bid, self.ask) if w is not None and w.acceptance_id}

    def _reconcile_venue_orders(self, now: float) -> None:
        """Purge venue ACTIVE OIDs that board-imitation is not quoting."""
        if not self.real:
            return
        if now - self.last_venue_recon < VENUE_RECONCILE_SEC:
            return
        if not self._can_call_api(priority=True):
            return
        try:
            self._record_api_call(kind="poll")
            rows = self.client.get_child_orders(self.product, child_order_state="ACTIVE") or []
        except Exception as exc:
            msg = str(exc)
            if "429" in msg or "Over API" in msg:
                self._note_429("venue_reconcile", msg)
            else:
                self.api_errors += 1
                _log(f"venue reconcile failed: {exc}")
            return
        self.last_venue_recon = now
        counts = {"BUY": 0, "SELL": 0}
        extras: List[Dict[str, Any]] = []
        keep = self._keep_oids()
        for row in rows:
            if not isinstance(row, dict):
                continue
            oid = str(row.get("child_order_acceptance_id") or "")
            side = str(row.get("side") or "").upper()
            if side in counts:
                counts[side] += 1
            if oid and oid not in keep:
                extras.append(row)
        self.venue_active_by_side = counts
        if not extras:
            return
        _log(f"VENUE RECONCILE active={len(rows)} keep={len(keep)} extras={len(extras)} — purge")
        if len(extras) >= 2 or not keep:
            try:
                self._record_api_call()
                self.client.cancel_all_child_orders(self.product)
                self.cancels += 1
                _log("[WOBIMM_LIVE] CANCEL_ALL (venue_purge)")
            except Exception as exc:
                msg = str(exc)
                if "429" in msg or "Over API" in msg:
                    self._note_429("venue_purge", msg)
                else:
                    self.api_errors += 1
                return
            for working in (self.bid, self.ask):
                if working is not None:
                    self._park_ghost(working)
            self.bid = None
            self.ask = None
            ttl = time.time() + GHOST_OID_TTL_SEC
            for ghost in self.ghosts:
                if ghost.expires_at <= 1e-12:
                    ghost.expires_at = ttl
            self.venue_active_by_side = {"BUY": 0, "SELL": 0}
            return
        row = extras[0]
        oid = str(row.get("child_order_acceptance_id") or "")
        side = str(row.get("side") or "BUY")
        orphan = WorkingOrder(
            side=side,
            price=float(row.get("price") or 0.0),
            size=float(row.get("size") or self.size),
            acceptance_id=oid,
            posted_at=now,
            remaining=0.0,
            ghost=True,
            optimistic=True,
            expires_at=0.0,
        )
        self._request_cancel(orphan, "purge_orphan")

    def _process_public_fills(self, public_execs: List[Dict[str, Any]], best_bid: float, best_ask: float) -> None:
        for working in self._tracked_orders():
            hit = public_maker_fill(
                side=working.side,
                price=working.price,
                acceptance_id=working.acceptance_id,
                public_execs=public_execs,
                best_bid=best_bid,
                best_ask=best_ask,
                allow_book=not working.ghost,
            )
            if not hit:
                continue
            src, raw_sz = hit
            remain = working.remaining if working.remaining > 1e-12 else working.size
            take = remain if raw_sz <= 1e-12 else min(raw_sz, remain)
            if take > 1e-12:
                self._adopt_fill(working.side, working.price, take, src, order=working)

    def stop(self, *_a) -> None:
        self.running = False

    def request_stop(self, reason: str) -> None:
        """Operator-only halt. Internal faults must use enter_safe_rest()."""
        if not self._is_operator_stop(reason):
            _log(f"REFUSE self-stop ({reason}) — SAFE_REST instead")
            self.enter_safe_rest(REST_API_SEC, reason, flatten_inventory=False)
            return
        if not self.stop_reason:
            self.stop_reason = reason
        self.running = False
        _log(f"STOP requested: {reason}")

    @staticmethod
    def _is_operator_stop(reason: str) -> bool:
        r = str(reason or "")
        return r == "operator_stop_flag" or r == "SIGINT" or r.startswith("signal_")

    def _can_call_api(self, priority: bool = False, emergency: bool = False) -> bool:
        now = time.time()
        if now < self.api_backoff_until:
            return False
        if emergency:
            return True
        min_interval = MIN_API_INTERVAL_CANCEL_SEC if priority else MIN_API_INTERVAL_SEC
        # Order-slot gate only — read-only polls must not block EXIT/POST.
        if self.last_order_ts > 0 and (now - self.last_order_ts) < min_interval:
            return False
        while self.request_history and now - self.request_history[0] > 300.0:
            self.request_history.popleft()
        req_3 = sum(1 for t in self.request_history if now - t <= 3.0)
        req_60 = sum(1 for t in self.request_history if now - t <= 60.0)
        req_300 = len(self.request_history)
        limit_3 = MAX_PRIORITY_REQ_PER_3S if priority else MAX_REQ_PER_3S
        if req_3 >= limit_3:
            return False
        limit_60 = MAX_PRIORITY_REQ_PER_60S if priority else MAX_REQ_PER_60S
        limit_300 = MAX_PRIORITY_REQ_PER_300S if priority else MAX_REQ_PER_300S
        if req_60 >= limit_60 or req_300 >= limit_300:
            return False
        return True

    def _wait_for_api(self, where: str, timeout_sec: float = 30.0, emergency: bool = False) -> bool:
        """Sleep until a priority/emergency call is allowed. Does not bypass 429 backoff."""
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if self._can_call_api(priority=True, emergency=emergency):
                return True
            now = time.time()
            sleep_s = 0.05
            if now < self.api_backoff_until:
                sleep_s = min(max(0.05, self.api_backoff_until - now + 0.05), 2.0)
            elif self.last_order_ts > 0:
                interval = 0.0 if emergency else MIN_API_INTERVAL_CANCEL_SEC
                gap = interval - (now - self.last_order_ts)
                if gap > 0:
                    sleep_s = min(max(0.02, gap + 0.01), 2.0)
            time.sleep(sleep_s)
        return False

    def _record_api_call(self, *, kind: str = "order") -> None:
        """kind='order' → POST/cancel slot; kind='poll' → read-only GET (no order-slot consume)."""
        ts = time.time()
        self.last_api_ts = ts
        self.request_history.append(ts)
        if kind == "poll":
            self.last_poll_ts = ts
        else:
            self.last_order_ts = ts

    def _rate_ok(self) -> bool:
        return self._can_call_api(priority=False)

    def _note_429(self, where: str, err: str = "") -> None:
        self.api_backoff_until = time.time() + RATE_BACKOFF_SEC
        _log(f"429 backoff {RATE_BACKOFF_SEC:.0f}s ({where}) {err}".strip())
        self.enter_safe_rest(REST_API_SEC, "api_rate_throttled", flatten_inventory=False)

    def venue_snapshot(self, priority: bool = False) -> Tuple[Optional[float], Optional[float], Optional[str]]:
        if not self.real:
            return self.acc.inventory, self.acc.cost_basis_long or self.acc.cost_basis_short, None
        can_call = self._can_call_api(priority=True) if priority else self._rate_ok()
        if not can_call:
            return self.acc.inventory, self.venue_avg, "rate_backoff_suppressed"
        try:
            self._record_api_call(kind="poll")
            rows = self.client.get_positions(self.product) or []
            net, avg = _parse_venue_net(rows)
            return net, avg, None
        except Exception as exc:
            msg = str(exc)
            if "429" in msg or "Over API" in msg:
                self._note_429("positions", msg)
            else:
                self.api_errors += 1
            return None, None, msg

    def refresh_venue(self, *, force: bool = False) -> bool:
        # 429 レートリミット中は建玉照合も完全に止める
        now = time.time()
        is_priority = force or (self.last_pos_poll == 0.0)
        can_call = self._can_call_api(priority=True) if is_priority else self._rate_ok()
        if not can_call:
            return True
        if not force and now - self.last_pos_poll < POS_POLL_SEC:
            return True
        net, avg, err = self.venue_snapshot(priority=is_priority)
        self.last_pos_poll = now
        if err is not None or net is None:
            _log(f"venue poll failed: {err}")
            return False
        # ズレ修正用（Reconciliation）
        self._adopt_venue_net(float(net), float(avg or 0.0))
        if self.real and (force or now - self.last_col_poll >= COLLATERAL_POLL_SEC):
            try:
                self._record_api_call(kind="poll")
                col = self.client.get_collateral() or {}
                self.collateral = float(col.get("collateral") or 0.0)
                self.last_col_poll = now
            except Exception as exc:
                msg = str(exc)
                if "429" in msg or "Over API" in msg:
                    self._note_429("collateral", msg)
                else:
                    self.api_errors += 1
                    _log(f"collateral poll failed: {exc}")
        return True

    def _adopt_venue_net(self, net: float, avg: float) -> None:
        self.venue_net = float(net)
        self.venue_avg = float(avg or 0.0)
        self.acc.inventory = self.venue_net
        self.last_pos_poll = time.time()
        if abs(self.venue_net) > 1e-8 and self.venue_avg > 0:
            if self.venue_net > 0:
                self.acc.cost_basis_long = self.venue_avg
            else:
                self.acc.cost_basis_short = self.venue_avg

    def _pull_venue_truth(self, where: str) -> Optional[float]:
        """GET positions and adopt. None if venue could not be confirmed."""
        if not self.real:
            return float(self.venue_net)
        if not (
            self._can_call_api(priority=True, emergency=True)
            or self._wait_for_api(where, timeout_sec=30.0, emergency=True)
        ):
            return None
        try:
            self._record_api_call(kind="poll")
            rows = self.client.get_positions(self.product) or []
            net, avg = _parse_venue_net(rows)
            self._adopt_venue_net(net, avg)
            return float(self.venue_net)
        except Exception as exc:
            msg = str(exc)
            if "429" in msg or "Over API" in msg:
                self._note_429(where, msg)
            else:
                self.api_errors += 1
                _log(f"{where} venue GET failed: {exc}")
            return None

    def _clear_working(self, side: str) -> None:
        if side == "BUY":
            self.bid = None
        else:
            self.ask = None

    def _working(self, side: str) -> Optional[WorkingOrder]:
        return self.bid if side == "BUY" else self.ask

    def _set_working(self, order: WorkingOrder) -> None:
        if order.side == "BUY":
            self.bid = order
        else:
            self.ask = order

    def _drop_order(self, working: WorkingOrder, side: str) -> None:
        self.ghosts = [g for g in self.ghosts if g.acceptance_id != working.acceptance_id]
        live = self._working(side)
        if live is not None and live.acceptance_id == working.acceptance_id:
            self._clear_working(side)

    def _park_optimistic(self, working: WorkingOrder, side: str) -> None:
        """Predicted fill updates inventory. Cancel the OID; do not free the side until sent."""
        working.remaining = 0.0
        working.optimistic = True
        working.ghost = True
        working.expires_at = 0.0
        self.ghosts = [g for g in self.ghosts if g.acceptance_id != working.acceptance_id]
        self.ghosts.append(working)
        live = self._working(side)
        if live is not None and live.acceptance_id == working.acceptance_id:
            self._clear_working(side)
        _log(f"[WOBIMM_LIVE] predicted fill {side} {working.acceptance_id} — cancel now")
        self._request_cancel(working, "predicted_fill")

    def _adopt_fill(
        self,
        side: str,
        px: float,
        sz: float,
        source: str,
        order: Optional[WorkingOrder] = None,
    ) -> None:
        now = time.time()
        working = order if order is not None else self._working(side)
        if working is not None and working.optimistic and source == "PUBLIC_OID":
            self._drop_order(working, side)
            _log(f"[WOBIMM_LIVE] PUBLIC_OID confirms predicted {side} {working.acceptance_id}")
            _append(
                self.audit_path,
                {
                    "event": "FILL_CONFIRM",
                    "ts": _iso(),
                    "side": side,
                    "px": px,
                    "sz": sz,
                    "source": source,
                    "id": working.acceptance_id,
                },
            )
            return
        if side == "BUY":
            rec = self.acc.on_buy_fill(px, sz, now)
        else:
            rec = self.acc.on_sell_fill(px, sz, now)
        self.fills += 1
        leftover = 0.0
        if working is not None:
            if working.remaining <= 1e-12 and not working.optimistic:
                working.remaining = working.size
            working.remaining = max(0.0, working.remaining - sz)
            leftover = working.remaining
            if leftover > 1e-8:
                _log(f"[WOBIMM_LIVE] PARTIAL {side} +{sz:.4f} rem={leftover:.4f} src={source}")
            elif source in OPTIMISTIC_FILL_SOURCES:
                self._park_optimistic(working, side)
            else:
                self._drop_order(working, side)
        else:
            live = self._working(side)
            if live is None:
                self._clear_working(side)
        if rec:
            rec["source"] = source
            rec["mode"] = "LIVE" if self.real else "PAPER"
            _append(self.ledger_path, rec)
            self.acc.history.append(rec)
            if rec.get("is_win"):
                self.consec_losses = 0
            else:
                self.consec_losses += 1
            icon = "💰" if rec["is_win"] else "⚡"
            _log(
                f"[WOBIMM_LIVE] {icon} {rec['action']} pnl={rec['pnl_bp']:+.2f}bp "
                f"({rec['pnl_jpy']:+.1f}円) Inv={self.acc.inventory:+.3f}btc src={source}"
            )
        else:
            _log(f"[WOBIMM_LIVE] {side} FILLED @ {px:,.0f} Inv={self.acc.inventory:+.3f}btc src={source}")
        _append(
            self.audit_path,
            {
                "event": "FILL",
                "ts": _iso(),
                "side": side,
                "px": px,
                "sz": sz,
                "source": source,
                "remaining": leftover,
            },
        )
        self.venue_net = self.acc.inventory
        if source in OPTIMISTIC_FILL_SOURCES:
            self.last_pos_poll = 0.0

    def _known_orders(self) -> List[WorkingOrder]:
        return self._tracked_orders()

    def _cancel_known_orders(self, where: str) -> Tuple[bool, str]:
        """Cancel OIDs the board-imitation still holds. Empty local is a skip, not a GET."""
        known = self._known_orders()
        if not known:
            return True, "no_known_orders"
        if self.real:
            emergency = where.startswith("flatten") or where.startswith("unwind")
            if not self._can_call_api(priority=True, emergency=emergency):
                if emergency and self._wait_for_api(where, timeout_sec=30.0, emergency=True):
                    pass
                else:
                    _log(f"cancel_all rate-throttled ({where})")
                    return False, "skip_cancel_all_rate_limited"
            try:
                self._record_api_call()
                self.client.cancel_all_child_orders(self.product)
                self.cancels += 1
            except Exception as exc:
                msg = str(exc)
                if "429" in msg or "Over API" in msg:
                    self._note_429(where, msg)
                else:
                    self.api_errors += 1
                    _log(f"cancel_all warn ({where}): {exc}")
                return False, f"cancel_all_err:{msg}"
        else:
            self.cancels += 1
        now = time.time()
        for working in (self.bid, self.ask):
            if working is not None:
                self._park_ghost(working)
        self.bid = None
        self.ask = None
        for ghost in self.ghosts:
            if ghost.expires_at <= 1e-12:
                ghost.expires_at = now + GHOST_OID_TTL_SEC
        _append(self.audit_path, {"event": "CANCEL_ALL", "ts": _iso(), "where": where, "n": len(known)})
        _log(f"[WOBIMM_LIVE] CANCEL_ALL ({where}) n={len(known)}")
        return True, "cancel_all"

    def in_loss_rest(self, now: Optional[float] = None) -> bool:
        return self.in_safe_rest(now)

    def in_safe_rest(self, now: Optional[float] = None) -> bool:
        return float(now or time.time()) < self.loss_rest_until

    def enter_safe_rest(
        self,
        duration_sec: float,
        reason: str,
        flatten_inventory: bool = False,
        now: Optional[float] = None,
    ) -> None:
        """Pull quotes and rest. Never exits the process."""
        now = float(now if now is not None else time.time())
        until = now + float(duration_sec)
        if self._rest_lock:
            if until > self.loss_rest_until:
                self.loss_rest_until = until
                self.rest_reason = reason
            return
        if self.in_safe_rest(now) and self.rest_reason == reason and until <= self.loss_rest_until + 1e-9:
            return
        self._rest_lock = True
        try:
            self.loss_rest_until = max(self.loss_rest_until, until)
            self.rest_reason = reason
            _log(
                f"[SAFE_REST] {duration_sec:.0f}s reason={reason} "
                f"inv={self.acc.inventory:+.4f} flatten={flatten_inventory}"
            )
            self._cancel_known_orders(f"rest_{reason}")
            if flatten_inventory:
                self.flatten(f"safe_rest:{reason}")
            _append(
                self.audit_path,
                {
                    "event": "SAFE_REST",
                    "ts": _iso(),
                    "sec": duration_sec,
                    "reason": reason,
                    "inv": self.acc.inventory,
                    "flatten": flatten_inventory,
                },
            )
            try:
                self.send_discord("rest")
            except Exception:
                pass
        finally:
            self._rest_lock = False

    def _maybe_resume_safe_rest(self, now: float) -> None:
        if self.loss_rest_until <= 0 or now < self.loss_rest_until:
            return
        reason = self.rest_reason
        left = self.consec_losses
        self.loss_rest_until = 0.0
        self.rest_reason = ""
        if reason in ("4_consec_losses", "consec_losses"):
            self.consec_losses = 0
        if reason == "cum_loss_limit":
            self.pnl_rest_line_bp = float(self.acc.total_pnl_bp) + STOP_PNL_BP
            self.pnl_rest_line_jpy = float(self.acc.total_pnl_jpy) + STOP_PNL_JPY
        if reason in {"api_error", "api_rate_throttled", "order_reject", "order_submit_unknown"}:
            self.api_errors = 0
            self.rejects = 0
        _log(
            f"[SAFE_REST] ended reason={reason} — resume quoting "
            f"(cleared {left} consec, inv={self.acc.inventory:+.4f} known={len(self._known_orders())})"
        )
        try:
            self.send_discord("resume")
        except Exception:
            pass

    def _maybe_handle_loss_rest(self, now: float) -> None:
        self._maybe_resume_safe_rest(now)
        if self.in_safe_rest(now):
            return
        if self.consec_losses < STOP_CONSEC_LOSS:
            return
        self.enter_safe_rest(LOSS_REST_SEC, "consec_losses", flatten_inventory=False, now=now)

    def maybe_trigger_safe_rest(self, m: Dict[str, Any]) -> None:
        if self.in_safe_rest():
            return
        if float(m["pnl_jpy"]) <= self.pnl_rest_line_jpy or float(m["pnl_bp"]) <= self.pnl_rest_line_bp:
            self.enter_safe_rest(REST_PNL_SEC, "cum_loss_limit", flatten_inventory=True)
            return
        if self.api_errors >= MAX_API_ERRORS or self.rejects >= MAX_REJECTS:
            self.enter_safe_rest(REST_API_SEC, "api_error", flatten_inventory=False)
            return
        if abs(self.venue_net) > MAX_INV_BTC + 1e-8:
            self.enter_safe_rest(REST_INV_SEC, "inventory_over_cap", flatten_inventory=True)
            return
        if self.real and self.collateral and self.collateral < MIN_COLLATERAL_JPY:
            self.enter_safe_rest(REST_COLLATERAL_SEC, "collateral", flatten_inventory=True)

    def _emergency_cancel_all(self) -> None:
        """One-shot cancel_all. Never two individual cancels."""
        if not self.bid and not self.ask and not self.ghosts:
            return
        if self.real:
            if not self._can_call_api(priority=True):
                _log("cancel_all rate-throttled")
                return
            try:
                self._record_api_call()
                self.client.cancel_all_child_orders(self.product)
                self.cancels += 1
            except Exception as exc:
                msg = str(exc)
                if "429" in msg or "Over API" in msg:
                    self._note_429("cancel_all", msg)
                    return
                self.api_errors += 1
                _log(f"cancel_all warn: {exc}")
                return
        else:
            self.cancels += 1
        for working in (self.bid, self.ask):
            if working is not None:
                self._park_ghost(working)
        self.bid = None
        self.ask = None
        _append(self.audit_path, {"event": "CANCEL_ALL", "ts": _iso()})
        _log("[WOBIMM_LIVE] CANCEL_ALL (emergency)")

    def _cancel_and_reconcile(self, working: WorkingOrder) -> None:
        self._request_cancel(working, working.side)

    def _post_limit(self, side: str, price: float, wall_price: float = 0.0, now: float = 0.0) -> None:
        if self.in_loss_rest(now or time.time()):
            return
        if self._working(side) is not None or self._side_blocked(side):
            return
        other = self.bid if side == "BUY" else self.ask
        if other is not None and other.side == side:
            return
        if price <= 0:
            return
        projected = worst_case_net(self.venue_net, self._tracked_orders(), side, self.size)
        if abs(projected) > MAX_INV_BTC + 1e-8:
            _log(
                f"skip {side} post: worst-case inv {projected:+.4f} "
                f"(confirmed={self.venue_net:+.4f} reserved={reserved_size(self._tracked_orders(), side):.4f}) exceeds cap"
            )
            return
        if abs(self.venue_net) > MAX_INV_BTC + 1e-8:
            self.enter_safe_rest(REST_INV_SEC, "inventory_over_cap", flatten_inventory=True)
            return
        if self.real and self.collateral and self.collateral < MIN_COLLATERAL_JPY:
            self.enter_safe_rest(REST_COLLATERAL_SEC, "collateral", flatten_inventory=True)
            return
        if self.real and not self._can_call_api(priority=False):
            return
        self.posts += 1
        now_ts = float(now or time.time())
        self.last_post_ts[side] = now_ts
        oid = None
        try:
            if self.real:
                assert_wobimm_limit("LIMIT")
                self._record_api_call()
                res = self.client.send_order(self.product, side, self.size, "LIMIT", price=price)
                oid = (res or {}).get("child_order_acceptance_id")
                if not oid:
                    self.rejects += 1
                    _append(self.audit_path, {"event": "ORDER_REJECT", "ts": _iso(), "data": res})
                    self.enter_safe_rest(REST_API_SEC, "order_reject", flatten_inventory=False)
                    return
            else:
                oid = f"SIM-{side}-{int(time.time() * 1000)}-{self.posts}"
            self._set_working(
                WorkingOrder(
                    side=side,
                    price=float(price),
                    size=self.size,
                    acceptance_id=str(oid),
                    posted_at=now_ts,
                    wall_price=float(wall_price),
                    remaining=self.size,
                )
            )
            _append(
                self.audit_path,
                {"event": "ORDER_POSTED", "ts": _iso(), "side": side, "px": price, "id": oid, "wall": wall_price},
            )
            _log(f"[WOBIMM_LIVE] POST LIMIT {side} {self.size} @ {price:,.0f} (wall={wall_price:,.0f}) id={oid}")
        except OrderSubmitUnknownError as exc:
            self.api_errors += 1
            _append(self.audit_path, {"event": "ORDER_UNKNOWN", "ts": _iso(), "err": str(exc)})
            self.enter_safe_rest(REST_API_SEC, "order_submit_unknown", flatten_inventory=False)
        except Exception as exc:
            msg = str(exc)
            _append(self.audit_path, {"event": "ORDER_ERROR", "ts": _iso(), "err": msg})
            if "429" in msg or "Over API" in msg:
                self._note_429("post", msg)
                return
            if is_margin_insufficient(msg):
                _log(f"skip {side} post: margin insufficient (inv={self.venue_net:+.4f})")
                self.side_post_cooldown_until[side] = now_ts + POST_COOLDOWN_PER_SIDE_SEC
                return
            self.api_errors += 1
            self.rejects += 1
            self.enter_safe_rest(REST_API_SEC, "api_error", flatten_inventory=False)

    def _read_depth(self) -> Tuple[List[Dict[str, float]], List[Dict[str, float]], float]:
        if not FEEDER_LATEST.exists():
            return [], [], 1e9
        try:
            age = time.time() - FEEDER_LATEST.stat().st_mtime
            raw = json.loads(FEEDER_LATEST.read_text(encoding="utf-8"))
            bids = raw.get("bids", [])[:10]
            asks = raw.get("asks", [])[:10]
            return bids, asks, age
        except Exception:
            return [], [], 1e9

    def evaluate_working_order_lifecycle(
        self,
        working: WorkingOrder,
        target_price: float,
        target_wall: float,
        best_bid: float,
        best_ask: float,
        levels: Optional[List[Dict[str, float]]] = None,
        wobi: float = 0.0,
        ofi: float = 0.0,
    ) -> Optional[str]:
        """発注済み指値（working_bid / working_ask）の動的自律航法。
        居座りを排し、板の現実に基づいて維持・撤回を毎ミリ秒判定する。
        """
        side = working.side.upper()
        order_px = working.price

        # 1. 大口防衛壁の動的追従 / 崩落検知（SHIELD_WALL_COLLAPSE）
        if wall_collapsed(side, working.wall_price, levels):
            return "SHIELD_WALL_COLLAPSE"

        # 2. 板離れ自律回収（EXCESSIVE_DISTANCE_DECAY）
        if board_distance_stale(side, order_px, best_bid, best_ask):
            return "EXCESSIVE_DISTANCE_DECAY"

        # 3. 目標価格乖離（TARGET_DRIFT）
        if quote_stale(order_px, target_price, working.wall_price, target_wall):
            return "TARGET_DRIFT"

        # Reduce-only unwind quotes sit inside the spread. Do not yank them
        # for HOL / thin-book pull — that fights aggressive maker (CSR-637 C).
        reduce_side = (self.reduce_only_side or "").upper()
        if reduce_side and reduce_side == side:
            return None

        # 4. キュー先頭化＆直前毒性チェック（HEAD_OF_LINE_TOXIC_SURGE）
        is_at_head = (side == "BUY" and abs(order_px - best_bid) <= 1.0) or (
            side == "SELL" and abs(order_px - best_ask) <= 1.0
        )
        if is_at_head:
            if (side == "BUY" and (wobi < -0.45 or ofi < -0.08)) or (
                side == "SELL" and (wobi > 0.45 or ofi > 0.08)
            ):
                return "HEAD_OF_LINE_TOXIC_SURGE"

        # 5. 板蒸発・先回り退避（CANCEL_RUNAWAY_PULL）
        if levels:
            depth_ahead = sum(float(lvl.get("size", 0.0)) for lvl in levels[:2])
            if depth_ahead < 0.015:
                return "CANCEL_RUNAWAY_PULL"

        return None

    def evaluate_dynamic_position_unwind(
        self,
        bids: List[Dict[str, float]],
        asks: List[Dict[str, float]],
        wobi: float,
        ofi: float,
        now: float,
    ) -> Optional[str]:
        """時間軸完全排除の動的エグジット判定。
        タイマーを持たず、板の防衛壁の生死とオーダーフローだけでポジションの生死を決定する。
        """
        net = float(self.venue_net)
        if abs(net) < 1e-8:
            return None

        pos_side = "LONG" if net > 0 else "SHORT"

        # 条件1: ポジションを支える背後サポート壁の完全崩落（UNWIND_SUPPORT_COLLAPSE）
        if pos_side == "LONG":
            support_vol = sum(float(b.get("size", 0.0)) for b in bids[:3])
            oppose_vol = sum(float(a.get("size", 0.0)) for a in asks[:3])
            if support_vol < 0.03 and oppose_vol > 0.15:
                return "UNWIND_SUPPORT_COLLAPSE"
        else:
            support_vol = sum(float(a.get("size", 0.0)) for a in asks[:3])
            oppose_vol = sum(float(b.get("size", 0.0)) for b in bids[:3])
            if support_vol < 0.03 and oppose_vol > 0.15:
                return "UNWIND_SUPPORT_COLLAPSE"

        # 条件2: OFI（注文流不均衡）の致命的な逆流（UNWIND_TOXIC_OFI_REVERSAL）
        if (pos_side == "LONG" and ofi < -0.15) or (pos_side == "SHORT" and ofi > 0.15):
            return "UNWIND_TOXIC_OFI_REVERSAL"

        # 条件3: WOBIの敵方極大反転（UNWIND_WOBI_BEARISH_FLIP）
        if (pos_side == "LONG" and wobi < -0.60) or (pos_side == "SHORT" and wobi > 0.60):
            return "UNWIND_WOBI_BEARISH_FLIP"

        return None

    def _clear_escalate_state(self) -> None:
        self.reduce_only_side = None
        self.reduce_only_reason = ""
        self.reduce_armed_at = 0.0
        self.unwind_hits = 0
        self.escalate_market_sent = False

    def _arm_reduce_only(self, net: float, reason: str) -> None:
        """Quote only the inventory-reducing side. Maker LIMIT until ESCALATE."""
        if abs(net) < 1e-8:
            self._clear_escalate_state()
            return
        side = "SELL" if net > 0 else "BUY"
        if self.reduce_only_side is None:
            self.reduce_armed_at = time.time()
            self.escalate_market_sent = False
        self.reduce_only_side = side
        self.reduce_only_reason = reason
        self.side_post_cooldown_until[side] = 0.0
        self.last_post_ts[side] = 0.0
        add_side = "BUY" if side == "SELL" else "SELL"
        working = self._working(add_side)
        if working:
            self._cancel_and_reconcile(working)
        _log(
            f"[WOBIMM_LIVE] REDUCE_ONLY {side} venue={net:+.4f} ({reason}) — maker LIMIT until ESCALATE"
        )
        _append(
            self.audit_path,
            {
                "event": "REDUCE_ONLY",
                "reason": reason,
                "side": side,
                "venue_net": float(net),
                "ts": _iso(),
            },
        )

    def _apply_reduce_only_quote(
        self,
        quote: MMQuote,
        book_bid: float,
        book_ask: float,
        bids: Optional[List[Dict[str, float]]] = None,
        asks: Optional[List[Dict[str, float]]] = None,
    ) -> MMQuote:
        side = self.reduce_only_side
        if side == "SELL":
            quote.has_bid = False
            quote.bid_price = 0.0
            quote.pull_reason_bid = f"REDUCE_ONLY ({self.reduce_only_reason})"
            px, why = aggressive_unwind_limit_px("SELL", book_bid, book_ask, bids, asks)
            if px > 0:
                quote.has_ask = True
                quote.ask_price = float(px)
                quote.pull_reason_ask = why
            elif book_ask > 0:
                quote.has_ask = True
                quote.ask_price = float(book_ask)
                quote.pull_reason_ask = "UNWIND_JOIN"
        elif side == "BUY":
            quote.has_ask = False
            quote.ask_price = 0.0
            quote.pull_reason_ask = f"REDUCE_ONLY ({self.reduce_only_reason})"
            px, why = aggressive_unwind_limit_px("BUY", book_bid, book_ask, asks, bids)
            if px > 0:
                quote.has_bid = True
                quote.bid_price = float(px)
                quote.pull_reason_bid = why
            elif book_bid > 0:
                quote.has_bid = True
                quote.bid_price = float(book_bid)
                quote.pull_reason_bid = "UNWIND_JOIN"
        return quote

    def _execute_smart_unwind(self, reason: str) -> None:
        """Venue-truth reduce-only. Maker LIMIT. MARKET only via ESCALATE."""
        now_ts = time.time()
        if now_ts < self.unwind_cooldown_until:
            return
        local_net = float(self.venue_net)
        if abs(local_net) < 1e-8:
            self._clear_escalate_state()
            return

        net = local_net
        if self.real:
            pulled = self._pull_venue_truth(f"unwind_get_{reason}")
            if pulled is None:
                _log("[WOBIMM_LIVE] UNWIND blocked — venue GET failed, SAFE_REST")
                self.enter_safe_rest(REST_API_SEC, "unwind_venue_unsynced", flatten_inventory=False)
                self.unwind_cooldown_until = time.time() + UNWIND_COOLDOWN_SEC
                return
            net = float(pulled)
            local_sign = _position_sign(local_net)
            venue_sign = _position_sign(net)
            if venue_sign == 0:
                _log(f"[WOBIMM_LIVE] UNWIND skip — venue flat after GET (local={local_net:+.4f})")
                self._clear_escalate_state()
                self.unwind_cooldown_until = time.time() + UNWIND_COOLDOWN_SEC
                return
            if local_sign != 0 and venue_sign != local_sign:
                _log(
                    f"[WOBIMM_LIVE] UNWIND REFUSE wrong-side "
                    f"local={local_net:+.4f} venue={net:+.4f} — adopt, no MARKET"
                )
                self._cancel_known_orders(f"unwind_mismatch_{reason}")
                self.venue_net = net
                self.acc.inventory = net
                self.ghosts = [g for g in self.ghosts if not g.optimistic]
                self.enter_safe_rest(REST_MISMATCH_SEC, "inventory_mismatch", flatten_inventory=False)
                self.unwind_cooldown_until = time.time() + UNWIND_COOLDOWN_SEC
                _append(
                    self.audit_path,
                    {
                        "event": "DYNAMIC_UNWIND_REFUSED",
                        "reason": reason,
                        "local_net": local_net,
                        "venue_net": net,
                        "ts": _iso(),
                    },
                )
                return

        if abs(net) < 1e-8:
            self._clear_escalate_state()
            return
        self._arm_reduce_only(net, reason)
        self.unwind_cooldown_until = time.time() + UNWIND_COOLDOWN_SEC

    def _maybe_send_escalate_market(self, mid: float, unwind_now: bool, now: float) -> None:
        """One MARKET of the full venue_net. GET + sign check. No resend."""
        net = float(self.venue_net)
        if abs(net) < 1e-8:
            self._clear_escalate_state()
            return
        armed_at = float(self.reduce_armed_at or 0.0)
        if armed_at <= 0:
            return
        entry = float(self.venue_avg or 0.0)
        if entry <= 0:
            entry = float(self.acc.cost_basis_long if net > 0 else self.acc.cost_basis_short or 0.0)
        adverse = unrealized_adverse_bp(net, entry, mid)
        action = decide_escalate(
            unwind_now=unwind_now,
            unwind_hits=int(self.unwind_hits),
            armed_age_sec=now - armed_at,
            adverse_bp=adverse,
            market_sent=bool(self.escalate_market_sent),
        )
        if action != "MARKET":
            return
        if self.escalate_market_sent:
            return

        if self.real:
            pulled = self._pull_venue_truth("escalate_get")
            if pulled is None:
                _log("[WOBIMM_LIVE] ESCALATE blocked — venue GET failed, SAFE_REST")
                self.enter_safe_rest(REST_API_SEC, "escalate_venue_unsynced", flatten_inventory=False)
                return
            local_sign = _position_sign(net)
            venue_sign = _position_sign(pulled)
            if venue_sign == 0:
                _log("[WOBIMM_LIVE] ESCALATE skip — venue flat after GET")
                self._clear_escalate_state()
                return
            if local_sign != 0 and venue_sign != local_sign:
                _log(
                    f"[WOBIMM_LIVE] ESCALATE REFUSE wrong-side "
                    f"local={net:+.4f} venue={pulled:+.4f} — adopt, no MARKET"
                )
                self._cancel_known_orders("escalate_mismatch")
                self.venue_net = pulled
                self.acc.inventory = pulled
                self.ghosts = [g for g in self.ghosts if not g.optimistic]
                self.enter_safe_rest(REST_MISMATCH_SEC, "inventory_mismatch", flatten_inventory=False)
                _append(
                    self.audit_path,
                    {
                        "event": "ESCALATE_REFUSED",
                        "reason": "sign_mismatch",
                        "local_net": net,
                        "venue_net": pulled,
                        "ts": _iso(),
                    },
                )
                return
            net = float(pulled)

        side = "SELL" if net > 0 else "BUY"
        action = escalate_action(net)
        size = escalate_sweep_size(net, lot=float(self.size), max_inv=MAX_INV_BTC)
        if self.real:
            cap = float(getattr(self.client, "max_order_size", MAX_INV_BTC) or MAX_INV_BTC)
            size = min(size, cap)
        if size < 1e-8:
            return
        self.escalate_market_sent = True
        self._emergency_cancel_all()
        try:
            if self.real:
                if not self._wait_for_api("escalate_market", timeout_sec=30.0, emergency=True):
                    _log("[WOBIMM_LIVE] ESCALATE MARKET skipped — API window")
                    return
                self._record_api_call()
                res = self.client.send_order(self.product, side, size, "MARKET")
                oid = (res or {}).get("child_order_acceptance_id")
                if not oid:
                    self.rejects += 1
                    _append(self.audit_path, {"event": "ESCALATE_REJECT", "ts": _iso(), "data": res})
                    self.enter_safe_rest(REST_API_SEC, "order_reject", flatten_inventory=False)
                    return
            else:
                res = {"status": "SIMULATED"}
                oid = f"SIM-ESC-{side}-{int(now * 1000)}"
            self.escalate_markets += 1
            _append(
                self.audit_path,
                {
                    "event": "ESCALATE_MARKET",
                    "ts": _iso(),
                    "action": action,
                    "side": side,
                    "sz": size,
                    "venue_net": float(net),
                    "id": oid,
                    "adverse_bp": adverse,
                    "unwind_hits": self.unwind_hits,
                    "reason": self.reduce_only_reason,
                },
            )
            _log(
                f"[WOBIMM_LIVE] ESCALATE MARKET {action} {side} {size} "
                f"venue={net:+.4f} adverse={adverse:.1f}bp hits={self.unwind_hits} id={oid}"
            )
        except OrderSubmitUnknownError as exc:
            _append(self.audit_path, {"event": "ESCALATE_UNKNOWN", "ts": _iso(), "err": str(exc)})
            self.enter_safe_rest(REST_API_SEC, "order_submit_unknown", flatten_inventory=False)
            return
        except Exception as exc:
            msg = str(exc)
            _append(self.audit_path, {"event": "ESCALATE_ERROR", "ts": _iso(), "err": msg})
            if "429" in msg or "Over API" in msg:
                self._note_429("escalate_market", msg)
                return
            self.api_errors += 1
            self.enter_safe_rest(REST_API_SEC, "api_error", flatten_inventory=False)
            return

        if self.real:
            confirmed = self._pull_venue_truth("escalate_confirm")
            _log(f"[WOBIMM_LIVE] ESCALATE confirm venue={confirmed}")
            if confirmed is not None and abs(confirmed) < 1e-8:
                self._clear_escalate_state()

    def _sync_side(
        self,
        side: str,
        want: bool,
        price: float,
        best_market_px: float,
        now: float,
        wall_price: float = 0.0,
        levels: Optional[List[Dict[str, float]]] = None,
        best_bid: float = 0.0,
        best_ask: float = 0.0,
        wobi: float = 0.0,
        ofi: float = 0.0,
    ) -> None:
        projected = worst_case_net(self.venue_net, self._tracked_orders(), side, self.size)
        inventory_overlimit = abs(projected) > MAX_INV_BTC + 1e-8
        if want and inventory_overlimit:
            want = False
        working = self._working(side)

        # 1. 毒性 / 在庫超過 / 板がこの側を要らない → 即座に引く（時間タイマー依存を撤廃）
        if not want:
            if working:
                self._cancel_and_reconcile(working)
                self.side_post_cooldown_until[side] = now + TOXIC_COOLDOWN_SEC
            return

        # 2. 予測fillの未cancel OIDがある側には出さない
        if working is None and self._side_blocked(side):
            return

        # 3. 出したあとも板を見る。板模倣主導の動的自律航法（Active Quoting）
        if working:
            lifecycle_reason = self.evaluate_working_order_lifecycle(
                working,
                target_price=price,
                target_wall=wall_price,
                best_bid=best_bid,
                best_ask=best_ask,
                levels=levels,
                wobi=wobi,
                ofi=ofi,
            )
            if lifecycle_reason:
                if not lifecycle_yank_allowed(lifecycle_reason, working.posted_at, now):
                    self.quote_holds += 1
                    return
                cancelled = self._request_cancel(working, lifecycle_reason)
                if cancelled and lifecycle_reason in NAV_YANK_REASONS:
                    # Allow a replace. Toxic `not want` still uses 60s POST_COOLDOWN.
                    self.side_replace_ok[side] = True
                    self.side_post_cooldown_until[side] = now + REPLACE_COOLDOWN_SEC
            return

        # 4. 新規指値（非対称クールダウン: POST側でのみレート・チャタリング制御）
        if now < self.side_post_cooldown_until.get(side, 0.0):
            return
        replacing = bool(self.side_replace_ok.get(side))
        if not replacing and (now - self.last_post_ts.get(side, 0.0)) < POST_COOLDOWN_PER_SIDE_SEC:
            return
        if replacing:
            self.replace_posts += 1
            self.side_replace_ok[side] = False
        self._post_limit(side, price, wall_price=wall_price, now=now)

    def flatten(self, reason: str = "") -> Dict[str, Any]:
        """Cancel quotes and adopt venue. Never MARKET.

        Residual inventory is reduced later by maker LIMIT (reduce-only).
        """
        detail: Dict[str, Any] = {
            "reason": reason,
            "ts": _iso(),
            "actions": [],
            "source": "venue_truth_guaranteed",
            "flat_ok": False,
        }
        _log(f"[FLATTEN] Starting absolute flatten (reason={reason})")

        now = time.time()
        is_429 = "429" in str(reason) or "Over API" in str(reason) or (now < self.api_backoff_until)
        if is_429:
            detail["actions"].append("skip_flatten_on_429_backoff")
            detail["venue_net_before"] = float(self.acc.inventory)
            detail["venue_net_after"] = float(self.acc.inventory)
            detail["flat_ok"] = False
            detail["leftover_unconfirmed"] = True
            _append(self.audit_path, {"event": "FLATTEN", "ts": _iso(), "data": detail})
            _write_json(self.flatten_last_path, detail)
            return detail

        known = self._known_orders()
        detail["known_orders"] = [
            {
                "id": w.acceptance_id,
                "side": w.side,
                "remaining": w.remaining,
                "optimistic": w.optimistic,
            }
            for w in known
        ]
        detail["venue_net_before"] = float(self.acc.inventory)

        # -------------------------------------------------------------
        # Paper / Simulation mode
        # -------------------------------------------------------------
        if not self.real:
            self.bid = None
            self.ask = None
            self.ghosts = []
            net = float(self.acc.inventory)
            if abs(net) > 1e-8:
                detail["actions"].append({"flatten_market": "SIMULATED"})
                now_ts = time.time()
                px = self.venue_avg if self.venue_avg > 0 else (
                    self.acc.cost_basis_long or self.acc.cost_basis_short or 12000000.0
                )
                if not self.acc.cost_basis_long and net > 0:
                    self.acc.cost_basis_long = px
                if not self.acc.cost_basis_short and net < 0:
                    self.acc.cost_basis_short = px
                if net > 0:
                    self.acc.on_sell_fill(px, abs(net), now_ts, is_maker=False)
                elif net < 0:
                    self.acc.on_buy_fill(px, abs(net), now_ts, is_maker=False)
            self.venue_net = float(self.acc.inventory)
            detail["venue_net_after"] = self.venue_net
            detail["flat_ok"] = abs(self.venue_net) < 1e-8
            detail["leftover_unconfirmed"] = not detail["flat_ok"]
            _append(self.audit_path, {"event": "FLATTEN", "ts": _iso(), "data": detail})
            _write_json(self.flatten_last_path, detail)
            return detail

        # -------------------------------------------------------------
        # Real Mode: Step 1 - Cancel ALL open orders unconditionally (Max 5 retries)
        # -------------------------------------------------------------
        max_cxl_retries = 5
        for attempt in range(1, max_cxl_retries + 1):
            try:
                # APIインターバル待機（直前 ORDER から MIN_API_INTERVAL_SEC）
                now = time.time()
                if self.last_order_ts > 0 and (now - self.last_order_ts) < MIN_API_INTERVAL_SEC:
                    time.sleep(MIN_API_INTERVAL_SEC - (now - self.last_order_ts))

                self._record_api_call(kind="order")
                self.client.cancel_all_child_orders(self.product)
                self.cancels += 1
                detail["actions"].append(f"cancel_all_success_attempt_{attempt}")
                if not known:
                    detail["actions"].append("unconditional_cancel_all")
                else:
                    detail["actions"].append("cancel_all")
                _log(f"[FLATTEN] cancel_all succeeded on attempt {attempt}")
                break
            except Exception as exc:
                msg = str(exc)
                _log(f"[FLATTEN] cancel_all failed attempt {attempt}/{max_cxl_retries}: {msg}")
                detail["actions"].append(f"cancel_all_failed_attempt_{attempt}:{msg}")
                if "429" in msg or "Over API" in msg:
                    self._note_429("flatten_cxl", msg)
                else:
                    self.api_errors += 1
                time.sleep(MIN_API_INTERVAL_SEC)

        # ローカル注文スロット・ゴーストを強制クリア
        self.bid = None
        self.ask = None
        self.ghosts = []

        # -------------------------------------------------------------
        # Real Mode: Step 2 - GET / adopt. Never MARKET.
        # Leftover is reduced later by maker LIMIT (reduce-only).
        # -------------------------------------------------------------
        verify_venue = getattr(self, "verify_venue_on_flatten", True)

        if verify_venue:
            now = time.time()
            if self.last_api_ts > 0 and (now - self.last_api_ts) < MIN_API_INTERVAL_SEC:
                time.sleep(MIN_API_INTERVAL_SEC - (now - self.last_api_ts))
            pulled = self._pull_venue_truth("flatten_get")
            if pulled is None:
                detail["flat_ok"] = False
                detail["leftover_unconfirmed"] = True
                detail["actions"].append("venue_get_failed")
                _log("[FLATTEN] venue GET failed — no MARKET, leftover unconfirmed")
            elif abs(pulled) < 1e-8:
                detail["flat_ok"] = True
                detail["venue_net_after"] = 0.0
                detail["leftover_unconfirmed"] = False
                _log("[FLATTEN] Venue positions confirmed flat (0.0000 BTC)")
            else:
                self._arm_reduce_only(pulled, "flatten")
                detail["flat_ok"] = False
                detail["leftover_unconfirmed"] = True
                detail["venue_net_after"] = float(pulled)
                detail["venue_net_check_1"] = float(pulled)
                detail["actions"].append({"reduce_only": self.reduce_only_side, "venue_net": float(pulled)})
                _log(f"[FLATTEN] Residual {pulled:+.4f} — LIMIT reduce-only {self.reduce_only_side}, no MARKET")
        else:
            net = float(self.acc.inventory)
            if abs(net) < 1e-8:
                detail["flat_ok"] = True
                detail["leftover_unconfirmed"] = False
            else:
                self._arm_reduce_only(net, "flatten")
                detail["flat_ok"] = False
                detail["leftover_unconfirmed"] = True
                detail["venue_net_after"] = net
                detail["actions"].append({"reduce_only": self.reduce_only_side, "local_net": net})
                _log(f"[FLATTEN] local residual {net:+.4f} — LIMIT reduce-only, no MARKET")

        if detail["flat_ok"]:
            self.venue_net = 0.0
            self.acc.inventory = 0.0
            self._clear_escalate_state()
            detail["venue_net_after"] = 0.0
            detail["leftover_unconfirmed"] = False
        else:
            detail.setdefault("venue_net_after", self.venue_net)
            detail["leftover_unconfirmed"] = True
            _log("[FLATTEN] leftover kept for LIMIT reduce-only — no MARKET sweep")

        _append(self.audit_path, {"event": "FLATTEN", "ts": _iso(), "data": detail})
        _write_json(self.flatten_last_path, detail)
        return detail

    def check_stops(self, m: Dict[str, Any]) -> Optional[str]:
        if STOP_FLAG.exists():
            return "operator_stop_flag"
        return None

    def metrics(self) -> Dict[str, Any]:
        n = self.acc.total_trades
        wr = (self.acc.winning_trades / n * 100.0) if n else 0.0
        ev = (self.acc.total_pnl_bp / n) if n else 0.0
        sd = _sharpe_dd_from_hist(self.acc.history)
        now = time.time()
        req_60 = sum(1 for t in self.request_history if now - t <= 60.0)
        req_300 = len(self.request_history)
        return {
            "ts_jst": _iso(),
            "model": "WOBIMM",
            "mode": "LIVE" if self.real else "PAPER",
            "wire": "YES" if self.real else "NO",
            "elapsed_hours": round((time.time() - self.t0) / 3600.0, 3),
            "market_source": self.market_source,
            "pnl_bp": round(self.acc.total_pnl_bp, 2),
            "pnl_jpy": round(self.acc.total_pnl_jpy, 1),
            "ev_bp": round(ev, 4),
            "win_rate_pct": round(wr, 1),
            "total_trades": n,
            "winning_trades": self.acc.winning_trades,
            "sharpe": sd["sharpe"],
            "max_dd_bp": sd["max_dd_bp"],
            "inventory_btc": round(self.venue_net, 4),
            "venue_avg": round(self.venue_avg, 1),
            "collateral": round(self.collateral, 1),
            "posts": self.posts,
            "cancels": self.cancels,
            "fills": self.fills,
            "toxicity_pulls": self.toxicity_pulls,
            "ml_bid_vetoes": getattr(self, "ml_bid_vetoes", 0),
            "ml_ask_vetoes": getattr(self, "ml_ask_vetoes", 0),
            "ml": getattr(self, "last_ml", {}),
            "maker_guards": self.maker_guards,
            "escalate_markets": self.escalate_markets,
            "buy_waits": self.buy_waits,
            "cover_waits": self.cover_waits,
            "quote_holds": self.quote_holds,
            "replace_posts": self.replace_posts,
            "unwind_hits": self.unwind_hits,
            "reduce_only": self.reduce_only_side,
            "api_errors": self.api_errors,
            "rejects": self.rejects,
            "consec_losses": self.consec_losses,
            "loss_rest_sec_left": round(max(0.0, self.loss_rest_until - now), 1),
            "rest_reason": self.rest_reason or None,
            "safe_rest": bool(self.in_safe_rest(now)),
            "known_orders": len(self._known_orders()),
            "api_req_60s": req_60,
            "api_req_300s": req_300,
            "is_toxic_bid": self.is_toxic_bid,
            "is_toxic_ask": self.is_toxic_ask,
            "working_bid": None if not self.bid else {"px": self.bid.price, "id": self.bid.acceptance_id},
            "working_ask": None if not self.ask else {"px": self.ask.price, "id": self.ask.acceptance_id},
            "latest_quote": {
                "bid": self.curr_quote.bid_price,
                "ask": self.curr_quote.ask_price,
                "has_bid": self.curr_quote.has_bid,
                "has_ask": self.curr_quote.has_ask,
                "pull_bid": self.curr_quote.pull_reason_bid,
                "pull_ask": self.curr_quote.pull_reason_ask,
            },
            "stats_1h": _window_stats_mm(self.acc.history, 1.0),
            "stats_24h": _window_stats_mm(self.acc.history, 24.0),
            "stop_reason": self.stop_reason or None,
        }

    def save_state(self) -> None:
        _write_json(self.state_path, self.metrics())
        self.last_state_save = time.time()

    def send_discord(self, kind: str = "hourly") -> None:
        flag = os.environ.get("DISABLE_DISCORD_NOTIFY", "").strip().lower()
        if flag in ("1", "true", "yes", "on"):
            return
        m = self.metrics()
        title_map = {
            "start": "🚀 [LIVE START] WOBIMM 本番稼働",
            "hourly": f"⏱️ [LIVE HOURLY #{int(m['elapsed_hours'])}] WOBIMM",
            "fill": "⚡ [LIVE FILL] WOBIMM",
            "rest": f"⚠️ [SAFE_REST] WOBIMM {m.get('rest_reason') or ''}",
            "resume": "🟢 [SAFE_REST END] WOBIMM 自律再開",
            "final": "🏁 [LIVE STOP] WOBIMM",
        }
        color = 0xE74C3C if (kind == "final" or m.get("stop_reason")) else (0xE67E22 if kind == "rest" else 0xF1C40F)
        fields = [
            {
                "name": "LIVE KPI",
                "value": (
                    f"• PnL: **`{m['pnl_bp']:+.2f} bp`** ({m['pnl_jpy']:+.1f}円) · "
                    f"EV `{m['ev_bp']:+.2f}` · WR `{m['win_rate_pct']:.1f}%` ({m['winning_trades']}/{m['total_trades']})\n"
                    f"• Inv `{m['inventory_btc']:+.4f}` BTC · collateral `{m['collateral']:.0f}`\n"
                    f"• posts `{m['posts']}` · fills `{m['fills']}` · cancels `{m['cancels']}` · "
                    f"api `{m.get('api_req_60s', 0)}/35/min`\n"
                    f"• toxPull `{m['toxicity_pulls']}` · buyWait `{m.get('buy_waits', 0)}` · "
                    f"coverWait `{m.get('cover_waits', 0)}` · "
                    f"makerGuard `{m['maker_guards']}` · "
                    f"mlVeto bid `{m.get('ml_bid_vetoes', 0)}` ask `{m.get('ml_ask_vetoes', 0)}`"
                ),
                "inline": False,
            },
            {
                "name": "直近1h",
                "value": (
                    f"`{m['stats_1h']['pnl_bp']:+.2f} bp` ({m['stats_1h']['pnl_jpy']:+.1f}円) · "
                    f"{m['stats_1h']['total_trades']} fills · WR {m['stats_1h']['win_rate_pct']:.1f}%"
                ),
                "inline": False,
            },
        ]
        if m.get("stop_reason"):
            fields.append({"name": "STOP", "value": f"`{m['stop_reason']}`", "inline": False})
        payload = {
            "username": "WOBIMM LIVE",
            "embeds": [
                {
                    "title": title_map.get(kind, "📊 [LIVE] WOBIMM"),
                    "description": (
                        "板模倣マイクロMM · **PURE MAKER LIMIT** · lot=`0.001` · maxInv=`0.004`\n"
                        f"mode=`{m['mode']}` · wire=`{m['wire']}` · `{m['ts_jst']}`"
                    ),
                    "color": color,
                    "fields": fields,
                    "footer": {"text": f"Antigravity Quants · WOBIMM LIVE · {m['ts_jst']}"},
                }
            ],
        }
        try:
            self.notifier._post(self.notifier.live_webhook_url, payload)
        except Exception as exc:
            _log(f"[DISCORD] live webhook failed: {exc}")
        try:
            req = urllib.request.Request(
                DISCORD_WEBHOOK_URL,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                _log(f"[DISCORD] {kind} sent (HTTP {resp.status})")
        except Exception as exc:
            _log(f"[DISCORD] wobimm channel failed: {exc}")

    def _tick(self, snap: Any, now: float) -> None:
        best_bid = float(getattr(snap, "best_bid", 0.0) or 0.0)
        best_ask = float(getattr(snap, "best_ask", 0.0) or 0.0)
        if best_bid <= 0 or best_ask <= 0 or best_ask <= best_bid:
            return
        public_execs = self._poll_executions()
        bids, asks, age = self._read_depth()
        book_bid = float(bids[0]["price"]) if bids else best_bid
        book_ask = float(asks[0]["price"]) if asks else best_ask
        self._process_public_fills(public_execs, book_bid, book_ask)
        self._flush_pending_cancels()
        self._reconcile_venue_orders(now)
        self.refresh_venue()
        self._maybe_handle_loss_rest(now)
        if self.in_loss_rest(now):
            return
        if not bids or not asks or age > FEEDER_STALE_SEC:
            if self.bid or self.ask:
                _log(f"stale/empty book age={age:.1f}s — cancel_all")
                self._emergency_cancel_all()
            return
        # Extract OFI and taker flow metrics
        taker_bid_v = float(getattr(snap, "taker_volume_bid", 0.0) or 0.0)
        taker_ask_v = float(getattr(snap, "taker_volume_ask", 0.0) or 0.0)
        imbalance = float(getattr(snap, "imbalance", 0.0) or 0.0)
        ofi = float(taker_bid_v - taker_ask_v) if (taker_bid_v + taker_ask_v) > 0 else (imbalance * 0.1)

        quote = self.manager.compute_wobimm_quotes(
            bids, asks, self.venue_net, ofi=ofi, taker_vol_bid=taker_bid_v, taker_vol_ask=taker_ask_v
        )
        wobi = self.manager.calculate_wobi(bids, asks)

        # 毒性判定のヒステリシス＆クールダウン制御（境界チャタリング根絶）
        # 1) BUY指値の毒性判定（売り圧力による毒性）
        toxic_sell_trigger = (
            wobi < -self.manager.toxic_wobi_threshold
            or ofi < -self.manager.toxic_ofi_threshold
            or (taker_ask_v >= 0.12 and taker_ask_v > 2.0 * max(0.01, taker_bid_v))
        )
        if not self.is_toxic_bid:
            if toxic_sell_trigger:
                self.is_toxic_bid = True
                self.pull_cooldown_bid_until = now + TOXIC_COOLDOWN_SEC
                self.toxicity_pulls += 1
        else:
            if now >= self.pull_cooldown_bid_until and wobi >= -HYSTERESIS_RESUME_WOBI and ofi >= -HYSTERESIS_RESUME_OFI:
                self.is_toxic_bid = False

        # 2) SELL指値の毒性判定（買い圧力による毒性）
        toxic_buy_trigger = (
            wobi > self.manager.toxic_wobi_threshold
            or ofi > self.manager.toxic_ofi_threshold
            or (taker_bid_v >= 0.12 and taker_bid_v > 2.0 * max(0.01, taker_ask_v))
        )
        if not self.is_toxic_ask:
            if toxic_buy_trigger:
                self.is_toxic_ask = True
                self.pull_cooldown_ask_until = now + TOXIC_COOLDOWN_SEC
                self.toxicity_pulls += 1
        else:
            if now >= self.pull_cooldown_ask_until and wobi <= HYSTERESIS_RESUME_WOBI and ofi <= HYSTERESIS_RESUME_OFI:
                self.is_toxic_ask = False

        if self.is_toxic_bid:
            quote.has_bid = False
            quote.bid_price = 0.0
            cd_rem = max(0.0, self.pull_cooldown_bid_until - now)
            quote.pull_reason_bid = f"TOXIC_SELL_HYSTERESIS (wobi={wobi:+.2f}, cd={cd_rem:.1f}s)"

        if self.is_toxic_ask:
            quote.has_ask = False
            quote.ask_price = 0.0
            cd_rem = max(0.0, self.pull_cooldown_ask_until - now)
            quote.pull_reason_ask = f"TOXIC_BUY_HYSTERESIS (wobi={wobi:+.2f}, cd={cd_rem:.1f}s)"

        # COVER_WAIT (while short, delay cover bid if buy pressure persists)
        if self.venue_net <= -self.size * 0.5:
            if self.short_since is None:
                self.short_since = now
            short_hold_sec = now - self.short_since
        else:
            self.short_since = None
            short_hold_sec = 0.0

        if decide_cover_wait(
            venue_net=self.venue_net,
            short_hold_sec=short_hold_sec,
            wobi=wobi,
            ofi=ofi,
            lot_size=self.size,
        ):
            if quote.has_bid:
                quote.has_bid = False
                quote.bid_price = 0.0
                quote.pull_reason_bid = (
                    f"COVER_WAIT_BUY_PRESSURE (wobi={wobi:+.2f}, ofi={ofi:+.2f}, "
                    f"hold={short_hold_sec:.1f}s<{COVER_WAIT_TIMEOUT_SEC:.0f}s)"
                )
                self.cover_waits += 1

        if decide_buy_wait(
            venue_net=self.venue_net,
            reduce_only_side=self.reduce_only_side,
            wobi=wobi,
            ofi=ofi,
            taker_vol_bid=taker_bid_v,
            taker_vol_ask=taker_ask_v,
        ):
            if quote.has_bid:
                quote.has_bid = False
                quote.bid_price = 0.0
                quote.pull_reason_bid = f"BUY_WAIT (wobi={wobi:+.2f}, ofi={ofi:+.2f})"
                self.buy_waits += 1

        if not self.reduce_only_side:
            mid_px = (book_bid + book_ask) / 2.0 if book_bid > 0 and book_ask > 0 else 0.0
            spread_bp = ((book_ask - book_bid) / book_bid) * 1e4 if book_bid > 0 else 0.0
            from antigravity.quant_pipeline.live_ml_overlay import book_features  # noqa: E402

            feat = book_features(
                {
                    "wobi": wobi,
                    "spread_bp": spread_bp,
                    "imbalance": imbalance,
                    "taker_volume_bid": taker_bid_v,
                    "taker_volume_ask": taker_ask_v,
                },
                snap,
                bids,
                asks,
            )
            if quote.has_bid:
                vb = self.ml.decide(
                    side="BUY",
                    features=feat,
                    mid=mid_px,
                    seva_strategy="SpreadCaptureMM",
                    unwind=False,
                )
                self.last_ml = vb.to_dict()
                if not vb.allow:
                    quote.has_bid = False
                    quote.bid_price = 0.0
                    quote.pull_reason_bid = f"ML_VETO {vb.reason}"
                    self.ml_bid_vetoes += 1
            if quote.has_ask:
                va = self.ml.decide(
                    side="SELL",
                    features=feat,
                    mid=mid_px,
                    seva_strategy="SpreadCaptureMM",
                    unwind=False,
                )
                self.last_ml = va.to_dict()
                if not va.allow:
                    quote.has_ask = False
                    quote.ask_price = 0.0
                    quote.pull_reason_ask = f"ML_VETO {va.reason}"
                    self.ml_ask_vetoes += 1

        before_bid, before_ask = quote.has_bid, quote.has_ask
        quote = enforce_maker_only(quote, book_bid, book_ask)
        if before_bid and not quote.has_bid and quote.pull_reason_bid.startswith("MAKER_GUARD"):
            self.maker_guards += 1
        if before_ask and not quote.has_ask and quote.pull_reason_ask.startswith("MAKER_GUARD"):
            self.maker_guards += 1

        if quote.has_bid and self._would_exceed_cap("BUY"):
            quote.has_bid = False
            quote.bid_price = 0.0
            quote.pull_reason_bid = (
                f"INV_CAP_RESERVED (confirmed={self.venue_net:+.4f} "
                f"buy_rsv={reserved_size(self._tracked_orders(), 'BUY'):.4f})"
            )
        if quote.has_ask and self._would_exceed_cap("SELL"):
            quote.has_ask = False
            quote.ask_price = 0.0
            quote.pull_reason_ask = (
                f"INV_CAP_RESERVED (confirmed={self.venue_net:+.4f} "
                f"sell_rsv={reserved_size(self._tracked_orders(), 'SELL'):.4f})"
            )

        unwind_why = self.evaluate_dynamic_position_unwind(bids, asks, wobi, ofi, now)
        if unwind_why:
            self.unwind_hits += 1
            self._execute_smart_unwind(unwind_why)
        if abs(self.venue_net) < 1e-8:
            self._clear_escalate_state()
        else:
            mid = (book_bid + book_ask) / 2.0 if book_bid > 0 and book_ask > 0 else 0.0
            self._maybe_send_escalate_market(mid, bool(unwind_why), now)
        if self.reduce_only_side:
            quote = self._apply_reduce_only_quote(quote, book_bid, book_ask, bids, asks)
            quote = enforce_maker_only(quote, book_bid, book_ask)

        self.curr_quote = quote
        bid_wall_price = find_wall_price(bids, WALL_MIN_SIZE)
        ask_wall_price = find_wall_price(asks, WALL_MIN_SIZE)
        self._sync_side(
            "BUY", quote.has_bid, float(quote.bid_price), best_ask, now,
            wall_price=bid_wall_price, levels=bids, best_bid=book_bid, best_ask=book_ask,
            wobi=wobi, ofi=ofi,
        )
        if not self.running:
            return
        self._sync_side(
            "SELL", quote.has_ask, float(quote.ask_price), best_bid, now,
            wall_price=ask_wall_price, levels=asks, best_bid=book_bid, best_ask=book_ask,
            wobi=wobi, ofi=ofi,
        )

    def run(self) -> int:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        if self.real:
            self.verify_venue_on_flatten = True
        _log(f"=== WOBIMM LIVE START real={self.real} size={self.size} source={self.market_source} ===")

        # Pre-flight Gate 1: Check previous flatten status
        has_unconfirmed = False
        if self.flatten_last_path.exists():
            try:
                prev_flat = json.loads(self.flatten_last_path.read_text(encoding="utf-8"))
                if not prev_flat.get("flat_ok", True) or prev_flat.get("leftover_unconfirmed", False):
                    has_unconfirmed = True
                    _log(
                        f"PRE-FLIGHT GATE: previous flatten was incomplete "
                        f"(flat_ok={prev_flat.get('flat_ok')}, leftover_unconfirmed={prev_flat.get('leftover_unconfirmed')}). "
                        f"Venue verification required."
                    )
            except Exception as exc:
                _log(f"flatten_last read error: {exc}")

        # Pre-flight Gate 2: adopt venue truth. Never refuse leftover — self-heal.
        if self.real:
            v_net, v_avg = 0.0, 0.0
            synced = False
            for attempt in range(1, 6):
                try:
                    self._record_api_call(kind="poll")
                    rows = self.client.get_positions(self.product) or []
                    v_net, v_avg = _parse_venue_net(rows)
                    synced = True
                    break
                except Exception as exc:
                    _log(f"PRE-FLIGHT venue GET failed ({attempt}/5): {exc}")
                    time.sleep(MIN_API_INTERVAL_SEC)
            if not synced:
                self.venue_unsynced = True
                _log("PRE-FLIGHT GATE: venue unsynced — start in SAFE_REST, keep process up")
            else:
                self.venue_net = v_net
                self.venue_avg = v_avg
                self.acc.inventory = v_net
                self.last_pos_poll = time.time()
                if abs(v_net) > 1e-8:
                    _log(f"PRE-FLIGHT GATE: ADOPT leftover venue {v_net:+.4f} BTC @ {v_avg:.0f} — resume")
                else:
                    _log(f"PRE-FLIGHT GATE PASSED: venue position is flat ({v_net:+.4f} BTC). Initializing clean state.")
                if has_unconfirmed and abs(v_net) < 1e-8:
                    _log("PRE-FLIGHT GATE: previous unconfirmed state resolved (venue position verified flat).")
        else:
            _log("STARTING FLAT: net=0.0000 (simulated mode)")
            self.venue_net = 0.0
            self.venue_avg = 0.0
            self.acc.inventory = 0.0

        self.pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
        self.feed.start()
        if self.venue_unsynced:
            self.enter_safe_rest(REST_API_SEC, "startup_venue_unsynced", flatten_inventory=False)
        self.save_state()
        self.send_discord("start")
        last_snap = None
        try:
            while self.running:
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
                try:
                    self._tick(last_snap, now)
                except Exception as exc:
                    _log(f"tick exception: {exc}")
                    import traceback

                    traceback.print_exc()
                    self.enter_safe_rest(REST_API_SEC, f"tick_exc", flatten_inventory=False)
                m = self.metrics()
                stop = self.check_stops(m)
                if stop:
                    self.request_stop(stop)
                    break
                self.maybe_trigger_safe_rest(m)
                if now - self.last_state_save >= 10.0:
                    self.save_state()
                jst_now = datetime.now(JST)
                if jst_now.hour != self.last_reported_hour and jst_now.minute >= 8:
                    self.send_discord("hourly")
                    self.last_reported_hour = jst_now.hour
                    self.last_report = now
                elif now - self.last_report >= self.report_interval_sec:
                    self.send_discord("hourly")
                    self.last_reported_hour = jst_now.hour
                    self.last_report = now
                time.sleep(self.interval_sec)
        except KeyboardInterrupt:
            self.request_stop("SIGINT")
        finally:
            flat = {"flat_ok": True}
            reason = self.stop_reason or "shutdown"
            if self._is_operator_stop(reason):
                flat = {"flat_ok": False}
                for attempt in range(1, FLATTEN_RETRY + 1):
                    flat = self.flatten(reason if attempt == 1 else f"{reason}:flatten_retry_{attempt}")
                    if flat.get("flat_ok"):
                        break
                    _log(f"flatten not flat (attempt {attempt}/{FLATTEN_RETRY}) — retry")
                    time.sleep(MIN_API_INTERVAL_SEC)
            self.save_state()
            self.send_discord("final")
            try:
                self.feed.stop()
            except Exception:
                pass
            if self.exec_fp:
                try:
                    self.exec_fp.close()
                except Exception:
                    pass
            if self.pid_path.exists():
                self.pid_path.unlink(missing_ok=True)
            _log(f"=== WOBIMM LIVE STOPPED reason={self.stop_reason} flat={flat.get('flat_ok')} ===")
        if not self._is_operator_stop(self.stop_reason):
            return 1
        return 0 if flat.get("flat_ok") else 1


def _refuse_real_gates(confirm_go: str) -> Optional[str]:
    if not GO_FLAG.exists():
        return f"REFUSE: missing {GO_FLAG}"
    if "status=ACTIVE" not in GO_FLAG.read_text(encoding="utf-8", errors="replace"):
        return f"REFUSE: {GO_FLAG} is not status=ACTIVE"
    if os.environ.get("CONFIRM_GO") != CONFIRM_ENV:
        return f"REFUSE: set CONFIRM_GO={CONFIRM_ENV}"
    if os.environ.get("ENABLE_REAL_TRADING", "false").lower() != "true":
        return "REFUSE: ENABLE_REAL_TRADING is not true (do not set from .env writer)"
    if confirm_go != CONFIRM_TOKEN:
        return f"REFUSE: --confirm-go {CONFIRM_TOKEN} required"
    if STOP_FLAG.exists():
        return f"REFUSE: STOP flag present ({STOP_FLAG})"
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="WOBIMM LIVE (pure maker LIMIT)")
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--report-interval", type=float, default=3600.0)
    parser.add_argument("--source", type=str, default="shared_feeder")
    parser.add_argument("--size", type=float, default=SIZE_BTC)
    parser.add_argument("--symbol", default="FX_BTC_JPY")
    parser.add_argument("--real", action="store_true")
    parser.add_argument("--confirm-go", default="")
    args = parser.parse_args()

    others = _foreign_pids(NEEDLE)
    if others:
        print(f"REFUSE: WOBIMM live already running pids={others}", file=sys.stderr)
        return 2
    soak = _foreign_pids(SOAK_NEEDLE)
    if soak:
        print(f"REFUSE: TF2BP soak runner active pids={soak}", file=sys.stderr)
        return 2
    peg = _foreign_pids(PEG_NEEDLE)
    if peg:
        print(f"REFUSE: PEG2-B live trial active pids={peg}", file=sys.stderr)
        return 2
    if args.size > SIZE_BTC + 1e-12:
        print(f"REFUSE: SIZE must be <= {SIZE_BTC}", file=sys.stderr)
        return 2

    if args.real:
        reason = _refuse_real_gates(args.confirm_go)
        if reason:
            print(reason, file=sys.stderr)
            return 0
    else:
        os.environ["ENABLE_REAL_TRADING"] = "false"

    runner = WOBIMMLiveRunner(
        real=args.real,
        interval_sec=args.interval,
        report_interval_sec=args.report_interval,
        size=args.size,
        symbol=args.symbol,
        market_source=args.source,
    )

    def _sig_handler(signum, _frame):
        _log(f"Received signal {signum}, exiting gracefully...")
        runner.request_stop(f"signal_{signum}")

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)
    return runner.run()


if __name__ == "__main__":
    raise SystemExit(main())
