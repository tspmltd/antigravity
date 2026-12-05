#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WOBIMM4X2_HONEST — HONEST MM that adds while the live signal holds (WIRE=NO).

No lot cap. Flatten when the signal is gone or adverse.
CROSS ENTER / CROSS add still refused. EXIT CROSS still fills.
Not LIVE. Does not touch WOBIMM4_HONEST.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from pathlib import Path

os.environ["ENABLE_REAL_TRADING"] = "false"

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.run_dryrun_wobimm4 import (  # noqa: E402
    _append,
    _iso,
    _log,
    board_predicts_fill,
)
from antigravity.quant_pipeline.run_dryrun_wobimm4_honest import (  # noqa: E402
    WOBIMM4HonestDryRun,
)
from antigravity.quant_pipeline.wobimm4_policy import (  # noqa: E402
    BUY,
    SIZE_BTC,
    signed_signal,
)

OUT_DIR = AG / "data" / "mm_research" / "wobimm4x2_honest_dryrun"
OUT_DIR.mkdir(parents=True, exist_ok=True)


class WOBIMM4X2HonestDryRun(WOBIMM4HonestDryRun):
    LANE_NAME = "WOBIMM4X2_HONEST"
    SCALE_IN = True
    MAX_LOTS = 0
    STATE_FILE = AG / "data" / "dryrun_wobimm4x2_honest_state.json"
    PID_FILE = AG / "data" / "dryrun_wobimm4x2_honest.pid"
    LEDGER_FILE = OUT_DIR / "paired_ledger.jsonl"
    AUDIT_FILE = OUT_DIR / "audit.jsonl"
    STOP_FILE = AG / "data" / "WOBIMM4X2_HONEST_DRYRUN_STOP.flag"

    def _is_increase(self, side: str) -> bool:
        su = str(side or "").upper()
        if su == "BUY":
            return self.net >= 0
        if su == "SELL":
            return self.net <= 0
        return False

    def _post(self, side: str, px: float, why: str) -> None:
        self.working_side = side
        self.working_px = px
        self.working_id = f"SIM-{side}-{int(time.time() * 1000)}"
        self.posts += 1
        _append(
            self.audit_path,
            {"event": "ORDER_POSTED", "ts": _iso(), "side": side, "px": px, "id": self.working_id, "why": why},
        )
        _log(f"[{self.lane_name}] POST {side} @ {px:,.0f} ({why})")

    def _maybe_fill(self, execs, bid: float, ask: float) -> None:
        if self._confirm_predicted_fill(execs, bid, ask):
            return
        if not self.working_side or self._pending_fill:
            return
        src = board_predicts_fill(self.working_side, self.working_px, bid, ask, execs)
        if not src:
            return
        if src == "BOARD_TRADE":
            if self._is_increase(self.working_side):
                tape = getattr(self, "_tape", None) or {}
                live, live_why = signed_signal(
                    float(tape.get("wobi") or 0.0),
                    float(tape.get("recent_ofi") or 0.0),
                )
                want = BUY if str(self.working_side).upper() == "BUY" else -1
                if live != 0 and live != want:
                    _log(
                        f"[{self.lane_name}] CONFIRM_SKIP {self.working_side} @ "
                        f"{self.working_px:,.0f} ev_gone {live_why}"
                    )
                    self._pull("confirm_ev_gone")
                    return
            _log(
                f"[{self.lane_name}] CONFIRM {self.working_side} @ "
                f"{self.working_px:,.0f} src=BOARD_TRADE same-tick"
            )
            self._apply_fill(self.working_side, self.working_px, src)
            return
        self._predict_fill(src)

    def _confirm_predicted_fill(self, execs, bid: float, ask: float) -> bool:
        pend = self._pending_fill
        if pend and self._is_increase(str(pend.get("side") or "")):
            src = board_predicts_fill(str(pend["side"]), float(pend["px"]), bid, ask, execs)
            if src:
                tape = getattr(self, "_tape", None) or {}
                live, live_why = signed_signal(
                    float(tape.get("wobi") or 0.0),
                    float(tape.get("recent_ofi") or 0.0),
                )
                want = BUY if str(pend["side"]).upper() == "BUY" else -1
                if live != 0 and live != want:
                    _log(
                        f"[{self.lane_name}] CONFIRM_SKIP {pend['side']} @ "
                        f"{float(pend['px']):,.0f} ev_gone {live_why}"
                    )
                    self._pending_fill = None
                    self._pull("confirm_ev_gone")
                    return False
                pred_src = str(pend.get("src") or "")
                if src == "BOOK_CROSS" or pred_src == "BOOK_CROSS":
                    _log(
                        f"[{self.lane_name}] CONFIRM_SKIP {pend['side']} @ "
                        f"{float(pend['px']):,.0f} book_cross pred={pred_src} src={src}"
                    )
                    self._pending_fill = None
                    self._pull("confirm_book_cross")
                    return False
        if super(WOBIMM4HonestDryRun, self)._confirm_predicted_fill(execs, bid, ask):
            return True
        if (
            pend
            and self.working_side == pend.get("side")
            and abs(self.working_px - float(pend.get("px") or 0.0)) <= 1e-9
        ):
            self._pull("predict_miss")
        return False

    def _apply_fill(self, side: str, px: float, src: str) -> None:
        self.fills += 1
        _append(
            self.audit_path,
            {"event": "FILL", "ts": _iso(), "side": side, "px": px, "src": src, "id": self.working_id},
        )
        _log(f"[{self.lane_name}] FILL {side} @ {px:,.0f} src={src} net={self.net}")
        self.working_side = None
        self.working_px = 0.0
        self.working_id = ""
        close_why = self.pending_exit_why or "flip_flatten"
        if side == "BUY":
            if self.net < 0:
                self._close_ledger(px, src, close_why)
                self.pending_exit_why = ""
                return
            n = int(self.net)
            if n <= 0:
                self.net = 1
                self.entry_px = px
                self.entry_src = src
                self.entry_ts = time.time()
            else:
                self.entry_px = (self.entry_px * n + px) / (n + 1)
                self.net = n + 1
                _log(f"[{self.lane_name}] ADD LONG lots={self.net} vwap={self.entry_px:,.0f}")
            return
        if self.net > 0:
            self._close_ledger(px, src, close_why)
            self.pending_exit_why = ""
            return
        if self.buy_only:
            _log(f"[{self.lane_name}] ignore short fill (BUY_ONLY)")
            return
        n = abs(int(self.net))
        if n <= 0:
            self.net = -1
            self.entry_px = px
            self.entry_src = src
            self.entry_ts = time.time()
        else:
            self.entry_px = (self.entry_px * n + px) / (n + 1)
            self.net = -(n + 1)
            _log(f"[{self.lane_name}] ADD SHORT lots={self.net} vwap={self.entry_px:,.0f}")

    def _close_ledger(self, exit_px: float, src: str, why: str) -> None:
        if self.entry_px <= 0 or self.net == 0:
            return
        lots = abs(int(self.net))
        size = SIZE_BTC * lots
        if self.net > 0:
            pnl_bp = ((exit_px / self.entry_px) - 1.0) * 1e4
        else:
            pnl_bp = ((self.entry_px / exit_px) - 1.0) * 1e4
        pnl_j = pnl_bp * size * self.entry_px / 1e4
        self.pnl_bp += pnl_bp
        self.pnl_jpy += pnl_j
        self.trades += 1
        if pnl_bp > 0:
            self.wins += 1
        _append(
            self.ledger_path,
            {
                "ts": time.time(),
                "lane": self.lane_name,
                "action": "CLOSE_LONG" if self.net > 0 else "COVER_SHORT",
                "price": exit_px,
                "size": size,
                "lots": lots,
                "pnl_bp": round(pnl_bp, 2),
                "pnl_jpy": round(pnl_j, 1),
                "is_win": pnl_bp > 0,
                "source": src,
                "exit_reason": why,
                "entry_src": self.entry_src or "",
                "hold_s": round(time.time() - self.entry_ts, 1) if self.entry_ts else None,
            },
        )
        _log(f"[{self.lane_name}] CLOSE pnl={pnl_bp:+.2f}bp lots={lots} src={src} ({why})")
        if why.startswith("adverse_cut"):
            self.adverse_cuts += 1
        self.history.append(
            {
                "ts": time.time(),
                "pnl_bp": round(pnl_bp, 2),
                "pnl_jpy": round(pnl_j, 1),
                "is_win": pnl_bp > 0,
            }
        )
        self.net = 0
        self.entry_px = 0.0
        self.entry_src = ""
        self.entry_ts = 0.0
        self._cover_waiting = False
        self._flatten_waiting = False

    def send_discord_report(self, kind: str = "hourly") -> None:
        del kind
        return

    def metrics(self):
        m = super().metrics()
        m["model"] = self.LANE_NAME
        m["note"] = (
            "UKI one-sided · scale-in while signal · no lot cap · "
            "same-tick BOARD_TRADE · no CROSS ENTER · WIRE=NO"
        )
        return m


def main() -> int:
    parser = argparse.ArgumentParser(
        description="WOBIMM4X2_HONEST paper (WIRE=NO · add while signal)"
    )
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--source", type=str, default="shared_feeder")
    parser.add_argument("--report-interval", type=float, default=3600.0)
    args = parser.parse_args()
    runner = WOBIMM4X2HonestDryRun(
        interval_sec=args.interval,
        market_source=args.source,
        report_interval_sec=args.report_interval,
    )

    def _sig(signum, _frame):
        _log(f"signal {signum}")
        runner.stop()

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)
    return runner.run()


if __name__ == "__main__":
    sys.exit(main())
