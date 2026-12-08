#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline ablation: MM instant HARD_STOP vs TF_OH / M2+ModelD hold traits.

READ-ONLY w.r.t. live processes, data/config, experiment_ledger, and existing
baselines (step123 / all_bt_results / focus_1). Writes only
data/research/bt_batch_summary/offline_mm_vs_tf_ablation.{json,md}.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY=False AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

JST = timezone(timedelta(hours=9))
FILLS = ROOT / "data" / "mm_research" / "fills.jsonl"
OUT_DIR = ROOT / "data" / "research" / "bt_batch_summary"
BT_JSON = OUT_DIR / "all_bt_results.json"
FOCUS_JSON = OUT_DIR / "focus_1_mm_vs_tf_tt.json"
ABC = Path(
    "/home/azureuser/gapcore-platform-alpha/data/research/abc_decomp_20261208/step123_baseline_report.json"
)
ALPHA_EVENTS = Path(
    os.environ.get(
        "ALPHA_EVENTS_DIR",
        "/home/azureuser/gapcore-platform-alpha/logs/shadow/resident",
    )
)
TAKER_FRICTION_BP = 2.5
STRAT_OH = "TF_OVERHEAT_STALL_900"
STRAT_BO = "TF_BREAKOUT_FLOW_EV_900"
STRAT_TT = "TF_TAKER_TREND_VR20_IMB85_120"
STRAT_MD = "MS1x2_PROT_MODEL_D"


@dataclass
class Trade:
    strategy_id: str
    entry_ts: float
    exit_ts: float
    pnl_bp: float
    hold_sec: float
    reason: str = ""
    side: str = ""
    hour_jst: int = 0
    is_hard_stop: bool = False
    exit_role: str = ""
    source: str = ""


@dataclass
class ArmMetrics:
    arm_id: str
    label: str
    trades_n: int
    total_net_bp: float
    winrate_pct: float
    pf: Optional[float]
    max_dd_bp: float
    calmar: Optional[float]
    hard_stop_n: int
    hold_med_s: Optional[float]
    friction_total_net_bp: float
    friction_delta_bp: float
    notes: str = ""
    extras: Dict[str, Any] = field(default_factory=dict)


def _parse_ts(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        if isinstance(v, (int, float)):
            fv = float(v)
            if fv > 1e12:
                return fv / 1000.0
            return fv
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    except Exception:
        return None


def _pct(xs: Sequence[float], p: float) -> Optional[float]:
    if not xs:
        return None
    s = sorted(float(x) for x in xs)
    i = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return s[i]


def metrics_from_trades(
    trades: Sequence[Trade],
    *,
    arm_id: str,
    label: str,
    notes: str = "",
    extras: Optional[Dict[str, Any]] = None,
) -> ArmMetrics:
    pnls = [float(t.pnl_bp) for t in trades]
    n = len(pnls)
    if n == 0:
        return ArmMetrics(
            arm_id=arm_id,
            label=label,
            trades_n=0,
            total_net_bp=0.0,
            winrate_pct=0.0,
            pf=None,
            max_dd_bp=0.0,
            calmar=None,
            hard_stop_n=0,
            hold_med_s=None,
            friction_total_net_bp=0.0,
            friction_delta_bp=0.0,
            notes=notes,
            extras=extras or {},
        )
    total = float(sum(pnls))
    wins = sum(1 for x in pnls if x > 0)
    gp = float(sum(x for x in pnls if x > 0))
    gl = float(sum(-x for x in pnls if x < 0))
    if gl > 0:
        pf: Optional[float] = gp / gl
    elif gp > 0:
        pf = None
        notes = (notes + "; PF=+inf").strip("; ")
    else:
        pf = None
    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    for x in pnls:
        eq += x
        if eq > peak:
            peak = eq
        dd = eq - peak
        if dd < max_dd:
            max_dd = dd
    calmar = (total / abs(max_dd)) if abs(max_dd) > 1e-12 else None
    holds = [float(t.hold_sec) for t in trades]
    hs_n = sum(1 for t in trades if t.is_hard_stop)
    fric = [x - TAKER_FRICTION_BP for x in pnls]
    fric_total = float(sum(fric))
    return ArmMetrics(
        arm_id=arm_id,
        label=label,
        trades_n=n,
        total_net_bp=round(total, 6),
        winrate_pct=round(100.0 * wins / n, 4),
        pf=(None if pf is None else round(pf, 6)),
        max_dd_bp=round(max_dd, 6),
        calmar=(None if calmar is None else round(calmar, 6)),
        hard_stop_n=hs_n,
        hold_med_s=_pct(holds, 0.5),
        friction_total_net_bp=round(fric_total, 6),
        friction_delta_bp=round(fric_total - total, 6),
        notes=notes,
        extras=extras or {},
    )


def load_mm_trades(path: Path = FILLS) -> Tuple[List[Trade], Dict[str, Any]]:
    meta: Dict[str, Any] = {"path": str(path), "exists": path.exists()}
    out: List[Trade] = []
    if not path.exists():
        return out, meta
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            if o.get("event") not in ("close", "reduce"):
                continue
            if o.get("realized_pnl_bp") is None:
                continue
            entry = _parse_ts(o.get("entry_ts"))
            exit_ = _parse_ts(o.get("ts"))
            if entry is None or exit_ is None or exit_ < entry:
                continue
            reason = str(o.get("reason") or "")
            hold = float(o.get("hold_sec") if o.get("hold_sec") is not None else (exit_ - entry))
            out.append(
                Trade(
                    strategy_id="MM_AGGRESSIVE_FILLS",
                    entry_ts=float(entry),
                    exit_ts=float(exit_),
                    pnl_bp=float(o["realized_pnl_bp"]),
                    hold_sec=hold,
                    reason=reason,
                    side=str(o.get("side") or ""),
                    hour_jst=datetime.fromtimestamp(float(entry), JST).hour,
                    is_hard_stop=reason.startswith("HARD_STOP"),
                    exit_role="maker",
                    source="fills.jsonl",
                )
            )
    out.sort(key=lambda t: (t.entry_ts, t.exit_ts))
    for a, b in zip(out, out[1:]):
        assert a.entry_ts <= b.entry_ts, "NON_CAUSAL_MM"
    meta["n"] = len(out)
    if out:
        meta["entry_first_jst"] = datetime.fromtimestamp(out[0].entry_ts, JST).isoformat()
        meta["entry_last_jst"] = datetime.fromtimestamp(out[-1].entry_ts, JST).isoformat()
    return out, meta


def _alpha_files(events_dir: Path) -> List[Path]:
    if not events_dir.exists():
        return []
    rotated = []
    for p in events_dir.glob("events.jsonl.*"):
        suf = p.name.split(".")[-1]
        if suf.isdigit():
            rotated.append((int(suf), p))
    rotated.sort(key=lambda x: -x[0])
    files = [p for _, p in rotated]
    cur = events_dir / "events.jsonl"
    if cur.exists():
        files.append(cur)
    return files


def load_alpha_trades(
    events_dir: Path = ALPHA_EVENTS,
) -> Tuple[List[Trade], Dict[str, Any]]:
    meta: Dict[str, Any] = {"path": str(events_dir), "exists": events_dir.exists()}
    fills: List[Dict[str, Any]] = []
    for fp in _alpha_files(events_dir):
        with fp.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if ev.get("event") != "virtual_fill" or ev.get("applied") is False:
                    continue
                ts = _parse_ts(ev.get("ts"))
                sid = str(ev.get("strategy_id") or "")
                try:
                    qty = int(ev.get("qty_lots") or 0)
                    px = float(ev.get("fill_price") or 0.0)
                except Exception:
                    continue
                if ts is None or not sid or qty == 0 or px <= 0:
                    continue
                fills.append(
                    {
                        "ts": ts,
                        "strategy_id": sid,
                        "qty_lots": qty,
                        "fill_price": px,
                        "order_role": str(ev.get("order_role") or ""),
                    }
                )
    fills.sort(key=lambda r: (r["ts"], r["strategy_id"]))
    stacks: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    trades: List[Trade] = []
    for f in fills:
        sid = f["strategy_id"]
        qty = int(f["qty_lots"])
        px = float(f["fill_price"])
        ts = float(f["ts"])
        remaining = qty
        while remaining != 0 and stacks[sid]:
            top = stacks[sid][-1]
            if (top["qty"] > 0 and remaining > 0) or (top["qty"] < 0 and remaining < 0):
                break
            close_n = min(abs(remaining), abs(int(top["qty"])))
            if int(top["qty"]) > 0:
                pnl = (px - top["px"]) / top["px"] * 10000.0 * close_n
                side = "BUY"
                top["qty"] = int(top["qty"]) - close_n
                remaining = int(remaining) + close_n
            else:
                pnl = (top["px"] - px) / top["px"] * 10000.0 * close_n
                side = "SELL"
                top["qty"] = int(top["qty"]) + close_n
                remaining = int(remaining) - close_n
            trades.append(
                Trade(
                    strategy_id=sid,
                    entry_ts=float(top["ts"]),
                    exit_ts=ts,
                    pnl_bp=float(pnl),
                    hold_sec=ts - float(top["ts"]),
                    side=side,
                    hour_jst=datetime.fromtimestamp(float(top["ts"]), JST).hour,
                    is_hard_stop=False,
                    exit_role=str(f.get("order_role") or ""),
                    source="alpha_events",
                    reason="virtual_fill_lifo",
                )
            )
            if int(top["qty"]) == 0:
                stacks[sid].pop()
        if remaining != 0:
            stacks[sid].append(
                {"ts": ts, "px": px, "qty": remaining, "order_role": f.get("order_role")}
            )
    trades.sort(key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    for a, b in zip(trades, trades[1:]):
        assert a.entry_ts <= b.entry_ts, "NON_CAUSAL_ALPHA"
    meta["fills_n"] = len(fills)
    meta["trades_n"] = len(trades)
    return trades, meta


def filter_trades(
    trades: Sequence[Trade], pred: Callable[[Trade], bool]
) -> List[Trade]:
    """Causal-safe filter: keep rows by as-of attributes of that trade only."""
    return [t for t in trades if pred(t)]


def arm_b_candidates(mm: List[Trade]) -> List[ArmMetrics]:
    """Offline suppression candidates + known anti-pattern controls."""
    arms: List[ArmMetrics] = []

    # B1: drop ultra-short HARD_STOP (<3s) — suppress instant stop chain
    b1 = filter_trades(
        mm, lambda t: not (t.is_hard_stop and t.hold_sec < 3.0)
    )
    arms.append(
        metrics_from_trades(
            b1,
            arm_id="B1",
            label="MM_suppress_HARD_STOP_hold_lt_3s",
            notes="exclude HARD_STOP with hold_sec<3; keep other trades",
            extras={"dropped_n": len(mm) - len(b1)},
        )
    )

    # B2: drop all HARD_STOP (extreme — records tradeoff)
    b2 = filter_trades(mm, lambda t: not t.is_hard_stop)
    arms.append(
        metrics_from_trades(
            b2,
            arm_id="B2",
            label="MM_exclude_all_HARD_STOP",
            notes="offline counterfactual: remove all HARD_STOP rows",
            extras={"dropped_n": len(mm) - len(b2)},
        )
    )

    # B3: suppress worst hours from focus_1 (08,14,17 JST)
    bad_hours = {8, 14, 17}
    b3 = filter_trades(mm, lambda t: t.hour_jst not in bad_hours)
    arms.append(
        metrics_from_trades(
            b3,
            arm_id="B3",
            label="MM_suppress_hours_08_14_17_JST",
            notes="drop entries in hours with focus_1 worst sum_bp",
            extras={"dropped_n": len(mm) - len(b3), "bad_hours": sorted(bad_hours)},
        )
    )

    # B4: suppress short-hold losses (<5s and pnl<0) regardless of reason
    b4 = filter_trades(mm, lambda t: not (t.hold_sec < 5.0 and t.pnl_bp < 0))
    arms.append(
        metrics_from_trades(
            b4,
            arm_id="B4",
            label="MM_suppress_short_hold_losses_lt_5s",
            notes="exclude losing trades with hold_sec<5",
            extras={"dropped_n": len(mm) - len(b4)},
        )
    )

    # B5: require min hold >=15s (blanket min-rest style)
    b5 = filter_trades(mm, lambda t: t.hold_sec >= 15.0)
    arms.append(
        metrics_from_trades(
            b5,
            arm_id="B5",
            label="MM_require_hold_ge_15s",
            notes="keep only trades that already lived >=15s",
            extras={"dropped_n": len(mm) - len(b5)},
        )
    )

    # Control Ctr1: no filter (alias of A — recorded for table completeness in B section notes)
    # Control Ctr2: blanket drop hold>60s (known reverse — keep only short)
    ctr2 = filter_trades(mm, lambda t: t.hold_sec <= 60.0)
    arms.append(
        metrics_from_trades(
            ctr2,
            arm_id="CTR_SHORT_ONLY_le_60s",
            label="CONTROL_keep_hold_le_60s",
            notes="anti-pattern control: prefer short holds only",
            extras={"dropped_n": len(mm) - len(ctr2)},
        )
    )

    # Control Ctr3: drop wins (absurd) — documents that naive filters can destroy edge
    ctr3 = filter_trades(mm, lambda t: t.pnl_bp <= 0)
    arms.append(
        metrics_from_trades(
            ctr3,
            arm_id="CTR_DROP_WINS",
            label="CONTROL_drop_all_wins",
            notes="anti-pattern control: remove winners",
            extras={"dropped_n": len(mm) - len(ctr3)},
        )
    )

    return arms


def sim_m2_plus_modeld(alpha: List[Trade]) -> Tuple[List[Trade], Dict[str, Any]]:
    """Rebuild M2 cap+netting on TF then append ModelD (same spirit as batch BT)."""
    tf = [t for t in alpha if t.strategy_id in (STRAT_OH, STRAT_BO, STRAT_TT)]
    md = [t for t in alpha if t.strategy_id == STRAT_MD]
    trend = {STRAT_BO, STRAT_TT}
    ordered = sorted(tf, key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    open_pos: List[Trade] = []
    accepted: List[Trade] = []
    skipped = 0
    credit = 0.0

    def sign(t: Trade) -> int:
        return 1 if t.side.upper() in ("BUY", "LONG", "B") else -1

    def open_trend_same(entry: Trade) -> bool:
        for p in open_pos:
            if p.strategy_id not in trend or p.strategy_id == entry.strategy_id:
                continue
            if p.entry_ts <= entry.entry_ts < p.exit_ts and sign(p) == sign(entry):
                return True
        return False

    for t in ordered:
        open_pos = [p for p in open_pos if p.exit_ts > t.entry_ts]
        if t.strategy_id in trend and open_trend_same(t):
            skipped += 1
            continue
        if t.strategy_id == STRAT_OH:
            for p in open_pos:
                if p.strategy_id in trend and sign(p) != sign(t):
                    if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                        credit += 1.0
        elif t.strategy_id in trend:
            for p in open_pos:
                if p.strategy_id == STRAT_OH and sign(p) != sign(t):
                    if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                        credit += 1.0
        open_pos.append(t)
        accepted.append(t)

    combo = list(accepted) + list(md)
    combo.sort(key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    # apply netting credit to last pnl copy
    if credit > 0 and combo:
        last = combo[-1]
        combo[-1] = Trade(
            strategy_id=last.strategy_id,
            entry_ts=last.entry_ts,
            exit_ts=last.exit_ts,
            pnl_bp=float(last.pnl_bp) + credit,
            hold_sec=last.hold_sec,
            reason=last.reason,
            side=last.side,
            hour_jst=last.hour_jst,
            is_hard_stop=last.is_hard_stop,
            exit_role=last.exit_role,
            source=last.source,
        )
    meta = {
        "tf_accepted_n": len(accepted),
        "skipped_dup": skipped,
        "modeld_n": len(md),
        "netting_credit_bp": credit,
        "combo_n": len(combo),
    }
    return combo, meta


def run() -> Dict[str, Any]:
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY is False
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    missing: List[str] = []
    sources: Dict[str, Any] = {}

    mm, mm_meta = load_mm_trades(FILLS)
    sources["fills_jsonl"] = mm_meta
    if not mm:
        missing.append(str(FILLS))

    alpha, alpha_meta = load_alpha_trades(ALPHA_EVENTS)
    sources["alpha_events"] = alpha_meta
    if not alpha:
        missing.append(str(ALPHA_EVENTS))

    bt_ref = {}
    if BT_JSON.exists():
        sources["all_bt_results"] = {"path": str(BT_JSON), "exists": True, "modified": False}
        bt_ref = {r["label"]: r for r in (json.loads(BT_JSON.read_text()).get("results") or [])}
    else:
        missing.append(str(BT_JSON))

    if FOCUS_JSON.exists():
        sources["focus_1"] = {"path": str(FOCUS_JSON), "exists": True, "modified": False}
    else:
        missing.append(str(FOCUS_JSON))

    abc_meta: Dict[str, Any] = {"path": str(ABC), "exists": ABC.exists()}
    if ABC.exists():
        abc = json.loads(ABC.read_text())
        vs = (abc.get("step1_pairing") or {}).get("valid_summary_ticks_pnl") or {}
        abc_meta["valid_rts_n"] = (abc.get("step1_pairing") or {}).get("valid_rts_n")
        abc_meta["valid_sum_pnl"] = vs.get("sum_pnl")
        abc_meta["hold_s_p50"] = vs.get("hold_s_p50")
        abc_meta["modified"] = False
    else:
        missing.append(str(ABC))
    sources["step123"] = abc_meta

    arms: List[ArmMetrics] = []

    # Arm A
    arms.append(
        metrics_from_trades(
            mm,
            arm_id="A",
            label="ArmA_MM_AGGRESSIVE_FILLS_baseline",
            notes="high-frequency instant HARD_STOP reproduction baseline",
            extras={
                "hard_stop_share": (sum(1 for t in mm if t.is_hard_stop) / len(mm)) if mm else None
            },
        )
    )

    # Arm B
    arms.extend(arm_b_candidates(mm))

    # Arm C
    oh = [t for t in alpha if t.strategy_id == STRAT_OH]
    arms.append(
        metrics_from_trades(
            oh,
            arm_id="C_TF_OH",
            label="ArmC_TF_OVERHEAT_STALL_900",
            notes="Alpha LIFO price-path bp; positive-hold contrast",
            extras={
                "bt_batch_ref_total_net_bp": (bt_ref.get("ALPHA_TF_OVERHEAT_STALL_900") or {}).get(
                    "total_net_bp"
                )
            },
        )
    )
    combo, combo_meta = sim_m2_plus_modeld(alpha)
    arms.append(
        metrics_from_trades(
            combo,
            arm_id="C_M2_MD",
            label="ArmC_ALPHA_M2_PLUS_MODELD",
            notes="offline rebuild M2+ModelD; unified_ledger not used",
            extras={
                **combo_meta,
                "bt_batch_ref_total_net_bp": (bt_ref.get("ALPHA_M2_PLUS_MODELD") or {}).get(
                    "total_net_bp"
                ),
            },
        )
    )

    # facts: improvements vs Arm A
    arm_a = next(a for a in arms if a.arm_id == "A")
    comparisons = []
    for a in arms:
        if a.arm_id == "A":
            continue
        comparisons.append(
            {
                "arm_id": a.arm_id,
                "label": a.label,
                "delta_total_net_bp_vs_A": round(a.total_net_bp - arm_a.total_net_bp, 6),
                "delta_hard_stop_n_vs_A": a.hard_stop_n - arm_a.hard_stop_n,
                "delta_trades_n_vs_A": a.trades_n - arm_a.trades_n,
                "delta_hold_med_s_vs_A": (
                    None
                    if a.hold_med_s is None or arm_a.hold_med_s is None
                    else round(a.hold_med_s - arm_a.hold_med_s, 6)
                ),
                "delta_wr_vs_A": round(a.winrate_pct - arm_a.winrate_pct, 4),
            }
        )

    payload = {
        "ts_jst": datetime.now(JST).isoformat(),
        "locks": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "friction_bp_per_rt": TAKER_FRICTION_BP,
        "sources": sources,
        "missing": missing,
        "baselines_modified": False,
        "arms": [asdict(a) for a in arms],
        "comparisons_vs_ArmA": comparisons,
        "note": (
            "Offline only. No process/config/ledger mutation. "
            "Arm B filters are counterfactual row drops on completed fills.jsonl trades "
            "(as-of attributes of each trade); not live policy."
        ),
    }
    return payload


def write_outputs(payload: Dict[str, Any], out_dir: Path = OUT_DIR) -> Dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_json = out_dir / "offline_mm_vs_tf_ablation.json"
    out_md = out_dir / "offline_mm_vs_tf_ablation.md"
    raw = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    out_json.write_text(raw + "\n", encoding="utf-8")

    lines = [
        "# Offline MM vs TF ablation",
        "",
        f"- ts_jst: `{payload['ts_jst']}`",
        f"- locks: `{json.dumps(payload['locks'])}`",
        f"- friction_bp_per_rt: `{payload['friction_bp_per_rt']}`",
        f"- baselines_modified: `{payload['baselines_modified']}`",
        "",
        "## Missing",
        "",
    ]
    if payload.get("missing"):
        for m in payload["missing"]:
            lines.append(f"- {m}")
    else:
        lines.append("- (none)")
    lines += [
        "",
        "## Arms",
        "",
        "| arm | label | Trades_N | Total_Net_bp | WR% | PF | Max_DD | Calmar | HARD_STOP_N | hold_med_s | fric_total | fric_delta | notes |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for a in payload.get("arms") or []:
        lines.append(
            "| {arm_id} | {label} | {trades_n} | {total_net_bp} | {winrate_pct} | {pf} | {max_dd_bp} | {calmar} | {hard_stop_n} | {hold_med_s} | {friction_total_net_bp} | {friction_delta_bp} | {notes} |".format(
                arm_id=a.get("arm_id"),
                label=a.get("label"),
                trades_n=a.get("trades_n"),
                total_net_bp=a.get("total_net_bp"),
                winrate_pct=a.get("winrate_pct"),
                pf=a.get("pf"),
                max_dd_bp=a.get("max_dd_bp"),
                calmar=a.get("calmar"),
                hard_stop_n=a.get("hard_stop_n"),
                hold_med_s=a.get("hold_med_s"),
                friction_total_net_bp=a.get("friction_total_net_bp"),
                friction_delta_bp=a.get("friction_delta_bp"),
                notes=(a.get("notes") or "").replace("|", "/"),
            )
        )
    lines += ["", "## vs Arm A", ""]
    for c in payload.get("comparisons_vs_ArmA") or []:
        lines.append(f"- `{json.dumps(c)}`")
    lines.append("")
    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "json": str(out_json),
        "json_bytes": out_json.stat().st_size,
        "md": str(out_md),
        "md_bytes": out_md.stat().st_size,
        "sha256_8": hashlib.sha256(raw.encode()).hexdigest()[:8],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = parser.parse_args()
    payload = run()
    meta = write_outputs(payload, out_dir=args.out_dir)
    print(
        json.dumps(
            {
                "ok": True,
                "locks": payload["locks"],
                "arms_n": len(payload.get("arms") or []),
                "missing": payload.get("missing"),
                "outputs": meta,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
