#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MS1X2_WOBI_HONEST — MS1 that adds while the live bid gate holds (WIRE=NO).

No lot cap. Flatten the stack when EV is gone.
Not LIVE. Does not touch MS1_WOBI_HONEST.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

os.environ["ENABLE_REAL_TRADING"] = "false"

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.run_dryrun_ms1_wobi_honest import (  # noqa: E402
    MS1WobiHonestDryRun,
)
from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
    calculate_optimal_order_price,
    _log,
)

OUT_DIR = AG / "data" / "mm_research" / "ms1x2_wobi_honest_dryrun"
OUT_DIR.mkdir(parents=True, exist_ok=True)


class MS1X2WobiHonestDryRun(MS1WobiHonestDryRun):
    ENTRY_POLICY = "ms1x2_wobi"
    LANE_NAME = "MS1X2_WOBI_HONEST"
    STATE_FILE = AG / "data" / "dryrun_ms1x2_wobi_honest_state.json"
    PID_FILE = AG / "data" / "dryrun_ms1x2_wobi_honest.pid"
    LEDGER_FILE = OUT_DIR / "paired_ledger.jsonl"
    AUDIT_FILE = OUT_DIR / "audit_events.jsonl"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.lots = 0

    def _post_quote(self, side: str, px: float, why: str) -> None:
        side = side.lower()
        if self.quote_side == side and abs(self.quote_px - px) <= 1e-9:
            return
        if side == "buy" and self.quote_side == "buy":
            return
        if self.quote_side and self.quote_side != side:
            self.honest_cancels += 1
        self.quote_side = side
        self.quote_px = float(px)
        self.working_id = f"SIM-{side.upper()}-{int(time.time() * 1000)}"
        self.honest_posts += 1
        _log(f"[{self.LANE_NAME}] POST {side.upper()} @ {px:,.0f} ({why})")
        if side == "buy":
            self.queue_obs.on_post_buy(
                now=time.time(),
                px=float(px),
                working_id=self.working_id,
                m=dict(self._last_m or {}),
            )

    def _cancel_quote(self, why: str) -> None:
        if not self.quote_side:
            return
        _log(f"[{self.LANE_NAME}] CANCEL {self.quote_side.upper()} ({why})")
        if self.quote_side == "buy":
            self.queue_obs.on_cancel_clear(why=why)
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
        _log(f"[{self.LANE_NAME}] FILL {side.upper()} @ {px:,.0f} src={src} lots={self.lots}")
        if side == "buy":
            if not self.wobi3.position_side:
                self.lots = 1
                self._pending_queue_fields = self.queue_obs.on_fill_buy(now=now, m=m)
                self.apply_wobi3_entry_state(
                    "buy",
                    px,
                    now,
                    depth_asks,
                    mid_price=float(getattr(snap, "mid_price", px) or px),
                )
                return
            n = max(1, int(self.lots))
            old = float(self.wobi3.entry_price or px)
            vwap = (old * n + px) / (n + 1)
            self.lots = n + 1
            self.wobi3.entry_price = vwap
            if getattr(self, "wobi3_trailing", None) is not None:
                self.wobi3_trailing.entry_price = vwap
            _log(f"[{self.LANE_NAME}] ADD LONG lots={self.lots} vwap={vwap:,.0f}")
            return
        if side == "sell" and self.wobi3.position_side:
            entry = float(self.wobi3.entry_price or px)
            pnl_bp = (px / entry - 1.0) * 1e4 if entry > 0 else 0.0
            lots = max(1, int(self.lots) or 1)
            pnl_j = self.wobi3._yen(pnl_bp) * lots
            tag = self.pending_exit_tag or "HONEST_EXIT"
            reason = self.pending_exit_reason or src
            self.pending_exit_tag = ""
            self.pending_exit_reason = ""
            self.lots = 0
            self._execute_exit_wobi3(px, pnl_bp, pnl_j, f"{reason} lots={lots}", tag, now)

    def _tick_pair_inner(self, snap: Any, now: float) -> None:
        m = self._extract_metrics(snap, now)
        self._last_m = m
        mid = float(getattr(snap, "mid_price", 0.0) or m.get("mid_price") or 0.0)
        bid = float(getattr(snap, "best_bid", 0.0) or 0.0)
        ask = float(getattr(snap, "best_ask", 0.0) or 0.0)
        depth_bids, depth_asks = self._read_latest_depth()
        common = self._tf2bp_common(snap, m, now)
        execs = self._poll_execs()
        self._maybe_fill_board(execs, bid, ask, snap, now, m, depth_bids, depth_asks)
        if self.quote_side == "buy" and not self.wobi3.position_side:
            self.queue_obs.on_resting_tick(now=now, m=m, quote_side="buy")

        pre = self.plan_wobi3_pre_tick(snap, now, m, depth_bids, depth_asks)
        if self.wobi3.position_side:
            ok, gate_why = self._record_gate(m)
            if pre.get("intent") == "EXIT":
                px, desc = calculate_optimal_order_price(
                    depth_bids, depth_asks, "sell", 5, 0.05, 1.0, mid
                )
                self.pending_exit_tag = str(pre.get("tag") or "EXIT")
                self.pending_exit_reason = str(pre.get("reason") or desc)
                self._post_quote(
                    "sell", px, f"EXIT {self.pending_exit_tag} {self.pending_exit_reason}"
                )
                return
            if ok:
                if self.quote_side == "sell":
                    self._cancel_quote("add_instead")
                why = f"add {gate_why}"
                self._post_bid(m, depth_bids, depth_asks, mid, why, execs)
                return
            if self.quote_side == "sell":
                self._cancel_quote("ev_hold")
            elif self.quote_side == "buy":
                self._cancel_quote("now_long")
            return

        if self.quote_side == "sell":
            self._cancel_quote("flat_drop_exit")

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
            self._post_bid(
                m, depth_bids, depth_asks, mid, str(post.get("reason") or gate_why), execs
            )
            return
        self._maybe_pull_bid(
            m, bid, str(post.get("intent") or "HOLD"), str(post.get("reason") or "NO_TF2BP")
        )

    def _tick_pair(self, snap: Any, now: float) -> None:
        try:
            self._tick_pair_inner(snap, now)
        except Exception as exc:
            _log(f"[{self.LANE_NAME}] tick error: {exc}")
        if now - self._last_hb >= 60.0:
            self._last_hb = now
            v = self._last_wobi3_verdict or {}
            q = self.quote_side or "FLAT"
            px = f"{self.quote_px:,.0f}" if self.quote_px else "-"
            _log(
                f"[{self.LANE_NAME}] hb quote={q} @{px} lots={self.lots} "
                f"gate={v.get('reason')} posts={self.honest_posts} "
                f"fills={self.honest_fills} pulls={self.gate_pulls}"
            )

    def send_discord_report(self, kind: str = "hourly") -> None:
        del kind
        return

    def metrics(self) -> Dict[str, Any]:
        m = super().metrics()
        m["model"] = self.LANE_NAME
        m["lots"] = int(self.lots)
        block = m.get("MS1_WOBI_HONEST") or m.get("TF2B_WOBI5") or {}
        if isinstance(block, dict):
            block = dict(block)
            block["lots"] = int(self.lots)
            pos = str(block.get("position") or "FLAT")
            if self.lots > 1 and pos != "FLAT":
                block["position"] = f"{pos} lots={self.lots}"
            m["MS1X2_WOBI_HONEST"] = block
        m["stack"] = (
            "MS1X2_WOBI_HONEST tight gate + add while live bid edge + "
            "no lot cap + BOARD_IMITATION"
        )
        return m


def main() -> int:
    parser = argparse.ArgumentParser(
        description="MS1X2_WOBI_HONEST DryRun (WIRE=NO · add while signal)"
    )
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--report-interval", type=float, default=3600.0)
    parser.add_argument("--source", type=str, default="shared_feeder")
    args = parser.parse_args()
    runner = MS1X2WobiHonestDryRun(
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
