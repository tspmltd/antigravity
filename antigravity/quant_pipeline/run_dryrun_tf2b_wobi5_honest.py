#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TF2B_WOBI5_HONEST — tight gate + board-imitation fills (WIRE=NO · TF series).

Post at wall-anchor. Fill with public_maker_fill (same as LIVE).
Not MM. Discord: TF2B_WOBI paper webhook. LIVE untouched.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
    calculate_optimal_order_price,
    _iso,
    _log,
)
from antigravity.quant_pipeline.run_dryrun_tf2b_wobi5 import TF2BWobi5DryRun  # noqa: E402
from antigravity.quant_pipeline.run_wobimm_live import public_maker_fill  # noqa: E402
from antigravity.quant_pipeline.wobimm3_policy import (  # noqa: E402
    FAVORABLE_WOBI,
    PULL,
    Wobi3Market,
    Wobi3Quote,
    decide,
    entry_gate,
)

OUT_DIR = AG / "data" / "mm_research" / "tf2b_wobi5_honest_dryrun"
OUT_DIR.mkdir(parents=True, exist_ok=True)
FEEDER_EXECS = AG / "data" / "market_feeder" / "executions.jsonl"


class TF2BWobi5HonestDryRun(TF2BWobi5DryRun):
    ENTRY_POLICY = "wobi5"
    LANE_NAME = "TF2B_WOBI5_HONEST"
    STATE_FILE = AG / "data" / "dryrun_tf2b_wobi5_honest_state.json"
    PID_FILE = AG / "data" / "dryrun_tf2b_wobi5_honest.pid"
    LEDGER_FILE = OUT_DIR / "paired_ledger.jsonl"
    AUDIT_FILE = OUT_DIR / "audit_events.jsonl"
    REPORT_MINUTE = 12

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.quote_side: Optional[str] = None
        self.quote_px = 0.0
        self.working_id = ""
        self.pending_exit_tag = ""
        self.pending_exit_reason = ""
        self.exec_fp: Optional[Any] = None
        self.honest_posts = 0
        self.honest_cancels = 0
        self.honest_fills = 0
        self.gate_pulls = 0
        self.queue_vetoes = 0
        self.micro_vetoes = 0
        self.prefill_pulls = 0
        self.board_fills = 0
        self._last_hb = 0.0
        self._init_exec_stream()

    def _init_exec_stream(self) -> None:
        if FEEDER_EXECS.exists():
            try:
                self.exec_fp = open(FEEDER_EXECS, "r", encoding="utf-8")
                self.exec_fp.seek(0, 2)
            except Exception as exc:
                _log(f"exec stream: {exc}")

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

    def _post_quote(self, side: str, px: float, why: str) -> None:
        side = side.lower()
        if self.quote_side == side and abs(self.quote_px - px) <= 1e-9:
            return
        # ENTER sits. Wall-anchor recalc every tick was 3736 posts / 126 fills.
        # EXIT may still move so the flatten print can land.
        if side == "buy" and self.quote_side == "buy":
            return
        if self.quote_side and self.quote_side != side:
            self.honest_cancels += 1
        self.quote_side = side
        self.quote_px = float(px)
        self.working_id = f"SIM-{side.upper()}-{int(time.time() * 1000)}"
        self.honest_posts += 1
        _log(f"[TF2B_WOBI5_HONEST] POST {side.upper()} @ {px:,.0f} ({why})")

    def _cancel_quote(self, why: str) -> None:
        if not self.quote_side:
            return
        _log(f"[TF2B_WOBI5_HONEST] CANCEL {self.quote_side.upper()} ({why})")
        self.honest_cancels += 1
        self.quote_side = None
        self.quote_px = 0.0
        self.working_id = ""
        self.pending_exit_tag = ""
        self.pending_exit_reason = ""

    def _on_honest_fill(
        self,
        side: str,
        px: float,
        src: str,
        snap: Any,
        now: float,
        m: Dict[str, Any],
        depth_bids: List[Dict[str, float]],
        depth_asks: List[Dict[str, float]],
    ) -> None:
        self.honest_fills += 1
        self.board_fills += 1
        self.quote_side = None
        self.quote_px = 0.0
        self.working_id = ""
        _log(f"[TF2B_WOBI5_HONEST] FILL {side.upper()} @ {px:,.0f} src={src}")
        if side == "buy" and not self.wobi3.position_side:
            self.apply_wobi3_entry_state("buy", px, now, depth_asks, mid_price=float(getattr(snap, "mid_price", px) or px))
            return
        if side == "sell" and self.wobi3.position_side:
            entry = float(self.wobi3.entry_price or px)
            pnl_bp = (px / entry - 1.0) * 1e4 if entry > 0 else 0.0
            pnl_j = self.wobi3._yen(pnl_bp)
            tag = self.pending_exit_tag or "HONEST_EXIT"
            reason = self.pending_exit_reason or src
            self.pending_exit_tag = ""
            self.pending_exit_reason = ""
            self._execute_exit_wobi3(px, pnl_bp, pnl_j, reason, tag, now)

    def _live_long_ev(self, m: Dict[str, Any]) -> bool:
        """Book still bid, prints not against. ofi=0 is silent, not opposite."""
        return float(m.get("wobi") or 0.0) >= FAVORABLE_WOBI and float(
            m.get("recent_ofi") or 0.0
        ) >= 0.0

    def _eval_wobi3_dynamic_exit(
        self,
        current_mid: float,
        depth_bids: List[Dict[str, float]],
        depth_asks: List[Dict[str, float]],
        m: Dict[str, Any],
        now: float,
    ):
        """Hold the long while live EV remains. Flatten when it is gone.

        n is small — FAST_HARVEST / FRONTIER while the bid edge is alive
        prevents accumulation. No new bp/time gate.
        """
        del depth_bids, depth_asks, now
        st = self.wobi3_trailing
        entry = float(st.entry_price or self.wobi3.entry_price or 0.0)
        if entry <= 0 or current_mid <= 0:
            return False, "HOLD", 0.0, ""
        wobi = float(m.get("wobi") or 0.0)
        ofi = float(m.get("recent_ofi") or 0.0)
        if self._live_long_ev(m):
            return False, "EV_HOLD", 0.0, f"ev_hold (wobi={wobi:+.2f} ofi={ofi:+.2f})"
        return True, "EV_GONE", current_mid, f"ev_gone (wobi={wobi:+.2f} ofi={ofi:+.2f})"

    def _record_gate(self, m: Dict[str, Any]) -> tuple[bool, str]:
        mkt = Wobi3Market(
            spread_bp=float(m.get("spread_bp") or 0.0),
            wobi=float(m.get("wobi") or 0.0),
            z_score=float(m.get("z_score") or 0.0),
            micro_dev_bp=float(m.get("micro_dev_bp") or 0.0),
            d_wobi_dt=float(m.get("d_wobi_dt") or 0.0),
            recent_ofi=float(m.get("recent_ofi") or 0.0),
            ask_depletion_vel=float(m.get("ask_depletion_vel") or 0.0),
        )
        ok, reason = entry_gate(mkt)
        self._last_wobi3_verdict = {
            "allowed": ok,
            "reason": reason,
            "metrics": {k: v for k, v in m.items() if not isinstance(v, list)},
            "side": "buy",
            "ts": _iso(),
        }
        return ok, reason

    def _stamp_veto(self, why: str) -> None:
        prev = self._last_wobi3_verdict or {}
        self._last_wobi3_verdict = {
            "allowed": False,
            "reason": why,
            "metrics": prev.get("metrics") or {},
            "side": "buy",
            "ts": _iso(),
        }

    def _maybe_fill_board(
        self,
        execs: List[Dict[str, Any]],
        bid: float,
        ask: float,
        snap: Any,
        now: float,
        m: Dict[str, Any],
        depth_bids: List,
        depth_asks: List,
    ) -> None:
        if not self.quote_side or self.quote_px <= 0:
            return
        hit = public_maker_fill(
            side=self.quote_side.upper(),
            price=self.quote_px,
            acceptance_id=self.working_id,
            public_execs=execs,
            best_bid=bid,
            best_ask=ask,
        )
        if not hit:
            return
        src, _sz = hit
        self._on_honest_fill(self.quote_side, self.quote_px, src, snap, now, m, depth_bids, depth_asks)

    def _post_bid(
        self,
        m: Dict[str, Any],
        depth_bids: List,
        depth_asks: List,
        mid: float,
        why: str,
        execs: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        del execs
        pref, desc = calculate_optimal_order_price(
            depth_bids, depth_asks, "buy", 5, 0.05, 1.0, mid
        )
        if pref <= 0:
            return
        self._post_quote("buy", pref, f"{why} [{desc}]")

    def _maybe_pull_bid(self, m: Dict[str, Any], bid: float, plan_intent: str, plan_reason: str) -> None:
        if self.quote_side != "buy":
            return
        del bid
        # Same as CSR-656: do not feed 0.5bp drift. Invert only.
        action, why = decide(
            Wobi3Quote(
                working_side="BUY",
                is_long=False,
                plan_intent=plan_intent,
                plan_reason=plan_reason,
                drift_bp=0.0,
                wobi=float(m.get("wobi") or 0.0),
                recent_ofi=float(m.get("recent_ofi") or 0.0),
            )
        )
        if action == PULL:
            if why in ("edge_drift", "edge_mu"):
                return
            self._cancel_quote(why)
            self.gate_pulls += 1

    def _tick_pair(self, snap: Any, now: float) -> None:
        try:
            self._tick_pair_inner(snap, now)
        except Exception as exc:
            _log(f"[TF2B_WOBI5_HONEST] tick error: {exc}")
        if now - self._last_hb >= 60.0:
            self._last_hb = now
            v = self._last_wobi3_verdict or {}
            q = self.quote_side or "FLAT"
            px = f"{self.quote_px:,.0f}" if self.quote_px else "-"
            _log(
                f"[TF2B_WOBI5_HONEST] hb quote={q} @{px} "
                f"gate={v.get('reason')} posts={self.honest_posts} "
                f"fills={self.honest_fills} pulls={self.gate_pulls}"
            )

    def _tick_pair_inner(self, snap: Any, now: float) -> None:
        m = self._extract_metrics(snap, now)
        mid = float(getattr(snap, "mid_price", 0.0) or m.get("mid_price") or 0.0)
        bid = float(getattr(snap, "best_bid", 0.0) or 0.0)
        ask = float(getattr(snap, "best_ask", 0.0) or 0.0)
        depth_bids, depth_asks = self._read_latest_depth()
        common = self._tf2bp_common(snap, m, now)
        execs = self._poll_execs()
        self._maybe_fill_board(execs, bid, ask, snap, now, m, depth_bids, depth_asks)

        pre = self.plan_wobi3_pre_tick(snap, now, m, depth_bids, depth_asks)
        if self.wobi3.position_side:
            self._record_gate(m)
            if pre.get("intent") == "EXIT":
                px, desc = calculate_optimal_order_price(
                    depth_bids, depth_asks, "sell", 5, 0.05, 1.0, mid
                )
                self.pending_exit_tag = str(pre.get("tag") or "EXIT")
                self.pending_exit_reason = str(pre.get("reason") or desc)
                self._post_quote("sell", px, f"EXIT {self.pending_exit_tag} {self.pending_exit_reason}")
            elif self.quote_side == "sell":
                self._cancel_quote("ev_hold")
            elif self.quote_side == "buy":
                self._cancel_quote("now_long")
            return

        if self.quote_side == "sell":
            self._cancel_quote("flat_drop_exit")

        # Resting maker: post while the LIVE-fit gate is true.
        # TF2BP buy is a 1-tick pulse used by instant-fill WOBI5; waiting on it
        # left HONEST with 1 POST / 4s CANCEL and then hours of silence.
        ok, gate_why = self._record_gate(m)
        if pre.get("intent") == "ENTER" or ok:
            why = str(pre.get("reason") or gate_why)
            if pre.get("intent") != "ENTER":
                res = self.wobi3.on_tick(**common)
                post = self.plan_wobi3_post_tick(res, now, m)
                self._record_gate(m)
                if post.get("intent") == "ENTER":
                    why = str(post.get("reason") or why)
            self._post_bid(m, depth_bids, depth_asks, mid, why, execs)
            return

        res = self.wobi3.on_tick(**common)
        post = self.plan_wobi3_post_tick(res, now, m)
        self._record_gate(m)
        if post.get("intent") == "ENTER":
            self._post_bid(m, depth_bids, depth_asks, mid, str(post.get("reason") or gate_why), execs)
            return
        self._maybe_pull_bid(
            m, bid, str(post.get("intent") or "HOLD"), str(post.get("reason") or "NO_TF2BP")
        )

    def metrics(self) -> Dict[str, Any]:
        m = super().metrics()
        m["model"] = "TF2B_WOBI5_HONEST"
        m["fill"] = "BOARD_IMITATION"
        w5 = m.get("TF2B_WOBI5")
        if w5 is not None:
            m["TF2B_WOBI5_HONEST"] = w5
        m["honest_fill"] = {
            "posts": self.honest_posts,
            "cancels": self.honest_cancels,
            "fills": self.honest_fills,
            "gate_pulls": self.gate_pulls,
            "board_fills": self.board_fills,
        }
        m["stack"] = (
            "TF2B_WOBI5_HONEST tight gate + ev_hold while live bid edge + "
            "sit ENTER (no 0.5bp drift pull) + "
            "BOARD_IMITATION public_maker_fill (same as LIVE)"
        )
        m["comment"] = self._generate_quant_comment(m)
        return m

    def _generate_quant_comment(self, m: Dict[str, Any]) -> str:
        w5 = m.get("TF2B_WOBI5_HONEST") or m.get("TF2B_WOBI5") or {}
        hf = m.get("honest_fill") or {}
        s1 = w5.get("stats_1h") or {}
        return (
            f"直近1h: TF2B_WOBI5_HONEST {s1.get('pnl_bp', 0):+.2f} bp "
            f"({s1.get('total_trades', 0)}件)。fill=BOARD_IMITATION。 "
            f"posts={hf.get('posts', 0)} fills={hf.get('fills', 0)}。"
        )

    def discord_payload(self, kind: str = "hourly") -> Dict[str, Any]:
        payload = super().discord_payload(kind)
        payload["username"] = "TF2B_WOBI5_HONEST"
        if payload.get("embeds"):
            emb = payload["embeds"][0]
            emb["title"] = str(emb.get("title") or "").replace("TF2B_WOBI5", "TF2B_WOBI5_HONEST")
            emb["description"] = (
                "**TF2B_WOBI5_HONEST** · TFシリーズ · WIRE=NO\n"
                "タイトゲート ＋ 壁アンカー ＋ BOARD_IMITATION fill。"
                "LIVE と同じ public_maker_fill。"
            )
            m = self.metrics()
            if emb.get("footer"):
                emb["footer"]["text"] = f"Antigravity Quants · TF2B_WOBI5_HONEST · {m.get('ts_jst')}"
        return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="TF2B_WOBI5_HONEST DryRun (WIRE=NO · TF · board-imitation)")
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--report-interval", type=float, default=3600.0)
    parser.add_argument("--source", type=str, default="shared_feeder")
    args = parser.parse_args()
    runner = TF2BWobi5HonestDryRun(
        interval_sec=args.interval,
        report_interval_sec=args.report_interval,
        market_source=args.source,
    )

    def _sig(signum, _frame):
        _log(f"signal {signum}")
        runner.stop()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    return runner.run()


if __name__ == "__main__":
    sys.exit(main())
