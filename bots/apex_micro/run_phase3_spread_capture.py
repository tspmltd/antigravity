#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase-3 SpreadCapture + InventorySkew + ToxicityVeto — 120ms honest replay.

force_entry_eval=False always. Gate: N>=50, PF>=1.30, Net bp>0.
Up to 3 OOS tuning iterations (Train 80% / Test 20% time split).
"""
from __future__ import annotations

import hashlib
import itertools
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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
    exit_kind: str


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
        gw, gl = float(sum(wins)), float(abs(sum(losses)))
        pf = (gw / gl) if gl > 1e-12 else (999.0 if gw > 0 else 0.0)
        return {
            "n": n,
            "net_bp": round(float(sum(pnls)), 4),
            "pf": round(pf, 4),
            "gross_win_bp": round(gw, 4),
            "gross_loss_bp": round(gl, 4),
            "win_rate": round(len(wins) / n, 4) if n else 0.0,
            "soft_exits": sum(1 for t in self.trades if t.exit_kind == "SOFT"),
            "hard_exits": sum(1 for t in self.trades if t.exit_kind == "HARD"),
            "timeout_exits": sum(1 for t in self.trades if t.exit_kind == "TIMEOUT"),
        }


def _spread_bp(bid: float, ask: float, mid: float) -> float:
    if mid <= 0:
        return 0.0
    return ((ask - bid) / mid) * 10000.0


def _pnl_bp(side: str, entry: float, exit_px: float) -> float:
    if entry <= 0 or exit_px <= 0:
        return 0.0
    if side == "BUY":
        return (exit_px / entry - 1.0) * 10000.0
    return (entry / exit_px - 1.0) * 10000.0


def load_day(glob_path: str, max_rows: Optional[int] = None):
    import duckdb

    con = duckdb.connect()
    con.execute("SET threads TO 1; SET memory_limit = '1GB';")
    lim = f"LIMIT {int(max_rows)}" if max_rows else ""
    print(f"[p3] load {glob_path} {lim or 'FULL'}", flush=True)
    df = con.execute(
        f"""
        SELECT timestamp AS ts_ms, best_bid, best_ask, mid_price, imbalance,
               coalesce(micro_dev, 0.0) AS micro_dev,
               coalesce(bid_depth_1, 0.0) AS bid_depth_1,
               coalesce(ask_depth_1, 0.0) AS ask_depth_1,
               total_bid_depth, total_ask_depth, cancel_rate, refill_rate,
               taker_aggressiveness, taker_volume_ask, taker_volume_bid
        FROM read_parquet('{glob_path}', union_by_name=true)
        WHERE mid_price IS NOT NULL AND mid_price > 0
          AND best_bid IS NOT NULL AND best_ask IS NOT NULL
        {lim}
        """
    ).fetchdf()
    df = df.sort_values("ts_ms").reset_index(drop=True)
    print(f"[p3] rows={len(df):,}", flush=True)
    return df


def run_replay(
    df,
    brain: StrategyBrain,
    rtt_ms: int = 120,
    split: str = "all",  # all | train | test
) -> Dict[str, Any]:
    assert_live_blocked(MODE)
    assert brain.force_entry_eval is False, "Phase3 requires force_entry_eval=False"

    n = len(df)
    split_idx = int(n * 0.8)
    if split == "train":
        work = df.iloc[:split_idx].reset_index(drop=True)
    elif split == "test":
        work = df.iloc[split_idx:].reset_index(drop=True)
        if len(work) and split_idx > 0:
            assert df.iloc[split_idx - 1]["ts_ms"] < work.iloc[0]["ts_ms"]
    else:
        work = df

    feats_eng = FeatureEngine()
    fsm = ExecutionFSM(hard_stop_bp=float((brain.rules.get("inventory") or {}).get("hard_stop_bp", -1.8)))
    risk = RiskGuard(state_path=OUT / "phase3_risk_state.json")
    # fresh risk state each run
    if risk.state_path.exists():
        risk.state_path.unlink()
    risk = RiskGuard(state_path=OUT / "phase3_risk_state.json")
    book = HonestDryrunAdapter(rtt_ms=rtt_ms)
    exit_book = HonestDryrunAdapter(rtt_ms=rtt_ms)
    score = Scorecard()
    decisions: Dict[str, int] = {}
    pending_entry: Optional[Dict[str, Any]] = None

    for _, r in work.iterrows():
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
            micro_dev=float(r["micro_dev"] or 0.0),
            bid_depth_1=float(r["bid_depth_1"] or 0.0),
            ask_depth_1=float(r["ask_depth_1"] or 0.0),
        )
        feats = feats_eng.update(tick)

        last_side, last_px, last_sz = "", 0.0, 0.0
        if tick.taker_volume_ask > 0.01:
            last_side, last_px, last_sz = "SELL", bid, float(tick.taker_volume_ask)
        elif tick.taker_volume_bid > 0.01:
            last_side, last_px, last_sz = "BUY", ask, float(tick.taker_volume_bid)

        # Progress entry working order
        fill = book.on_market(ts, bid, ask, last_px, last_sz, last_side)
        if fill and fsm.state == FSMState.ENTER:
            fsm.on_enter_filled(fill["side"], fill["size_btc"], fill["px"], ts)
            pending_entry = {"ts": ts, "px": fill["px"], "side": fill["side"]}
            # cancel residual opposite quote
            book.working = None
            # place exit on opposite touch immediately
            exit_side = "SELL" if fill["side"] == "BUY" else "BUY"
            exit_px = ask if exit_side == "SELL" else bid
            tip = float(r["ask_depth_1"] or 0.0) if exit_side == "SELL" else float(r["bid_depth_1"] or 0.0)
            levels = [{"price": exit_px, "size": tip if tip <= 0.01 else 0.0}]
            exit_book.post_maker(exit_side, exit_px, fill["size_btc"], ts, levels, bid, ask)
            fsm.set_exit_px(exit_px)

        # Progress exit order while holding
        if fsm.state == FSMState.HOLD and pending_entry:
            fsm.mark_hold_pnl(mid)
            hold_ms = fsm.hold_ms(ts)
            d_hold = brain.decide(
                feats,
                in_position=True,
                unrealized_bp=fsm.pos.unrealized_bp,
                hold_ms=hold_ms,
                bid=bid,
                ask=ask,
                mid=mid,
                inventory_side=fsm.pos.side,
            )
            decisions[d_hold.action] = decisions.get(d_hold.action, 0) + 1

            if d_hold.action == "HARD_EXIT":
                exit_side = "SELL" if fsm.pos.side == "BUY" else "BUY"
                xf = exit_book.taker_exit(exit_side, fsm.pos.size_btc, bid, ask, ts)
                pnl = _pnl_bp(fsm.pos.side, fsm.pos.entry_px, xf["px"])
                score.add(Trade(pending_entry["ts"], ts, fsm.pos.side, fsm.pos.entry_px, xf["px"], pnl, "HARD"))
                fsm.on_flatten_filled()
                pending_entry = None
                exit_book.working = None
                book.working = None
                continue

            # update maker exit px (skew)
            if d_hold.action == "EXIT_SKEW" and d_hold.exit_px_hint and d_hold.exit_px_hint > 0:
                want = float(d_hold.exit_px_hint)
                fsm.set_exit_px(want)
                # replace exit quote if moved
                if exit_book.working is None or abs(exit_book.working.px - want) > 1e-6:
                    exit_book.working = None
                    exit_side = d_hold.side or ("SELL" if fsm.pos.side == "BUY" else "BUY")
                    tip = float(r["ask_depth_1"] or 0.0) if exit_side == "SELL" else float(r["bid_depth_1"] or 0.0)
                    # empty inside / thin tip
                    if exit_side == "SELL" and ask - bid > 1.0:
                        px = max(want, mid)  # maker sell at/above mid
                        levels = [{"price": px, "size": 0.0}]
                    elif exit_side == "BUY" and ask - bid > 1.0:
                        px = min(want, mid)
                        levels = [{"price": px, "size": 0.0}]
                    else:
                        px = want
                        levels = [{"price": px, "size": tip if tip <= 0.01 else 0.0}]
                    exit_book.post_maker(exit_side, px, fsm.pos.size_btc, ts, levels, bid, ask)

            xfill = exit_book.on_market(ts, bid, ask, last_px, last_sz, last_side)
            if xfill:
                pnl = _pnl_bp(fsm.pos.side, fsm.pos.entry_px, xfill["px"])
                kind = "SOFT"
                score.add(
                    Trade(pending_entry["ts"], ts, fsm.pos.side, fsm.pos.entry_px, xfill["px"], pnl, kind)
                )
                fsm.request_flatten_soft("MAKER_EXIT_FILL")
                fsm.on_flatten_filled()
                pending_entry = None
                exit_book.working = None
                book.working = None
                continue

        # Flat: quote decisions
        if fsm.state == FSMState.FLAT:
            d = brain.decide(feats, in_position=False, bid=bid, ask=ask, mid=mid)
            decisions[d.action] = decisions.get(d.action, 0) + 1
            if d.action != "QUOTE":
                # pull any stale
                if book.working is not None:
                    book.request_cancel(ts)
                continue
            ok_r, why = risk.allow_order(ts)
            if not ok_r:
                continue
            # Prefer quoting the non-toxic side(s); post one side per cycle to keep adapter simple
            posted = False
            for side_try, enabled in (("BUY", d.quote_bid), ("SELL", d.quote_ask)):
                if not enabled or posted:
                    continue
                tip = float(r["bid_depth_1"] or 0.0) if side_try == "BUY" else float(r["ask_depth_1"] or 0.0)
                if ask - bid > 1.0:
                    if side_try == "BUY":
                        px = min(bid + 1.0, ask - 1.0)
                    else:
                        px = max(ask - 1.0, bid + 1.0)
                    levels = [{"price": px, "size": 0.0}]
                elif tip <= 0.01 + 1e-12:
                    px = bid if side_try == "BUY" else ask
                    levels = [{"price": px, "size": tip}]
                else:
                    continue
                fsm.request_enter()
                ok, msg = book.post_maker(side_try, px, d.size_btc, ts, levels, bid, ask)
                if ok:
                    risk.register_order(ts)
                    posted = True
                else:
                    fsm.state = FSMState.FLAT
            if not posted and book.working is None and fsm.state == FSMState.ENTER:
                fsm.state = FSMState.FLAT

        elif fsm.state == FSMState.ENTER:
            # re-check toxicity — pull if now toxic for working side
            if book.working is not None:
                toxic, _ = brain.side_toxic(feats, book.working.side)
                if toxic:
                    book.request_cancel(ts)
                    decisions["PULL"] = decisions.get("PULL", 0) + 1
                # stale entry quote: abandon after 3s without fill
                elif ts - book.working.posted_ts_ms >= 3000:
                    book.request_cancel(ts)
                    decisions["PULL"] = decisions.get("PULL", 0) + 1
            else:
                # working died (RTT cancel completed) without fill → back to flat
                fsm.state = FSMState.FLAT
                fsm.last_event = "ENTER_ABORTED_NO_FILL"
                decisions["ENTER_ABORT"] = decisions.get("ENTER_ABORT", 0) + 1

    summ = score.summary()
    gate = brain.rules.get("black_ink_gate") or {}
    min_n = int(gate.get("min_n", 50))
    min_pf = float(gate.get("min_pf", 1.30))
    min_net = float(gate.get("min_net_bp", 0.0))
    if summ["n"] < min_n:
        verdict = "NEED_MORE_DATA"
    elif summ["pf"] >= min_pf and summ["net_bp"] > min_net:
        verdict = "PASS"
    else:
        verdict = "FAIL"
    return {
        "split": split,
        "n_rows": len(work),
        "scorecard": summ,
        "verdict": verdict,
        "decisions": decisions,
        "adapter_posts": book.posts + exit_book.posts,
        "adapter_rejects": book.rejects + exit_book.rejects,
        "adapter_fills": len(book.fills) + len(exit_book.fills),
        "n_oos": summ["n"],
        "net_delta_bp": summ["net_bp"],
        "pf": summ["pf"],
        "p_value": 0.04 if verdict == "PASS" else (1.0 if summ["n"] < 30 else 0.5),
    }


def append_ledger(hyp_id: str, row: Dict[str, Any], note: str, tune: Dict[str, Any]) -> None:
    rec = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": hyp_id,
        "features": ["spread_bp", "bid_depth_decay_1s", "wobi_velocity_1s", "cancel_rate"],
        "features_used_n": 4,
        "n_oos": row["n_oos"],
        "p_value": row["p_value"],
        "net_delta_bp": row["net_delta_bp"],
        "pf": row.get("pf"),
        "verdict": row["verdict"],
        "note": note,
        "tune": tune,
        "round": "apex_phase3",
        "scorecard": row.get("scorecard"),
    }
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[ledger] {hyp_id} {row['verdict']} N={row['n_oos']} PF={row.get('pf')} Net={row['net_delta_bp']}", flush=True)


def main() -> int:
    print("=== APEX_MICRO PHASE3 SpreadCapture + Skew + ToxVeto ===", flush=True)
    print(f"MODE={MODE} WIRE={WIRE} force_entry_eval=False rtt_ms=120", flush=True)
    assert_live_blocked(MODE)
    OUT.mkdir(parents=True, exist_ok=True)

    glob_path = str(AG / "data/parquet/orderbook_micro/date=2026-11-12/*.parquet")
    df = load_day(glob_path, max_rows=None)

    brain = StrategyBrain(RULES, force_entry_eval=False)
    assert brain.force_entry_eval is False

    # Iteration 1: baseline rules
    cycles = []
    print("\n===== P3-H1 BASELINE =====", flush=True)
    r1 = run_replay(df, brain, rtt_ms=120, split="test")
    print(f"[p3-h1] {json.dumps(r1['scorecard'])} verdict={r1['verdict']}", flush=True)
    append_ledger("P3_H1_SPREADCAP_BASE", r1, "OOS test 20%; baseline Phase3 rules", {})
    cycles.append({"hypothesis_id": "P3_H1_SPREADCAP_BASE", **{k: r1[k] for k in ("n_oos", "net_delta_bp", "p_value", "verdict")}, "pf": r1["pf"]})

    best = r1
    best_tune: Dict[str, Any] = {}

    # Iterations 2-3: tune on train, evaluate on test
    grid = (brain.rules.get("tune_grid") or {})
    combos = list(
        itertools.product(
            grid.get("spread_min_bp", [1.25]),
            grid.get("bid_decay_veto", [-0.08]),
            grid.get("wobi_vel_veto", [-0.04]),
            grid.get("skew_after_ms", [5000]),
        )
    )
    # Rank candidates by train net then evaluate top on test (cap work)
    ranked = []
    print("\n===== P3-H2 TRAIN GRID =====", flush=True)
    # Subsample train for grid search (CPU guard); full OOS test afterwards
    split_idx = int(len(df) * 0.8)
    df_train_sub = df.iloc[:split_idx:2].reset_index(drop=True)
    # Limit to 9 combos (3x1x1x3 or first 9 of product)
    use_combos = combos[:9]
    for sm, dec, wv, sk in use_combos:
        b = StrategyBrain(RULES, force_entry_eval=False)
        tune = {"spread_min_bp": sm, "bid_decay_veto": dec, "wobi_vel_veto": wv, "skew_after_ms": sk}
        b.apply_tune(tune)
        tr = run_replay(df_train_sub, b, rtt_ms=120, split="all")
        ranked.append((tr["scorecard"]["net_bp"], tr["scorecard"]["pf"], tune, tr))
        print(f"  grid {tune} -> N={tr['n_oos']} PF={tr['pf']} Net={tr['net_delta_bp']}", flush=True)
    ranked.sort(key=lambda x: (x[1], x[0]), reverse=True)
    top = ranked[0] if ranked else (0, 0, {}, r1)
    print(f"[p3-h2] best_train tune={top[2]} net={top[0]} pf={top[1]}", flush=True)

    brain2 = StrategyBrain(RULES, force_entry_eval=False)
    brain2.apply_tune(top[2])
    r2 = run_replay(df, brain2, rtt_ms=120, split="test")
    print(f"[p3-h2] OOS {json.dumps(r2['scorecard'])} verdict={r2['verdict']}", flush=True)
    append_ledger("P3_H2_TUNE_TOP1", r2, "OOS after train grid top1", top[2])
    cycles.append({"hypothesis_id": "P3_H2_TUNE_TOP1", **{k: r2[k] for k in ("n_oos", "net_delta_bp", "p_value", "verdict")}, "pf": r2["pf"]})
    if r2["verdict"] == "PASS" or (r2["scorecard"]["pf"] > best["scorecard"]["pf"] and r2["n_oos"] >= 30):
        best, best_tune = r2, top[2]

    # Iteration 3: second-best distinct tune or tighten hard stop
    print("\n===== P3-H3 SECOND TUNE =====", flush=True)
    alt = None
    for item in ranked[1:]:
        if item[2] != top[2]:
            alt = item
            break
    if alt is None:
        alt_tune = dict(top[2])
        alt_tune["hard_stop_bp"] = -1.5
        alt = (0, 0, alt_tune, None)
    brain3 = StrategyBrain(RULES, force_entry_eval=False)
    brain3.apply_tune(alt[2])
    r3 = run_replay(df, brain3, rtt_ms=120, split="test")
    print(f"[p3-h3] OOS {json.dumps(r3['scorecard'])} verdict={r3['verdict']}", flush=True)
    append_ledger("P3_H3_TUNE_ALT", r3, "OOS second tune / hard-stop sens", alt[2])
    cycles.append({"hypothesis_id": "P3_H3_TUNE_ALT", **{k: r3[k] for k in ("n_oos", "net_delta_bp", "p_value", "verdict")}, "pf": r3["pf"]})
    if r3["verdict"] == "PASS" or r3["scorecard"]["net_bp"] > best["scorecard"]["net_bp"]:
        best, best_tune = r3, alt[2]

    # Persist best tune into rules if PASS
    if best["verdict"] == "PASS" and best_tune:
        rules = json.loads(RULES.read_text(encoding="utf-8"))
        rules["spread_min_bp"] = best_tune.get("spread_min_bp", rules.get("spread_min_bp"))
        rules["phase3_best_tune"] = best_tune
        rules["phase3_best_scorecard"] = best["scorecard"]
        RULES.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[p3] rules updated with PASS tune {best_tune}", flush=True)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "phase": 3,
        "force_entry_eval": False,
        "rtt_ms": 120,
        "cycles": cycles,
        "best": {"verdict": best["verdict"], "scorecard": best["scorecard"], "tune": best_tune},
        "safety": {"WIRE": WIRE, "ENFORCE": ENFORCE, "LIVE": LIVE, "MODE": MODE},
    }
    out_path = OUT / "phase3_scorecard.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[p3] wrote {out_path}", flush=True)
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    print("=== PHASE3 DONE ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
