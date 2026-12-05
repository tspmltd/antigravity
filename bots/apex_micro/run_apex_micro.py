#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""APEX_MICRO single-loop runner — SHADOW_HONEST only. No LIVE. No daemon.

Default: synthetic smoke cycle then exit (master rule: no new resident bots).
Optional: --replay-parquet for offline shadow pass (finite, then exit).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

# --- governance locks (master constitution) ---
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
MODE = "SHADOW_HONEST"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"
assert MODE == "SHADOW_HONEST"

BOT_ROOT = Path(__file__).resolve().parent
AG = BOT_ROOT.parents[1]  # antigravity/
sys.path.insert(0, str(AG))

from bots.apex_micro.adapters.live_blocked import (  # noqa: E402
    assert_live_blocked,
    place_live_order,
)
from bots.apex_micro.adapters.honest_dryrun_adapter import HonestDryrunAdapter  # noqa: E402
from bots.apex_micro.core.feature_engine import BookTick, FeatureEngine  # noqa: E402
from bots.apex_micro.core.strategy_brain import StrategyBrain  # noqa: E402
from bots.apex_micro.core.execution_fsm import ExecutionFSM, FSMState  # noqa: E402
from bots.apex_micro.core.risk_guard import RiskGuard  # noqa: E402

JST = timezone(timedelta(hours=9))
RULES = BOT_ROOT / "config" / "active_alpha_rules.json"
AUDIT = AG / "data" / "mm_research" / "apex_micro" / "shadow_audit.jsonl"


def _spread_bp(bid: float, ask: float, mid: float) -> float:
    if mid <= 0:
        return 99.0
    return ((ask - bid) / mid) * 10000.0


def synthetic_ticks(n: int = 40) -> Iterator[Dict[str, Any]]:
    """Finite synthetic book stream for smoke (no network, no daemon)."""
    ts0 = int(time.time() * 1000)
    mid = 10_000_000.0
    bid_depth = 0.05
    for i in range(n):
        ts = ts0 + i * 50  # 50ms
        # inject mild decay + wobi drift in second half
        if i > 20:
            bid_depth = max(0.005, bid_depth * 0.92)
            wobi = 0.35 - 0.02 * (i - 20)
        else:
            wobi = 0.25
        bid = mid - 50.0
        ask = mid + 50.0
        yield {
            "ts_ms": ts,
            "best_bid": bid,
            "best_ask": ask,
            "mid_price": mid,
            "imbalance": wobi,
            "total_bid_depth": bid_depth,
            "total_ask_depth": 0.05,
            "cancel_rate": 0.1 + (0.05 if i > 25 else 0.0),
            "refill_rate": 0.08 - (0.04 if i > 25 else 0.0),
            "taker_aggressiveness": 0.2,
            "taker_volume_ask": 0.02 if i % 3 == 0 else 0.0,
            "taker_volume_bid": 0.0,
            "last_px": bid if i % 3 == 0 else mid,
            "last_size": 0.02 if i % 3 == 0 else 0.0,
            "last_side": "SELL" if i % 3 == 0 else "",
            "levels_bid": [{"price": bid, "size": bid_depth}],
            "levels_ask": [{"price": ask, "size": 0.05}],
        }
        mid += 1.0  # tiny drift


def replay_parquet(glob_path: str, max_rows: int) -> Iterator[Dict[str, Any]]:
    import duckdb

    con = duckdb.connect()
    con.execute("SET threads TO 1; SET memory_limit = '1GB';")
    df = con.execute(
        f"""
        SELECT timestamp AS ts_ms, best_bid, best_ask, mid_price, imbalance,
               total_bid_depth, total_ask_depth, cancel_rate, refill_rate,
               taker_aggressiveness, taker_volume_ask, taker_volume_bid
        FROM read_parquet('{glob_path}', union_by_name=true)
        WHERE mid_price IS NOT NULL AND mid_price > 0
        LIMIT {max_rows}
        """
    ).fetchdf()
    df = df.sort_values("ts_ms")
    for _, r in df.iterrows():
        bid = float(r["best_bid"])
        ask = float(r["best_ask"])
        yield {
            "ts_ms": int(r["ts_ms"]),
            "best_bid": bid,
            "best_ask": ask,
            "mid_price": float(r["mid_price"]),
            "imbalance": float(r["imbalance"] or 0.0),
            "total_bid_depth": float(r["total_bid_depth"] or 0.0),
            "total_ask_depth": float(r["total_ask_depth"] or 0.0),
            "cancel_rate": float(r["cancel_rate"] or 0.0),
            "refill_rate": float(r["refill_rate"] or 0.0),
            "taker_aggressiveness": float(r["taker_aggressiveness"] or 0.0),
            "taker_volume_ask": float(r["taker_volume_ask"] or 0.0),
            "taker_volume_bid": float(r["taker_volume_bid"] or 0.0),
            "last_px": 0.0,
            "last_size": 0.0,
            "last_side": "",
            "levels_bid": [{"price": bid, "size": float(r["total_bid_depth"] or 0.0)}],
            "levels_ask": [{"price": ask, "size": float(r["total_ask_depth"] or 0.0)}],
        }


def append_audit(row: Dict[str, Any]) -> None:
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    with AUDIT.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def run_loop(ticks: Iterator[Dict[str, Any]], max_ticks: int) -> Dict[str, Any]:
    assert_live_blocked(MODE)
    # Touch blocked API symbol so any accidental call fails hard
    _ = place_live_order  # noqa: F841 — keep reference; calling raises

    brain = StrategyBrain(RULES)
    feats_eng = FeatureEngine()
    fsm = ExecutionFSM()
    risk = RiskGuard()
    book = HonestDryrunAdapter(rtt_ms=120)

    stats = {
        "ticks": 0,
        "decisions": {},
        "fills": 0,
        "entry_enabled": bool(brain.rules.get("entry_enabled")),
        "mode": MODE,
        "wire": WIRE,
    }

    for snap in ticks:
        if stats["ticks"] >= max_ticks:
            break
        stats["ticks"] += 1
        ts = int(snap["ts_ms"])
        bid = float(snap["best_bid"])
        ask = float(snap["best_ask"])
        mid = float(snap["mid_price"])
        tick = BookTick(
            ts_ms=ts,
            mid=mid,
            bid=bid,
            ask=ask,
            spread_bp=_spread_bp(bid, ask, mid),
            wobi_l1=float(snap.get("imbalance") or 0.0),
            total_bid_depth=float(snap.get("total_bid_depth") or 0.0),
            total_ask_depth=float(snap.get("total_ask_depth") or 0.0),
            cancel_rate=float(snap.get("cancel_rate") or 0.0),
            refill_rate=float(snap.get("refill_rate") or 0.0),
            taker_aggressiveness=float(snap.get("taker_aggressiveness") or 0.0),
            taker_volume_ask=float(snap.get("taker_volume_ask") or 0.0),
            taker_volume_bid=float(snap.get("taker_volume_bid") or 0.0),
        )
        feats = feats_eng.update(tick)

        # market progress for working order
        fill = book.on_market(
            ts,
            bid,
            ask,
            float(snap.get("last_px") or 0.0),
            float(snap.get("last_size") or 0.0),
            str(snap.get("last_side") or ""),
        )
        if fill and fsm.state == FSMState.ENTER:
            fsm.on_enter_filled(fill["side"], fill["size_btc"], fill["px"], ts)
            stats["fills"] += 1

        if fsm.state == FSMState.HOLD:
            fsm.mark_hold_pnl(mid)
            if fsm.pos.unrealized_bp <= float((brain.rules.get("early_exit") or {}).get("hard_stop_bp", -5.0)):
                fsm.request_flatten_hard("HARD_STOP")
                exit_side = "SELL" if fsm.pos.side == "BUY" else "BUY"
                xf = book.taker_exit(exit_side, fsm.pos.size_btc, bid, ask, ts)
                closed = fsm.on_flatten_filled()
                # crude JPY mark: 1bp ~ ignore sizing; track bp only in audit
                append_audit({"event": "HARD_FLAT", "ts_ms": ts, "fill": xf, "closed": closed})

        ur = fsm.pos.unrealized_bp if fsm.state == FSMState.HOLD else 0.0
        decision = brain.decide(feats, in_position=(fsm.state == FSMState.HOLD), unrealized_bp=ur)
        stats["decisions"][decision.action] = stats["decisions"].get(decision.action, 0) + 1

        if decision.action == "ENTER":
            ok_risk, why = risk.allow_order(ts)
            if not ok_risk:
                append_audit({"event": "RISK_BLOCK", "ts_ms": ts, "why": why})
            else:
                fsm.request_enter()
                px = bid if decision.side == "BUY" else ask
                ok, msg = book.post_maker(
                    decision.side or "BUY",
                    px,
                    decision.size_btc,
                    ts,
                    list(snap.get("levels_bid") or []),
                    bid,
                    ask,
                )
                if ok:
                    risk.register_order(ts)
                else:
                    fsm.state = FSMState.FLAT
                append_audit({"event": "ENTER_ATTEMPT", "ts_ms": ts, "ok": ok, "msg": msg, "feats": feats})

        elif decision.action in ("SOFT_EXIT", "HARD_EXIT", "EARLY_EXIT") and fsm.state == FSMState.HOLD:
            if decision.action == "SOFT_EXIT":
                fsm.request_flatten_soft(decision.reason)
            else:
                fsm.request_flatten_hard(decision.reason)
            exit_side = "SELL" if fsm.pos.side == "BUY" else "BUY"
            xf = book.taker_exit(exit_side, fsm.pos.size_btc, bid, ask, ts)
            closed = fsm.on_flatten_filled()
            append_audit(
                {
                    "event": decision.action,
                    "ts_ms": ts,
                    "fill": xf,
                    "closed": closed,
                    "reason": decision.reason,
                }
            )

        elif decision.action == "VETO_BLOCK":
            append_audit({"event": "VETO", "ts_ms": ts, "reason": decision.reason})

    summary = {
        "ts_jst": datetime.now(JST).isoformat(),
        "mode": MODE,
        "wire": WIRE,
        "enforce": ENFORCE,
        "live": LIVE,
        "auto_apply": AUTO_APPLY,
        "entry_enabled": stats["entry_enabled"],
        "ticks": stats["ticks"],
        "decisions": stats["decisions"],
        "fills": stats["fills"],
        "adapter_posts": book.posts,
        "adapter_rejects": book.rejects,
        "fsm_state": fsm.state.value,
        "risk": risk.status(),
        "rules_path": str(RULES),
    }
    append_audit({"event": "RUN_SUMMARY", **summary})
    return summary


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX_MICRO SHADOW_HONEST runner (finite; no daemon)")
    ap.add_argument("--smoke", action="store_true", default=True, help="synthetic finite smoke (default)")
    ap.add_argument("--replay-parquet", type=str, default="", help="optional finite parquet glob")
    ap.add_argument("--max-ticks", type=int, default=40)
    args = ap.parse_args(argv)

    print("=== APEX_MICRO ===", flush=True)
    print(f"MODE={MODE} WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY={AUTO_APPLY}", flush=True)
    assert_live_blocked(MODE)

    if args.replay_parquet:
        ticks = replay_parquet(args.replay_parquet, args.max_ticks)
        print(f"[run] replay {args.replay_parquet} max={args.max_ticks}", flush=True)
    else:
        ticks = synthetic_ticks(args.max_ticks)
        print(f"[run] smoke synthetic ticks={args.max_ticks}", flush=True)

    summary = run_loop(ticks, args.max_ticks)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    print("[run] EXIT (finite loop; no resident process)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
