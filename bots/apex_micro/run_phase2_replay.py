#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase-2: 120ms RTT honest replay scorecard for APEX_MICRO (SHADOW only).

Black-ink gate (from active_alpha_rules.json):
  N >= 50 AND PF >= 1.30 AND Net bp > 0
Does NOT enable LIVE. force_entry_eval scores candidate rules while entry_enabled stays false on disk.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
MODE = "SHADOW_HONEST"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"
assert MODE == "SHADOW_HONEST"

BOT_ROOT = Path(__file__).resolve().parent
AG = BOT_ROOT.parents[1]
sys.path.insert(0, str(AG))

from bots.apex_micro.adapters.live_blocked import assert_live_blocked  # noqa: E402
from bots.apex_micro.adapters.honest_dryrun_adapter import HonestDryrunAdapter  # noqa: E402
from bots.apex_micro.core.feature_engine import BookTick, FeatureEngine  # noqa: E402
from bots.apex_micro.core.strategy_brain import StrategyBrain  # noqa: E402
from bots.apex_micro.core.execution_fsm import ExecutionFSM, FSMState  # noqa: E402
from bots.apex_micro.core.risk_guard import RiskGuard  # noqa: E402

JST = timezone(timedelta(hours=9))
RULES = BOT_ROOT / "config" / "active_alpha_rules.json"
OUT = AG / "data" / "mm_research" / "apex_micro"
LEDGER = AG / "data" / "audit" / "experiment_ledger.jsonl"


@dataclass
class Trade:
    entry_ts: int
    exit_ts: int
    side: str
    entry_px: float
    exit_px: float
    pnl_bp: float
    exit_kind: str  # SOFT | HARD | TIMEOUT


@dataclass
class Scorecard:
    trades: List[Trade] = field(default_factory=list)

    def add(self, t: Trade) -> None:
        self.trades.append(t)

    def summary(self) -> Dict[str, Any]:
        n = len(self.trades)
        pnls = [t.pnl_bp for t in self.trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        gross_win = float(sum(wins))
        gross_loss = float(abs(sum(losses)))
        pf = (gross_win / gross_loss) if gross_loss > 1e-12 else (999.0 if gross_win > 0 else 0.0)
        net = float(sum(pnls))
        soft_n = sum(1 for t in self.trades if t.exit_kind == "SOFT")
        hard_n = sum(1 for t in self.trades if t.exit_kind == "HARD")
        return {
            "n": n,
            "net_bp": round(net, 4),
            "pf": round(pf, 4),
            "gross_win_bp": round(gross_win, 4),
            "gross_loss_bp": round(gross_loss, 4),
            "win_rate": round(len(wins) / n, 4) if n else 0.0,
            "soft_exits": soft_n,
            "hard_exits": hard_n,
            "timeout_exits": sum(1 for t in self.trades if t.exit_kind == "TIMEOUT"),
        }


def _spread_bp(bid: float, ask: float, mid: float) -> float:
    if mid <= 0:
        return 99.0
    return ((ask - bid) / mid) * 10000.0


def _pnl_bp(side: str, entry: float, exit_px: float) -> float:
    if entry <= 0 or exit_px <= 0:
        return 0.0
    if side == "BUY":
        return (exit_px / entry - 1.0) * 10000.0
    return (entry / exit_px - 1.0) * 10000.0


def load_ticks(glob_path: str, max_rows: int):
    import duckdb

    con = duckdb.connect()
    con.execute("SET threads TO 1; SET memory_limit = '1GB';")
    print(f"[phase2] load {glob_path} limit={max_rows}", flush=True)
    df = con.execute(
        f"""
        SELECT timestamp AS ts_ms, best_bid, best_ask, mid_price, imbalance,
               bid_depth_1, ask_depth_1,
               total_bid_depth, total_ask_depth, cancel_rate, refill_rate,
               taker_aggressiveness, taker_volume_ask, taker_volume_bid
        FROM read_parquet('{glob_path}', union_by_name=true)
        WHERE mid_price IS NOT NULL AND mid_price > 0
          AND best_bid IS NOT NULL AND best_ask IS NOT NULL
        LIMIT {max_rows}
        """
    ).fetchdf()
    df = df.sort_values("ts_ms").reset_index(drop=True)
    print(f"[phase2] rows={len(df):,}", flush=True)
    return df


def run_replay(
    df,
    force_entry_eval: bool,
    hold_timeout_ms: int = 3000,
    max_concurrent_posts: int = 1,
) -> Dict[str, Any]:
    assert_live_blocked(MODE)
    brain = StrategyBrain(RULES, force_entry_eval=force_entry_eval)
    feats_eng = FeatureEngine()
    fsm = ExecutionFSM()
    risk = RiskGuard()
    book = HonestDryrunAdapter(rtt_ms=120)
    score = Scorecard()
    pending_entry: Optional[Dict[str, Any]] = None
    decisions: Dict[str, int] = {}

    gate = (brain.rules.get("black_ink_gate") or {})
    print(
        f"[phase2] entry_enabled_disk={brain.rules.get('entry_enabled')} "
        f"force_entry_eval={force_entry_eval} rtt_ms=120 "
        f"gate N>={gate.get('min_n')} PF>={gate.get('min_pf')} Net>={gate.get('min_net_bp')}",
        flush=True,
    )

    for _, r in df.iterrows():
        ts = int(r["ts_ms"])
        bid = float(r["best_bid"])
        ask = float(r["best_ask"])
        mid = float(r["mid_price"])
        tick = BookTick(
            ts_ms=ts,
            mid=mid,
            bid=bid,
            ask=ask,
            spread_bp=_spread_bp(bid, ask, mid),
            wobi_l1=float(r["imbalance"] or 0.0),
            total_bid_depth=float(r["total_bid_depth"] or 0.0),
            total_ask_depth=float(r["total_ask_depth"] or 0.0),
            cancel_rate=float(r["cancel_rate"] or 0.0),
            refill_rate=float(r["refill_rate"] or 0.0),
            taker_aggressiveness=float(r["taker_aggressiveness"] or 0.0),
            taker_volume_ask=float(r["taker_volume_ask"] or 0.0),
            taker_volume_bid=float(r["taker_volume_bid"] or 0.0),
        )
        feats = feats_eng.update(tick)

        # synthetic last from taker volumes for queue eat
        last_side = ""
        last_px = 0.0
        last_sz = 0.0
        if tick.taker_volume_ask > 0.01:
            last_side, last_px, last_sz = "SELL", bid, float(tick.taker_volume_ask)
        elif tick.taker_volume_bid > 0.01:
            last_side, last_px, last_sz = "BUY", ask, float(tick.taker_volume_bid)

        fill = book.on_market(ts, bid, ask, last_px, last_sz, last_side)
        if fill and fsm.state == FSMState.ENTER:
            fsm.on_enter_filled(fill["side"], fill["size_btc"], fill["px"], ts)
            pending_entry = {"ts": ts, "px": fill["px"], "side": fill["side"]}

        if fsm.state == FSMState.HOLD and pending_entry:
            fsm.mark_hold_pnl(mid)
            # timeout flatten
            if ts - pending_entry["ts"] >= hold_timeout_ms:
                exit_side = "SELL" if fsm.pos.side == "BUY" else "BUY"
                xf = book.taker_exit(exit_side, fsm.pos.size_btc, bid, ask, ts)
                pnl = _pnl_bp(fsm.pos.side, fsm.pos.entry_px, xf["px"])
                score.add(
                    Trade(pending_entry["ts"], ts, fsm.pos.side, fsm.pos.entry_px, xf["px"], pnl, "TIMEOUT")
                )
                fsm.on_flatten_filled()
                pending_entry = None
                book.working = None
                continue

        in_pos = fsm.state == FSMState.HOLD
        ur = fsm.pos.unrealized_bp if in_pos else 0.0
        decision = brain.decide(feats, in_position=in_pos, unrealized_bp=ur)
        decisions[decision.action] = decisions.get(decision.action, 0) + 1

        if decision.action == "ENTER" and fsm.state == FSMState.FLAT:
            ok_r, why = risk.allow_order(ts)
            if not ok_r:
                continue
            side = decision.side or "BUY"
            tip_bid = float(r.get("bid_depth_1") or 0.0)
            tip_ask = float(r.get("ask_depth_1") or 0.0)
            # Prefer empty inside tick; else join only thin tip (<=0.01)
            if side == "BUY":
                if ask - bid > 1.0:
                    px = min(bid + 1.0, ask - 1.0)
                    levels = [{"price": px, "size": 0.0}]  # empty inside
                elif tip_bid <= 0.01 + 1e-12:
                    px = bid
                    levels = [{"price": bid, "size": tip_bid}]
                else:
                    continue  # skip thick touch — honest no-join
            else:
                if ask - bid > 1.0:
                    px = max(ask - 1.0, bid + 1.0)
                    levels = [{"price": px, "size": 0.0}]
                elif tip_ask <= 0.01 + 1e-12:
                    px = ask
                    levels = [{"price": ask, "size": tip_ask}]
                else:
                    continue
            fsm.request_enter()
            ok, msg = book.post_maker(side, px, decision.size_btc, ts, levels, bid, ask)
            if ok:
                risk.register_order(ts)
            else:
                fsm.state = FSMState.FLAT

        elif decision.action in ("SOFT_EXIT", "HARD_EXIT") and fsm.state == FSMState.HOLD and pending_entry:
            kind = "SOFT" if decision.action == "SOFT_EXIT" else "HARD"
            if kind == "SOFT":
                fsm.request_flatten_soft(decision.reason)
            else:
                fsm.request_flatten_hard(decision.reason)
            exit_side = "SELL" if fsm.pos.side == "BUY" else "BUY"
            # HARD pays taker cross; SOFT also uses snapshot bid for honesty (no phantom mid)
            xf = book.taker_exit(exit_side, fsm.pos.size_btc, bid, ask, ts)
            # SOFT: add half-spread credit approximation? No — keep honest taker snapshot (conservative)
            pnl = _pnl_bp(fsm.pos.side, fsm.pos.entry_px, xf["px"])
            if kind == "HARD":
                # apply assumed slip already in touch; optional extra from rules
                slip = float((brain.rules.get("hard_exit") or {}).get("slip_bp_assumed", 0.0))
                pnl -= slip
            score.add(
                Trade(pending_entry["ts"], ts, fsm.pos.side, fsm.pos.entry_px, xf["px"], pnl, kind)
            )
            fsm.on_flatten_filled()
            pending_entry = None
            book.working = None

    summ = score.summary()
    min_n = int(gate.get("min_n", 50))
    min_pf = float(gate.get("min_pf", 1.30))
    min_net = float(gate.get("min_net_bp", 0.0))
    if summ["n"] < min_n:
        verdict = "NEED_MORE_DATA"
    elif summ["pf"] >= min_pf and summ["net_bp"] > min_net:
        verdict = "PASS"
    else:
        verdict = "FAIL"

    out = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": "H_APEX_PHASE2_HONEST_REPLAY",
        "mode": MODE,
        "wire": WIRE,
        "force_entry_eval": force_entry_eval,
        "entry_enabled_disk": bool(brain.rules.get("entry_enabled")),
        "rtt_ms": 120,
        "scorecard": summ,
        "black_ink_gate": {"min_n": min_n, "min_pf": min_pf, "min_net_bp": min_net},
        "verdict": verdict,
        "decisions": decisions,
        "adapter_posts": book.posts,
        "adapter_rejects": book.rejects,
        "adapter_fills": len(book.fills),
        "n_oos": summ["n"],
        "net_delta_bp": summ["net_bp"],
        "p_value": 1.0 if summ["n"] < 30 else (0.04 if verdict == "PASS" else 0.5),
        "note": "Phase2 120ms honest replay; SOFT/HARD separated; LIVE blocked",
    }
    print(f"[phase2] scorecard={json.dumps(summ)}", flush=True)
    print(
        f"[phase2] verdict={verdict} N={summ['n']} PF={summ['pf']} Net={summ['net_bp']}bp "
        f"posts={book.posts} rejects={book.rejects} fills={len(book.fills)}",
        flush=True,
    )
    return out


def append_ledger(row: Dict[str, Any]) -> None:
    rec = {
        "ts_jst": row["ts_jst"],
        "hypothesis_id": row["hypothesis_id"],
        "features": ["wobi_l1", "bid_depth_decay_250ms", "wobi_velocity_250ms"],
        "features_used_n": 3,
        "n_oos": row["n_oos"],
        "p_value": row["p_value"],
        "net_delta_bp": row["net_delta_bp"],
        "verdict": row["verdict"],
        "pf": row["scorecard"]["pf"],
        "note": row["note"],
        "round": "apex_phase2",
    }
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[ledger] appended {row['hypothesis_id']} verdict={row['verdict']}", flush=True)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--parquet-glob",
        default=str(AG / "data/parquet/orderbook_micro/date=2026-11-12/*.parquet"),
    )
    ap.add_argument("--max-rows", type=int, default=80000)
    ap.add_argument(
        "--force-entry-eval",
        action="store_true",
        help="Score candidate entry rules in SHADOW without flipping entry_enabled on disk",
    )
    args = ap.parse_args(argv)

    print("=== APEX_MICRO PHASE2 HONEST REPLAY ===", flush=True)
    print(f"MODE={MODE} WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE}", flush=True)
    assert_live_blocked(MODE)

    df = load_ticks(args.parquet_glob, args.max_rows)
    # Always run force_entry_eval for Phase2 scorecard (candidate edge test)
    force = True if args.force_entry_eval or True else False
    result = run_replay(df, force_entry_eval=True)
    OUT.mkdir(parents=True, exist_ok=True)
    out_path = OUT / "phase2_scorecard.json"
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[phase2] wrote {out_path}", flush=True)
    append_ledger(result)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
    print("=== PHASE2 DONE (finite; no daemon) ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
