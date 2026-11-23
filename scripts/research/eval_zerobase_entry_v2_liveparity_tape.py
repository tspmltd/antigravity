#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-base entry redesign on liveparity 200ms tape (streaming HonestPaperBook).

Single-pass streaming over tape JSONL — all hypothesis configs in parallel.
Fill stack: HonestPaperBook(strict_own_size=True) + post-ack LatencyBuffer
+ ToxicFillBias + CrossExitSlip DEFAULT_CROSS (-1.5bp).
No fwd_ features. No touch-only fills.
Does NOT touch unified-dryrun / feeder / experiment_ledger / LIVE / Go.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from antigravity.quant_pipeline.honest_paper_fill import HonestPaperBook  # noqa: E402
from antigravity.quant_pipeline.liveparity import (  # noqa: E402
    CrossExitSlip,
    LatencyBuffer,
    ToxicFillBias,
)
from scripts.research.prot_normal_paired import leave_top_k_net_bp  # noqa: E402

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
DEFAULT_TAPE = ROOT / "data" / "mm_research" / "liveparity_tape"
DEFAULT_OUT = (
    ROOT
    / "data"
    / "mm_research"
    / "zerobase_entry_hypotheses"
    / "v2_liveparity_tape_report.json"
)

SIZE_BTC = 0.001
POST_ACK_SEC = 0.08
EXIT_CROSS_SLIP_BP = -1.5
FORBIDDEN_PREFIXES = ("fwd_", "label_", "y_", "ae_", "realized_")


@dataclass
class Trade:
    hyp: str
    side: str
    entry_t: float
    exit_t: float
    entry_px: float
    exit_px: float
    pnl_bp: float
    hold_s: float
    exit_kind: str
    split: str = ""


@dataclass
class Working:
    side: str
    price: float
    post_t: float
    tag: str = "ENTRY"


@dataclass
class Position:
    side: str
    entry_px: float
    entry_t: float


@dataclass
class StratCfg:
    group: str
    name: str
    kind: str
    params: Dict[str, Any]
    tp_bp: float
    stop_bp: float
    max_hold_s: float
    cooldown_s: float = 5.0


@dataclass
class StratState:
    cfg: StratCfg
    paper: HonestPaperBook = field(default_factory=lambda: HonestPaperBook(strict_own_size=True))
    pos: Optional[Position] = None
    wo: Optional[Working] = None
    cool_until: float = 0.0
    trades: List[Trade] = field(default_factory=list)


def _parse_ts(ts_jst: str) -> float:
    s = str(ts_jst).replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return dt.timestamp()


def _pnl_bp(side: str, entry: float, exit_px: float) -> float:
    if side == "BUY":
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


def _cross_exit_px(side: str, mid: float, slip_bp: float = EXIT_CROSS_SLIP_BP) -> float:
    adv = abs(float(slip_bp))
    if side == "BUY":
        return mid * (1.0 + adv / 1e4)
    return mid * (1.0 - adv / 1e4)


def scorecard(trades: Sequence[Trade]) -> Dict[str, Any]:
    if not trades:
        return {
            "N": 0,
            "median_bp": 0.0,
            "leave_top3_net_bp": 0.0,
            "PF": 0.0,
            "maxDD": 0.0,
            "sum_bp": 0.0,
            "win_rate": 0.0,
            "avg_hold_s": 0.0,
        }
    rets = [float(t.pnl_bp) for t in trades]
    arr = np.array(rets, dtype=float)
    wins = float(arr[arr > 0].sum())
    losses = float(-arr[arr < 0].sum())
    pf = wins / losses if losses > 0 else (999.0 if wins > 0 else 0.0)
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min()) if len(eq) else 0.0
    holds = [float(t.hold_s) for t in trades]
    return {
        "N": int(len(rets)),
        "median_bp": round(float(np.median(arr)), 4),
        "leave_top3_net_bp": round(float(leave_top_k_net_bp(rets, 3)), 4),
        "PF": round(float(pf), 4),
        "maxDD": round(dd, 4),
        "sum_bp": round(float(arr.sum()), 4),
        "win_rate": round(float((arr > 0).mean()), 4),
        "avg_hold_s": round(float(np.mean(holds)), 4),
    }


def oos_pass(m: Dict[str, Any]) -> bool:
    return (
        int(m.get("N") or 0) >= 30
        and float(m.get("leave_top3_net_bp") or 0.0) > 0.0
        and float(m.get("PF") or 0.0) > 1.2
    )


def iter_tape(tape_dir: Path, max_rows: int = 0):
    files = sorted(tape_dir.rglob("*.jsonl"))
    if not files:
        raise FileNotFoundError(f"No jsonl under {tape_dir}")
    n = 0
    first_ts = None
    last_ts = None
    for fp in files:
        with fp.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                mid = float(o.get("mid") or 0.0)
                bb = float(o.get("bb") or 0.0)
                ba = float(o.get("ba") or 0.0)
                if mid <= 0 or bb <= 0 or ba <= 0:
                    continue
                ts = o.get("ts_jst")
                now = _parse_ts(ts) if ts else float(o.get("wall_ms") or 0) / 1000.0
                if first_ts is None:
                    first_ts = ts
                last_ts = ts
                prints = []
                for p in o.get("prints") or []:
                    if not isinstance(p, dict):
                        continue
                    prints.append(
                        {
                            "side": str(p.get("side") or "").upper(),
                            "price": float(p.get("price") or 0.0),
                            "size": float(p.get("size") or 0.0),
                        }
                    )
                bids_lv = [
                    {"price": float(x["price"]), "size": float(x["size"])}
                    for x in (o.get("bids_top") or [])
                    if isinstance(x, dict) and x.get("price") and x.get("size")
                ]
                asks_lv = [
                    {"price": float(x["price"]), "size": float(x["size"])}
                    for x in (o.get("asks_top") or [])
                    if isinstance(x, dict) and x.get("price") and x.get("size")
                ]
                bb_sz = float(o.get("bb_sz") or 0.0)
                ba_sz = float(o.get("ba_sz") or 0.0)
                if not bids_lv:
                    bids_lv = [{"price": bb, "size": max(bb_sz, SIZE_BTC)}]
                if not asks_lv:
                    asks_lv = [{"price": ba, "size": max(ba_sz, SIZE_BTC)}]
                yield {
                    "now": now,
                    "ts_jst": ts,
                    "mid": mid,
                    "bb": bb,
                    "ba": ba,
                    "bb_sz": bb_sz,
                    "ba_sz": ba_sz,
                    "spread": float(o.get("spread_bp") or 0.0),
                    "micro": float(o.get("micro_skew_bp") or 0.0),
                    "prints": prints,
                    "bids_lv": bids_lv,
                    "asks_lv": asks_lv,
                }
                n += 1
                if max_rows and n >= max_rows:
                    return
    # metadata via closure not available; caller counts


def build_cfgs() -> List[StratCfg]:
    cfgs: List[StratCfg] = [
        StratCfg(
            "BASE_LEGACY",
            "BASE_MS1_ofi_wobi0.20_L1",
            "BASE_MS1_L1",
            {"wobi_min": 0.20},
            1.5,
            -4.0,
            30.0,
        )
    ]
    for d, tp in ((1.5, 1.5), (2.0, 1.0), (2.0, 1.5), (2.0, 2.0), (3.0, 1.5)):
        cfgs.append(
            StratCfg(
                "H1_DEEP_MAKER",
                f"H1_d{d}_tp{tp}",
                "H1_DEEP",
                {"depth_bp": d},
                tp,
                -max(4.0, d + 2.0),
                45.0,
            )
        )
    for vol_min, dens_min, mom_min in (
        (2.0, 3.0, 0.8),
        (5.0, 5.0, 1.2),
        (10.0, 8.0, 2.0),
    ):
        cfgs.append(
            StratCfg(
                "H2_REGIME_SKIP",
                f"H2_vol{vol_min}_den{dens_min}_mom{mom_min}",
                "H2_REGIME",
                {"vol_min": vol_min, "dens_min": dens_min, "mom_min_bp": mom_min},
                1.5,
                -4.0,
                30.0,
            )
        )
    for sp in (2.5, 3.0, 4.0):
        cfgs.append(
            StratCfg(
                "H3_WIDE_SPREAD",
                f"H3_sp{sp}_tp1.5",
                "H3_SPREAD",
                {"spread_min_bp": sp},
                1.5,
                -4.0,
                25.0,
            )
        )
    for repl, mic in ((0.05, 0.3), (0.10, 0.5), (0.20, 0.8)):
        cfgs.append(
            StratCfg(
                "H4_REPLENISH_MICRO",
                f"H4_repl{repl}_micro{mic}",
                "H4_REPLENISH",
                {"repl_min": repl, "micro_min_bp": mic},
                1.5,
                -4.0,
                30.0,
            )
        )
    return cfgs


class FeatureRing:
    """Causal rolling features without storing full tape."""

    def __init__(self) -> None:
        self.prev_mid = 0.0
        self.prev_bb_sz = 0.0
        self.prev_ba_sz = 0.0
        self.mid_1s = 0.0
        self.t_1s = 0.0
        self.mid_5s = 0.0
        self.t_5s = 0.0
        self.mid_30s = 0.0
        self.t_30s = 0.0
        # print windows as deques of (t, buy, sell, n)
        self.ev_1s: List[Tuple[float, float, float, float]] = []
        self.ev_10s: List[Tuple[float, float, float, float]] = []
        self.sb = self.ss = self.sn1 = 0.0
        self.sn10 = 0.0

    def update(self, row: Dict[str, Any]) -> Dict[str, float]:
        now = row["now"]
        mid = row["mid"]
        bb_sz = row["bb_sz"]
        ba_sz = row["ba_sz"]
        if self.prev_mid <= 0:
            self.prev_mid = mid
            self.prev_bb_sz = bb_sz
            self.prev_ba_sz = ba_sz
            self.mid_1s = self.mid_5s = self.mid_30s = mid
            self.t_1s = self.t_5s = self.t_30s = now

        buy = sell = 0.0
        for p in row["prints"]:
            if p["side"] == "BUY":
                buy += p["size"]
            elif p["side"] == "SELL":
                sell += p["size"]
        npr = float(len(row["prints"]))
        self.ev_1s.append((now, buy, sell, npr))
        self.sb += buy
        self.ss += sell
        self.sn1 += npr
        self.ev_10s.append((now, buy, sell, npr))
        self.sn10 += npr
        while self.ev_1s and now - self.ev_1s[0][0] > 1.0:
            _, b, s, n = self.ev_1s.pop(0)
            self.sb -= b
            self.ss -= s
            self.sn1 -= n
        while self.ev_10s and now - self.ev_10s[0][0] > 10.0:
            _, _, _, n = self.ev_10s.pop(0)
            self.sn10 -= n

        if now - self.t_1s >= 1.0:
            self.mid_1s = mid
            self.t_1s = now
        if now - self.t_5s >= 5.0:
            # keep mid from ~5s ago: approximate by updating when gap exceeds
            # use previous mid_5s latch from last update cycle — store hist
            pass
        # simpler latch: store mid every tick in short ring — use event list of mid samples
        # For mom, compare to first sample older than window in mid_hist
        # Keep compact mid hist
        if not hasattr(self, "mid_hist"):
            self.mid_hist: List[Tuple[float, float]] = []
        self.mid_hist.append((now, mid))
        while self.mid_hist and now - self.mid_hist[0][0] > 30.0:
            self.mid_hist.pop(0)
        mid_1 = mid
        mid_5 = mid
        mid_30 = mid
        for tt, mm in self.mid_hist:
            if now - tt >= 1.0:
                mid_1 = mm
                break
        for tt, mm in self.mid_hist:
            if now - tt >= 5.0:
                mid_5 = mm
                break
        if self.mid_hist:
            mid_30 = self.mid_hist[0][1]

        den = max(bb_sz + ba_sz, 1e-12)
        wobi = (bb_sz - ba_sz) / den
        mom_1s = (mid - mid_1) / mid_1 * 1e4 if mid_1 > 0 else 0.0
        mom_5s = (mid - mid_5) / mid_5 * 1e4 if mid_5 > 0 else 0.0
        vol_30s = abs(mid - mid_30) / mid_30 * 1e4 if mid_30 > 0 else 0.0
        repl_b = repl_a = 0.0
        if abs(mid - self.prev_mid) / max(self.prev_mid, 1.0) * 1e4 < 0.2:
            if bb_sz > self.prev_bb_sz:
                repl_b = (bb_sz - self.prev_bb_sz) / max(self.prev_bb_sz, 1e-6)
            if ba_sz > self.prev_ba_sz:
                repl_a = (ba_sz - self.prev_ba_sz) / max(self.prev_ba_sz, 1e-6)
        self.prev_mid = mid
        self.prev_bb_sz = bb_sz
        self.prev_ba_sz = ba_sz
        return {
            "wobi": wobi,
            "ofi_1s": self.sb - self.ss,
            "buy_vol_1s": self.sb,
            "sell_vol_1s": self.ss,
            "density_10s": self.sn10,
            "mom_1s": mom_1s,
            "mom_5s": mom_5s,
            "vol_30s": vol_30s,
            "repl_bid": repl_b,
            "repl_ask": repl_a,
            "micro": float(row["micro"]),
        }


def signal_for(
    kind: str,
    params: Dict[str, Any],
    row: Dict[str, Any],
    feat: Dict[str, float],
) -> Optional[Tuple[str, float, str]]:
    mid, bb, ba = row["mid"], row["bb"], row["ba"]
    if kind == "BASE_MS1_L1":
        thr = float(params.get("wobi_min", 0.20))
        if feat["ofi_1s"] > 0 and feat["wobi"] >= thr:
            return "BUY", bb, "L1"
        if feat["ofi_1s"] < 0 and feat["wobi"] <= -thr:
            return "SELL", ba, "L1"
        return None
    if kind == "H1_DEEP":
        depth = float(params["depth_bp"])
        if feat["mom_5s"] <= -depth * 0.5:
            return "BUY", mid * (1.0 - depth / 1e4), "DEEP"
        if feat["mom_5s"] >= depth * 0.5:
            return "SELL", mid * (1.0 + depth / 1e4), "DEEP"
        if feat["wobi"] >= 0:
            return "BUY", mid * (1.0 - depth / 1e4), "DEEP"
        return "SELL", mid * (1.0 + depth / 1e4), "DEEP"
    if kind == "H2_REGIME":
        if feat["vol_30s"] < float(params["vol_min"]) or feat["density_10s"] < float(
            params["dens_min"]
        ):
            return None
        mom_min = float(params["mom_min_bp"])
        if feat["mom_5s"] >= mom_min:
            return "BUY", bb, "L1"
        if feat["mom_5s"] <= -mom_min:
            return "SELL", ba, "L1"
        return None
    if kind == "H3_SPREAD":
        if row["spread"] < float(params["spread_min_bp"]):
            return None
        edge_b = (mid - bb) / mid * 1e4
        edge_a = (ba - mid) / mid * 1e4
        if edge_b >= edge_a:
            return "BUY", bb, "L1"
        return "SELL", ba, "L1"
    if kind == "H4_REPLENISH":
        if (
            feat["repl_bid"] >= float(params["repl_min"])
            and feat["micro"] >= float(params["micro_min_bp"])
            and feat["buy_vol_1s"] >= feat["sell_vol_1s"]
        ):
            return "BUY", bb, "L1"
        if (
            feat["repl_ask"] >= float(params["repl_min"])
            and feat["micro"] <= -float(params["micro_min_bp"])
            and feat["sell_vol_1s"] >= feat["buy_vol_1s"]
        ):
            return "SELL", ba, "L1"
        return None
    raise ValueError(kind)


def step_strat(
    st: StratState,
    row: Dict[str, Any],
    feat: Dict[str, float],
    *,
    split: str,
    toxic: ToxicFillBias,
    cross_slip: CrossExitSlip,
) -> None:
    cfg = st.cfg
    now = row["now"]
    mid = row["mid"]
    bb = row["bb"]
    ba = row["ba"]
    prints = row["prints"]
    bids_lv = row["bids_lv"]
    asks_lv = row["asks_lv"]

    if st.pos is not None:
        pos = st.pos
        hold = now - pos.entry_t
        pnl = _pnl_bp(pos.side, pos.entry_px, mid)
        if st.wo is None or st.wo.tag != "TP":
            if pos.side == "BUY":
                st.wo = Working("SELL", pos.entry_px * (1.0 + cfg.tp_bp / 1e4), now, "TP")
            else:
                st.wo = Working("BUY", pos.entry_px * (1.0 - cfg.tp_bp / 1e4), now, "TP")
        wo = st.wo
        st.paper.sync_quote(
            has_bid=wo.side == "BUY",
            bid_price=wo.price if wo.side == "BUY" else 0.0,
            bid_size=SIZE_BTC,
            has_ask=wo.side == "SELL",
            ask_price=wo.price if wo.side == "SELL" else 0.0,
            ask_size=SIZE_BTC,
            bids=bids_lv,
            asks=asks_lv,
            now=now,
        )
        exit_now = False
        exit_kind = ""
        exit_px = mid
        if (now - wo.post_t) >= POST_ACK_SEC and prints:
            for order, _src in st.paper.consume(prints, bb, ba, now):
                exit_px = float(order.price)
                exit_kind = "MAKER_TP"
                exit_now = True
                break
        if not exit_now and pnl <= cfg.stop_bp:
            exit_px = _cross_exit_px(pos.side, mid, cross_slip.slip_bp("DEFAULT_CROSS"))
            exit_kind = "SL_CROSS"
            exit_now = True
        if not exit_now and hold >= cfg.max_hold_s:
            exit_px = _cross_exit_px(pos.side, mid, cross_slip.slip_bp("DEFAULT_CROSS"))
            exit_kind = "TIMEOUT_CROSS"
            exit_now = True
        if exit_now:
            st.trades.append(
                Trade(
                    hyp=cfg.name,
                    side=pos.side,
                    entry_t=pos.entry_t,
                    exit_t=now,
                    entry_px=pos.entry_px,
                    exit_px=exit_px,
                    pnl_bp=_pnl_bp(pos.side, pos.entry_px, exit_px),
                    hold_s=now - pos.entry_t,
                    exit_kind=exit_kind,
                    split=split,
                )
            )
            st.paper.request_cancel("BUY", now)
            st.paper.request_cancel("SELL", now)
            st.pos = None
            st.wo = None
            st.cool_until = now + cfg.cooldown_s
        return

    if now < st.cool_until:
        return
    sig = signal_for(cfg.kind, cfg.params, row, feat)
    if sig is None:
        if st.wo is not None:
            st.paper.request_cancel(st.wo.side, now)
            st.wo = None
        return
    side, px, tag = sig
    price_changed = st.wo is None or st.wo.side != side or abs(st.wo.price - px) > 1e-6
    stale = st.wo is not None and (now - st.wo.post_t) >= 2.0
    if price_changed:
        st.wo = Working(side, float(px), now, tag=tag)
        st.paper.sync_quote(
            has_bid=side == "BUY",
            bid_price=px if side == "BUY" else 0.0,
            bid_size=SIZE_BTC,
            has_ask=side == "SELL",
            ask_price=px if side == "SELL" else 0.0,
            ask_size=SIZE_BTC,
            bids=bids_lv,
            asks=asks_lv,
            now=now,
        )
    elif stale or prints:
        assert st.wo is not None
        st.paper.sync_quote(
            has_bid=st.wo.side == "BUY",
            bid_price=st.wo.price if st.wo.side == "BUY" else 0.0,
            bid_size=SIZE_BTC,
            has_ask=st.wo.side == "SELL",
            ask_price=st.wo.price if st.wo.side == "SELL" else 0.0,
            ask_size=SIZE_BTC,
            bids=bids_lv,
            asks=asks_lv,
            now=now,
        )
    else:
        return
    wo = st.wo
    assert wo is not None
    if (now - wo.post_t) < POST_ACK_SEC or not prints:
        return
    tot = feat["buy_vol_1s"] + feat["sell_vol_1s"] + 1e-12
    for order, _src in st.paper.consume(prints, bb, ba, now):
        fill_side = order.side
        fill_px = float(order.price)
        adverse = (
            feat["sell_vol_1s"] / tot if fill_side == "BUY" else feat["buy_vol_1s"] / tot
        )
        dec = toxic.decide(
            fill_side, feat["mom_1s"], adverse_tape=adverse, queue_depleted=True
        )
        if not dec.allow:
            st.paper.request_cancel(fill_side, now)
            st.wo = None
            break
        if dec.fill_px_shift_bp != 0.0:
            fill_px, _ = toxic.apply_px_shift(fill_side, fill_px, dec.fill_px_shift_bp)
        st.pos = Position(fill_side, fill_px, now)
        st.wo = None
        break


def first_pass_split_time(tape_dir: Path, max_rows: int = 0) -> Tuple[float, int, str, str, int]:
    """Return (t_mid, n, ts_start, ts_end, n_files)."""
    files = sorted(tape_dir.rglob("*.jsonl"))
    times: List[float] = []
    first = last = None
    for fp in files:
        with fp.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not o.get("mid"):
                    continue
                ts = o.get("ts_jst")
                now = _parse_ts(ts) if ts else float(o.get("wall_ms") or 0) / 1000.0
                times.append(now)
                if first is None:
                    first = ts
                last = ts
                if max_rows and len(times) >= max_rows:
                    break
        if max_rows and len(times) >= max_rows:
            break
    n = len(times)
    if n < 1000:
        raise RuntimeError(f"tape too small n={n}")
    t_mid = times[n // 2]
    return t_mid, n, str(first), str(last), len(files)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tape-dir", default=str(DEFAULT_TAPE))
    ap.add_argument("--out-path", default=str(DEFAULT_OUT))
    ap.add_argument("--max-rows", type=int, default=0)
    args = ap.parse_args()
    os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")

    toxic = ToxicFillBias()
    cross_slip = CrossExitSlip()
    _ = LatencyBuffer(post_ack_sec=POST_ACK_SEC)

    tape_dir = Path(args.tape_dir)
    print("[PASS1] count + split…", flush=True)
    t_mid, n_expect, ts_start, ts_end, n_files = first_pass_split_time(
        tape_dir, max_rows=int(args.max_rows or 0)
    )
    print(
        f"[PASS1] n={n_expect} files={n_files} mid_t={t_mid} {ts_start} .. {ts_end}",
        flush=True,
    )

    cfgs = build_cfgs()
    states = [StratState(cfg=c) for c in cfgs]
    feat_ring = FeatureRing()
    n = 0
    print(f"[PASS2] stream {len(states)} strategies…", flush=True)
    for row in iter_tape(tape_dir, max_rows=int(args.max_rows or 0)):
        feat = feat_ring.update(row)
        split = "IS" if row["now"] < t_mid else "OOS"
        for st in states:
            step_strat(st, row, feat, split=split, toxic=toxic, cross_slip=cross_slip)
        n += 1
        if n % 200000 == 0:
            print(f"[PASS2] rows={n}", flush=True)

    results: List[Dict[str, Any]] = []
    for st in states:
        is_tr = [t for t in st.trades if t.split == "IS"]
        oos_tr = [t for t in st.trades if t.split == "OOS"]
        is_m = scorecard(is_tr)
        oos_m = scorecard(oos_tr)
        results.append(
            {
                "group": st.cfg.group,
                "name": st.cfg.name,
                "kind": st.cfg.kind,
                "params": {
                    **st.cfg.params,
                    "tp_bp": st.cfg.tp_bp,
                    "stop_bp": st.cfg.stop_bp,
                    "max_hold_s": st.cfg.max_hold_s,
                },
                "IS": is_m,
                "OOS": oos_m,
                "OOS_pass": oos_pass(oos_m),
                "OOS_median_nonneg": float(oos_m.get("median_bp") or 0.0) >= 0.0,
            }
        )

    results_sorted = sorted(
        results,
        key=lambda r: (
            r["OOS_pass"],
            r["OOS"]["leave_top3_net_bp"],
            r["OOS"]["PF"],
            r["OOS"]["median_bp"],
        ),
        reverse=True,
    )
    passed = [r for r in results_sorted if r["OOS_pass"]]
    best_by_group: Dict[str, Any] = {}
    for g in (
        "BASE_LEGACY",
        "H1_DEEP_MAKER",
        "H2_REGIME_SKIP",
        "H3_WIDE_SPREAD",
        "H4_REPLENISH_MICRO",
    ):
        sub = [r for r in results_sorted if r["group"] == g]
        best_by_group[g] = sub[0] if sub else None

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "agent": "ZeroBaseEntryV2LiveparityTapeStreaming",
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "unified_dryrun_untouched": True,
            "feeder_untouched": True,
            "experiment_ledger_untouched": True,
            "go_edit": False,
            "article5": "Anti-Stale/Anti-Patchwork",
        },
        "data": {
            "tape_dir": str(tape_dir),
            "n_rows": n,
            "n_files": n_files,
            "ts_start": ts_start,
            "ts_end": ts_end,
            "split": "time_50_50",
            "t_mid_epoch": t_mid,
            "forbidden_prefixes": list(FORBIDDEN_PREFIXES),
            "engine": {
                "HonestPaperBook": "strict_own_size=True",
                "LatencyBuffer_post_ack_sec": POST_ACK_SEC,
                "ToxicFillBias": True,
                "CrossExitSlip_default_bp": cross_slip.slip_bp("DEFAULT_CROSS"),
                "size_btc": SIZE_BTC,
                "mode": "streaming_single_pass",
            },
        },
        "pass_rule": "OOS N>=30 AND leave_top3_net_bp>0 AND PF>1.2",
        "n_configs": len(results),
        "n_passed": len(passed),
        "passed": passed,
        "best_by_group": best_by_group,
        "all_results": results_sorted,
    }
    out = Path(args.out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("\n=== TAPE ===", flush=True)
    print(f"rows={n} files={n_files} {ts_start} .. {ts_end}", flush=True)
    print("\n=== RESULTS (OOS-ranked) ===", flush=True)
    print(
        f"{'name':40s} {'split':3s} {'N':>5s} {'med':>8s} {'L3':>8s} "
        f"{'PF':>6s} {'DD':>8s} {'sum':>9s} {'WR':>6s} {'hold':>7s} pass",
        flush=True,
    )
    for r in results_sorted:
        for split in ("IS", "OOS"):
            m = r[split]
            flag = "PASS" if (split == "OOS" and r["OOS_pass"]) else ""
            print(
                f"{r['name'][:40]:40s} {split:3s} {m['N']:5d} {m['median_bp']:+8.3f} "
                f"{m['leave_top3_net_bp']:+8.3f} {m['PF']:6.3f} {m['maxDD']:+8.3f} "
                f"{m['sum_bp']:+9.3f} {m['win_rate']:6.3f} {m['avg_hold_s']:7.2f} {flag}",
                flush=True,
            )
    print(f"\nPASSED={len(passed)} / {len(results)}", flush=True)
    print(f"OUT={out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
