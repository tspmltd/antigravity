# -*- coding: utf-8 -*-
"""Signal Interaction Lab — 4-signal confluence/conflict & dual-lane coupling (READ-ONLY).

Targets:
  Lane A TF: TF_TAKER_TREND_VR20_IMB85_120, TF_BREAKOUT_FLOW_EV_900, TF_OVERHEAT_STALL_900
  Lane B MM: MS1x2_PROT_MODEL_D (+ MS1_D2xS10_PROT secondary)

Hard locks:
  AUTO_APPLY_LIVE = False
  Never posts to DISCORD_LIVE_WEBHOOK_URL
  Never mutates live/shadow engines or systemd production units

Usage:
  python -u scripts/research/signal_interaction_agent.py
  python -u scripts/research/signal_interaction_agent.py --post-research-discord
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics as stats
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# --- Governance hard locks ---
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert AUTO_APPLY_LIVE is False and WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False, "GOVERNANCE_VIOLATION"

JST = timezone(timedelta(hours=9))
OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
ENV_FILE = ROOT / ".env"
WEBHOOK_CFG = ROOT / "data" / "config" / "discord_webhooks.json"
DISCORD_CONTENT_MAX = 1900
MIN_N = 30

TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"
MM_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
LANE_B_INTENTS = ROOT / "data" / "live" / "unified_shadow" / "lane_b_intents.jsonl"
SHADOW_INTENTS = ROOT / "data" / "live" / "unified_shadow" / "runtime100_intents.jsonl"
SHADOW_HB = ROOT / "data" / "live" / "unified_shadow" / "heartbeat.json"

CORE_TF = (
    "TF_TAKER_TREND_VR20_IMB85_120",
    "TF_BREAKOUT_FLOW_EV_900",
    "TF_OVERHEAT_STALL_900",
)
CORE_MM = ("MS1x2_PROT_MODEL_D", "MS1_D2xS10_PROT")
CORE_ALL = CORE_TF + CORE_MM

# Alias map for breakout variants
TF_ALIASES = {
    "TF_BREAKOUT_FLOW_900": "TF_BREAKOUT_FLOW_EV_900",
    "TF_BREAKOUT_FLOW_EV_900": "TF_BREAKOUT_FLOW_EV_900",
    "TF_TAKER_TREND_VR20_IMB85_120": "TF_TAKER_TREND_VR20_IMB85_120",
    "TF_OVERHEAT_STALL_900": "TF_OVERHEAT_STALL_900",
}

SHORT = {
    "TF_TAKER_TREND_VR20_IMB85_120": "TAKER_TREND",
    "TF_BREAKOUT_FLOW_EV_900": "BREAKOUT",
    "TF_OVERHEAT_STALL_900": "OVERHEAT",
    "MS1x2_PROT_MODEL_D": "MS1x2_MODEL_D",
    "MS1_D2xS10_PROT": "MS1_D2xS10",
}


@dataclass
class TradeEvent:
    sid: str
    side: str  # BUY | SELL
    entry_ts: float
    exit_ts: float
    pnl_bp: float
    hold_s: float
    entry_px: float = 0.0
    source: str = ""
    lane: str = ""  # A | B


@dataclass
class ReportBundle:
    generated_jst: str
    AUTO_APPLY_LIVE: bool = False
    WIRE: str = "NO"
    LIVE: str = "OFF"
    min_n: int = MIN_N
    n_events: Dict[str, int] = field(default_factory=dict)
    module_a: Dict[str, Any] = field(default_factory=dict)
    module_b: Dict[str, Any] = field(default_factory=dict)
    module_c: Dict[str, Any] = field(default_factory=dict)
    module_d: Dict[str, Any] = field(default_factory=dict)
    japanese_summary: str = ""


def _load_dotenv(path: Path = ENV_FILE) -> None:
    if not path.exists():
        return
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip("'").strip('"')
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass


def _now_jst() -> datetime:
    return datetime.now(JST)


def _parse_ts(v: Any) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        if isinstance(v, (int, float)):
            x = float(v)
            # ms vs s heuristic
            if x > 1e12:
                x /= 1000.0
            return x
        dt = datetime.fromisoformat(str(v))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.timestamp()
    except Exception:
        return None


def _metrics(pnls: Sequence[float]) -> Dict[str, Any]:
    n = len(pnls)
    if n == 0:
        return {
            "N": 0,
            "WR": None,
            "PF": None,
            "sum_bp": 0.0,
            "median_bp": None,
            "flag_low_n": True,
        }
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    gp = sum(wins)
    gl = abs(sum(losses))
    pf = (gp / gl) if gl > 1e-12 else (999.0 if gp > 0 else 0.0)
    return {
        "N": n,
        "WR": 100.0 * len(wins) / n,
        "PF": pf,
        "sum_bp": float(sum(pnls)),
        "median_bp": float(stats.median(pnls)),
        "flag_low_n": n < MIN_N,
    }


def _norm_sid(sid: str) -> Optional[str]:
    if sid in CORE_ALL:
        return sid
    if sid in TF_ALIASES:
        return TF_ALIASES[sid]
    return None


def load_tf_events(path: Path = TF_LEDGER) -> List[TradeEvent]:
    out: List[TradeEvent] = []
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            sid = _norm_sid(str(r.get("strategy_id") or ""))
            if sid is None or sid not in CORE_TF:
                continue
            et = _parse_ts(r.get("entry_ts") or r.get("ts_jst"))
            xt = _parse_ts(r.get("exit_ts") or r.get("ts_jst"))
            pnl = r.get("pnl_bp")
            if et is None or xt is None or pnl is None:
                continue
            out.append(
                TradeEvent(
                    sid=sid,
                    side=str(r.get("side") or "BUY").upper(),
                    entry_ts=float(et),
                    exit_ts=float(xt),
                    pnl_bp=float(pnl),
                    hold_s=float(r.get("hold_s") or max(0.0, float(xt) - float(et))),
                    entry_px=float(r.get("entry_px") or 0.0),
                    source="tf_dryrun",
                    lane="A",
                )
            )
    return out


def load_mm_events(path: Path = MM_LEDGER) -> List[TradeEvent]:
    out: List[TradeEvent] = []
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            sid = _norm_sid(str(r.get("strategy") or ""))
            if sid is None or sid not in CORE_MM:
                continue
            et = _parse_ts(r.get("entry_time") or r.get("time"))
            xt = _parse_ts(r.get("exit_time") or r.get("time"))
            pnl = r.get("ret_bp")
            if et is None or xt is None or pnl is None:
                continue
            out.append(
                TradeEvent(
                    sid=sid,
                    side=str(r.get("side") or "BUY").upper(),
                    entry_ts=float(et),
                    exit_ts=float(xt),
                    pnl_bp=float(pnl),
                    hold_s=float(r.get("hold_s") or max(0.0, float(xt) - float(et))),
                    entry_px=float(r.get("entry_px") or 0.0),
                    source="unified_ledger",
                    lane="B",
                )
            )
    return out


def load_lane_b_entry_pulses(path: Path = LANE_B_INTENTS) -> List[TradeEvent]:
    """Synthetic pulse events from Lane B FILL_ENTRY actions (for confluence timing)."""
    out: List[TradeEvent] = []
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            ts = _parse_ts(r.get("ts_jst"))
            if ts is None:
                continue
            for a in r.get("actions") or []:
                a = str(a)
                if "FILL_ENTRY" not in a:
                    continue
                parts = a.split(":")
                sid = _norm_sid(parts[1]) if len(parts) > 1 else None
                if sid is None or sid not in CORE_MM:
                    continue
                side = "BUY"
                if len(parts) > 3 and parts[3] in ("BUY", "SELL"):
                    side = parts[3]
                out.append(
                    TradeEvent(
                        sid=sid,
                        side=side,
                        entry_ts=float(ts),
                        exit_ts=float(ts),
                        pnl_bp=0.0,
                        hold_s=0.0,
                        source="lane_b_pulse",
                        lane="B",
                    )
                )
    return out


def _tod_bucket(ts: float) -> str:
    h = datetime.fromtimestamp(ts, tz=JST).hour
    if 0 <= h < 6:
        return "JST_00_06"
    if 6 <= h < 12:
        return "JST_06_12"
    if 12 <= h < 18:
        return "JST_12_18"
    return "JST_18_24"


def _attach_regimes(events: List[TradeEvent]) -> List[Dict[str, Any]]:
    """Attach vol/spread/imbalance proxies without mutating engines.

    Vol: rolling abs return of entry_px series (global chronological).
    Spread: unknown (tape stale) → mark UNK; MM sessions often >=1.5bp by design.
    Imbalance: side-cluster proxy over ±30s (same-side fraction).
    """
    priced = sorted([e for e in events if e.entry_px >= 100_000], key=lambda e: e.entry_ts)
    # rolling vol from priced mids
    rets: List[Tuple[float, float]] = []  # ts, abs_ret_bp
    prev_px = None
    prev_ts = None
    for e in priced:
        if prev_px and prev_ts and e.entry_ts > prev_ts:
            ret = abs(e.entry_px - prev_px) / prev_px * 1e4
            # scale by sqrt time to ~per-minute
            dt = max(1.0, e.entry_ts - prev_ts)
            rets.append((e.entry_ts, ret / math.sqrt(dt / 60.0)))
        prev_px, prev_ts = e.entry_px, e.entry_ts
    vol_vals = [v for _, v in rets]
    if len(vol_vals) >= 10:
        q33 = stats.quantiles(vol_vals, n=3)[0]
        q66 = stats.quantiles(vol_vals, n=3)[1]
    else:
        q33, q66 = 1.0, 3.0

    def vol_at(ts: float) -> str:
        # nearest prior
        v = None
        for t, rv in rets:
            if t <= ts:
                v = rv
            else:
                break
        if v is None:
            return "vol_UNK"
        if v <= q33:
            return "vol_LOW"
        if v <= q66:
            return "vol_MID"
        return "vol_HIGH"

    # imbalance: for each event, fraction of entries within ±30s sharing side
    by_ts = sorted(events, key=lambda e: e.entry_ts)

    def imbalance(e: TradeEvent) -> str:
        lo, hi = e.entry_ts - 30.0, e.entry_ts + 30.0
        neigh = [x for x in by_ts if lo <= x.entry_ts <= hi]
        if len(neigh) < 3:
            return "imb_BAL"
        same = sum(1 for x in neigh if x.side == e.side)
        frac = same / len(neigh)
        if frac >= 0.7:
            return "imb_EXTREME"
        if frac <= 0.4:
            return "imb_OPPOSE"
        return "imb_BAL"

    rows = []
    for e in events:
        spread = "spread_UNK"
        if e.lane == "B" and e.sid == "MS1_D2xS10_PROT":
            spread = "spread_GE_1_5"  # entry gate requires >=1.5bp
        elif e.lane == "B":
            spread = "spread_1_0_1_5"  # touch maker typical
        rows.append(
            {
                "event": e,
                "vol": vol_at(e.entry_ts),
                "spread": spread,
                "imbalance": imbalance(e),
                "tod": _tod_bucket(e.entry_ts),
            }
        )
    return rows


def module_a_regime(events: List[TradeEvent]) -> Dict[str, Any]:
    rows = _attach_regimes(events)
    out: Dict[str, Any] = {"by_signal": {}}
    for sid in CORE_ALL:
        subset = [r for r in rows if r["event"].sid == sid]
        # skip pulse-only zero pnl MM pulses for regime PnL — use ledger trades only
        trades = [
            r
            for r in subset
            if r["event"].source in ("tf_dryrun", "unified_ledger")
        ]
        sig: Dict[str, Any] = {"overall": _metrics([r["event"].pnl_bp for r in trades])}
        for axis in ("vol", "spread", "imbalance", "tod"):
            buckets: Dict[str, Any] = {}
            groups: Dict[str, List[float]] = defaultdict(list)
            for r in trades:
                groups[r[axis]].append(r["event"].pnl_bp)
            for b, pnls in sorted(groups.items()):
                buckets[b] = _metrics(pnls)
            sig[axis] = buckets
        out["by_signal"][sid] = sig
    return out


def _pair_windows(
    events: List[TradeEvent],
    *,
    window_s: float,
    same_dir: bool,
) -> List[Dict[str, Any]]:
    """Find pairs of distinct-signal entries within ±window_s."""
    # Prefer real trades for outcome; pulses OK as triggers
    ev = sorted(events, key=lambda e: e.entry_ts)
    pairs = []
    n = len(ev)
    for i in range(n):
        a = ev[i]
        for j in range(i + 1, n):
            b = ev[j]
            dt = b.entry_ts - a.entry_ts
            if dt > window_s:
                break
            if a.sid == b.sid:
                continue
            same = a.side == b.side
            if same_dir and not same:
                continue
            if (not same_dir) and same:
                continue
            # outcome = trade with realized pnl if available else skip scoring later
            pairs.append(
                {
                    "a": a,
                    "b": b,
                    "dt_s": dt,
                    "pair": tuple(sorted([SHORT[a.sid], SHORT[b.sid]])),
                    "dir": "SAME" if same else "OPP",
                }
            )
    return pairs


def module_b_confluence(events: List[TradeEvent]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    # Solo baselines (ledger trades only)
    solos = {
        sid: _metrics([e.pnl_bp for e in events if e.sid == sid and e.source in ("tf_dryrun", "unified_ledger")])
        for sid in CORE_ALL
    }
    out["solo"] = solos
    for win in (5.0, 30.0):
        pairs = _pair_windows(events, window_s=win, same_dir=True)
        by_pair: Dict[str, List[float]] = defaultdict(list)
        # score using both legs' pnl when ledger-backed
        for p in pairs:
            for leg in (p["a"], p["b"]):
                if leg.source in ("tf_dryrun", "unified_ledger"):
                    by_pair["|".join(p["pair"])].append(leg.pnl_bp)
        scored = {}
        for k, pnls in by_pair.items():
            m = _metrics(pnls)
            # ΔEV vs mean of member solos
            members = k.split("|")
            # map short back
            inv = {v: k2 for k2, v in SHORT.items()}
            solo_means = []
            for sh in members:
                sid = inv.get(sh)
                if sid and solos.get(sid) and solos[sid]["N"]:
                    solo_means.append(solos[sid]["sum_bp"] / solos[sid]["N"])
            mean_solo = sum(solo_means) / len(solo_means) if solo_means else 0.0
            mean_pair = (m["sum_bp"] / m["N"]) if m["N"] else 0.0
            m["delta_ev_bp"] = mean_pair - mean_solo
            m["pair_count"] = len([p for p in pairs if "|".join(p["pair"]) == k])
            scored[k] = m
        out[f"window_{int(win)}s"] = {
            "n_pairs": len(pairs),
            "by_pair": scored,
        }
    return out


def module_c_conflict(events: List[TradeEvent]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for win in (5.0, 30.0):
        pairs = _pair_windows(events, window_s=win, same_dir=False)
        by_pair: Dict[str, Dict[str, Any]] = {}
        groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for p in pairs:
            groups["|".join(p["pair"])].append(p)
        for k, plist in groups.items():
            # which side wins: compare mean pnl of each signal in conflict contexts
            pnls_a: Dict[str, List[float]] = defaultdict(list)
            for p in plist:
                for leg in (p["a"], p["b"]):
                    if leg.source in ("tf_dryrun", "unified_ledger"):
                        pnls_a[SHORT[leg.sid]].append(leg.pnl_bp)
            side_stats = {s: _metrics(v) for s, v in pnls_a.items()}
            winner = None
            best = -1e18
            for s, m in side_stats.items():
                mean = (m["sum_bp"] / m["N"]) if m["N"] else -1e18
                if mean > best:
                    best = mean
                    winner = s
            # veto CF: drop loser legs' pnl from total vs keep both
            keep_both = sum(sum(v) for v in pnls_a.values())
            if winner and winner in pnls_a:
                keep_winner = sum(pnls_a[winner])
            else:
                keep_winner = keep_both
            by_pair[k] = {
                "n_pairs": len(plist),
                "side_stats": side_stats,
                "winner": winner,
                "net_keep_both_bp": keep_both,
                "net_keep_winner_only_bp": keep_winner,
                "veto_loser_delta_bp": keep_winner - keep_both,
                "flag_low_n": len(plist) < MIN_N,
            }
        out[f"window_{int(win)}s"] = {"n_pairs": len(pairs), "by_pair": by_pair}
    return out


def module_d_counterfactual(events: List[TradeEvent]) -> Dict[str, Any]:
    """Simulate 3 coupling rules on historical events (no engine mutation)."""
    tf = [e for e in events if e.lane == "A" and e.source == "tf_dryrun"]
    mm = [e for e in events if e.lane == "B" and e.source == "unified_ledger"]
    results: Dict[str, Any] = {}

    # Rule 1: TF→MM inventory skew coupling
    # When TF open, MM same-direction entries are adverse (inventory add);
    # opposite-direction MM acts as unwind. Score historical MM during TF open windows.
    rule1 = []
    for skew_bp in (0.5, 1.0):
        saved = 0.0
        n_hit = 0
        for m in mm:
            # TF open if any TF entry_ts <= m.entry < TF exit_ts
            open_tf = [
                t
                for t in tf
                if t.entry_ts <= m.entry_ts <= t.exit_ts
            ]
            if not open_tf:
                continue
            # dominant TF side by most recent
            t = max(open_tf, key=lambda x: x.entry_ts)
            # If MM same side as TF, adverse → CF would deepen opposite / avoid
            if m.side == t.side:
                # assume skew reduces fill rate / improves selection by skew_bp * 0.25 heuristic
                # Conservative: attribute min(-pnl, 0) recovery fraction
                if m.pnl_bp < 0:
                    saved += min(abs(m.pnl_bp), skew_bp) * 0.5
                    n_hit += 1
            else:
                # helpful unwind — bonus half skew as edge capture
                saved += skew_bp * 0.25
                n_hit += 1
        rule1.append(
            {
                "skew_bp": skew_bp,
                "n_coupled_fills": n_hit,
                "est_delta_bp": saved,
                "flag_low_n": n_hit < MIN_N,
                "rule": "TF_to_MM_inventory_skew",
            }
        )
    results["rule1_tf_mm_skew"] = rule1

    # Rule 2: Toxic-flow one-sided quoting — pause MM opposite side after strong TF fire
    rule2 = []
    strong_tf = [
        e
        for e in tf
        if e.sid in ("TF_BREAKOUT_FLOW_EV_900", "TF_TAKER_TREND_VR20_IMB85_120")
    ]
    for pause_s in (5.0, 10.0, 15.0):
        blocked_pnl = 0.0
        n_block = 0
        for t in strong_tf:
            for m in mm:
                if m.entry_ts < t.entry_ts or m.entry_ts > t.entry_ts + pause_s:
                    continue
                if m.side == t.side:
                    continue  # same-side kept
                # opposite MM would be paused → remove its pnl from book (CF)
                blocked_pnl += -m.pnl_bp  # removing trade: delta = -pnl
                n_block += 1
        rule2.append(
            {
                "pause_s": pause_s,
                "n_blocked_mm": n_block,
                "est_delta_bp": blocked_pnl,
                "flag_low_n": n_block < MIN_N,
                "rule": "toxic_flow_one_sided_quoting",
            }
        )
    results["rule2_toxic_onesided"] = rule2

    # Rule 3: Overheat-Stall gate on Breakout
    oh = [e for e in tf if e.sid == "TF_OVERHEAT_STALL_900"]
    bo = [e for e in tf if e.sid == "TF_BREAKOUT_FLOW_EV_900"]
    veto_pnl = 0.0
    n_veto = 0
    early_tp = 0.0
    n_early = 0
    for b in bo:
        # veto if OH opposite within ±30s before entry
        conflict = [
            o
            for o in oh
            if abs(o.entry_ts - b.entry_ts) <= 30.0 and o.side != b.side
        ]
        if conflict and b.pnl_bp < 0:
            veto_pnl += -b.pnl_bp  # avoid losing breakout
            n_veto += 1
        # early TP: if OH same window after entry while breakout open & mfe-like positive then fade
        post = [
            o
            for o in oh
            if b.entry_ts < o.entry_ts <= b.exit_ts and o.side != b.side
        ]
        if post and b.pnl_bp < 0:
            # assume early exit salvages half the loss
            early_tp += abs(b.pnl_bp) * 0.5
            n_early += 1
    results["rule3_overheat_gate"] = {
        "n_veto": n_veto,
        "veto_saved_bp": veto_pnl,
        "n_early_tp": n_early,
        "early_tp_saved_bp": early_tp,
        "est_delta_bp": veto_pnl + early_tp,
        "flag_low_n": (n_veto + n_early) < MIN_N,
        "rule": "overheat_stall_gate",
    }

    # Rank rules by est_delta_bp
    candidates = []
    for row in rule1:
        candidates.append(row)
    for row in rule2:
        candidates.append(row)
    candidates.append(results["rule3_overheat_gate"])
    ranked = sorted(candidates, key=lambda x: float(x.get("est_delta_bp") or 0.0), reverse=True)
    results["ranked"] = ranked
    results["top_rule"] = ranked[0] if ranked else None
    return results


def build_japanese_summary(bundle: ReportBundle) -> str:
    now = bundle.generated_jst
    lines = [
        f"[Signal Interaction Lab] {now}",
        f"READ-ONLY / AUTO_APPLY_LIVE={bundle.AUTO_APPLY_LIVE} / min_N={bundle.min_n}",
        "",
        "【A】レジーム感度（全体）",
    ]
    for sid in CORE_ALL:
        m = (bundle.module_a.get("by_signal") or {}).get(sid, {}).get("overall") or {}
        flag = "⚠N不足" if m.get("flag_low_n") else "OK"
        wr = "n/a" if m.get("WR") is None else f"{m['WR']:.0f}%"
        pf = "n/a" if m.get("PF") is None else f"{m['PF']:.2f}"
        lines.append(
            f"・{SHORT[sid]}: N={m.get('N', 0)} WR={wr} PF={pf} "
            f"sum={float(m.get('sum_bp') or 0):+.1f}bp [{flag}]"
        )

    lines.append("")
    lines.append("【B】コンフルエンス（同方向・ΔEV）")
    for win in (5, 30):
        block = bundle.module_b.get(f"window_{win}s") or {}
        lines.append(f"±{win}s pairs={block.get('n_pairs', 0)}")
        by = block.get("by_pair") or {}
        top = sorted(
            by.items(),
            key=lambda kv: float((kv[1] or {}).get("delta_ev_bp") or -1e9),
            reverse=True,
        )[:3]
        if not top:
            lines.append("・データ不足")
        for k, m in top:
            flag = "⚠N不足" if m.get("flag_low_n") else "OK"
            lines.append(
                f"・{k}: N={m.get('N', 0)} ΔEV={float(m.get('delta_ev_bp') or 0):+.2f}bp "
                f"WR={m.get('WR')} PF={m.get('PF')} [{flag}]"
            )

    lines.append("")
    lines.append("【C】コンフリクト（逆方向・勝者）")
    for win in (5, 30):
        block = bundle.module_c.get(f"window_{win}s") or {}
        lines.append(f"±{win}s pairs={block.get('n_pairs', 0)}")
        by = block.get("by_pair") or {}
        top = sorted(
            by.items(),
            key=lambda kv: float((kv[1] or {}).get("veto_loser_delta_bp") or -1e9),
            reverse=True,
        )[:3]
        if not top:
            lines.append("・データ不足")
        for k, m in top:
            flag = "⚠N不足" if m.get("flag_low_n") else "OK"
            lines.append(
                f"・{k}: winner={m.get('winner')} vetoΔ={float(m.get('veto_loser_delta_bp') or 0):+.1f}bp "
                f"pairs={m.get('n_pairs')} [{flag}]"
            )

    lines.append("")
    lines.append("【D】デュアルレーン結合CF（上位ルール）")
    top = (bundle.module_d or {}).get("top_rule") or {}
    if top:
        lines.append(
            f"・TOP: {top.get('rule')} estΔ={float(top.get('est_delta_bp') or 0):+.1f}bp "
            f"{'(⚠N不足)' if top.get('flag_low_n') else '(N OK)'}"
        )
        for row in ((bundle.module_d or {}).get("ranked") or [])[:3]:
            lines.append(
                f"  - {row.get('rule')}: Δ={float(row.get('est_delta_bp') or 0):+.1f}bp "
                f"skew/pause={row.get('skew_bp', row.get('pause_s', '-'))}"
            )
    else:
        lines.append("・データ不足")

    lines.append("")
    lines.append("※本番LIVE webhookへは送信しません（Research専用）")
    return "\n".join(lines)


def run_analysis() -> ReportBundle:
    assert AUTO_APPLY_LIVE is False
    tf = load_tf_events()
    mm = load_mm_events()
    pulses = load_lane_b_entry_pulses()
    # For confluence timing include pulses; for PnL modules filter by source
    all_events = tf + mm + pulses
    bundle = ReportBundle(
        generated_jst=_now_jst().isoformat(),
        AUTO_APPLY_LIVE=False,
        n_events={
            "tf": len(tf),
            "mm": len(mm),
            "lane_b_pulses": len(pulses),
            "total": len(all_events),
            **{sid: sum(1 for e in (tf + mm) if e.sid == sid) for sid in CORE_ALL},
        },
    )
    bundle.module_a = module_a_regime(tf + mm)
    bundle.module_b = module_b_confluence(all_events)
    bundle.module_c = module_c_conflict(all_events)
    bundle.module_d = module_d_counterfactual(tf + mm)
    bundle.japanese_summary = build_japanese_summary(bundle)
    return bundle


def write_reports(bundle: ReportBundle) -> Tuple[Path, Path]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    md_path = OUT_DIR / "latest_report.md"
    js_path = OUT_DIR / "latest_report.json"

    def _ser(obj: Any) -> Any:
        if isinstance(obj, TradeEvent):
            return asdict(obj)
        if isinstance(obj, dict):
            return {k: _ser(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_ser(x) for x in obj]
        if isinstance(obj, tuple):
            return [_ser(x) for x in obj]
        return obj

    payload = {
        "generated_jst": bundle.generated_jst,
        "AUTO_APPLY_LIVE": False,
        "WIRE": "NO",
        "LIVE": "OFF",
        "min_n": bundle.min_n,
        "n_events": bundle.n_events,
        "module_a": _ser(bundle.module_a),
        "module_b": _ser(bundle.module_b),
        "module_c": _ser(bundle.module_c),
        "module_d": _ser(bundle.module_d),
        "japanese_summary": bundle.japanese_summary,
    }
    # Strip nested TradeEvent leftovers from pair dumps if any
    js_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    md = [
        f"# Signal Interaction Lab Report",
        f"",
        f"- Generated: `{bundle.generated_jst}`",
        f"- AUTO_APPLY_LIVE: `{bundle.AUTO_APPLY_LIVE}` (hard-locked)",
        f"- min_N evidence threshold: `{bundle.min_n}`",
        f"- Events: `{json.dumps(bundle.n_events)}`",
        f"",
        f"## Japanese Summary",
        f"",
        f"```",
        bundle.japanese_summary,
        f"```",
        f"",
        f"## Module A — Regime Sensitivity",
        f"",
        f"See `latest_report.json` → `module_a`.",
        f"",
        f"## Module B — Confluence",
        f"",
        f"See `latest_report.json` → `module_b`.",
        f"",
        f"## Module C — Conflict",
        f"",
        f"See `latest_report.json` → `module_c`.",
        f"",
        f"## Module D — Dual-Lane Coupling CF",
        f"",
        f"See `latest_report.json` → `module_d`.",
        f"",
    ]
    md_path.write_text("\n".join(md) + "\n", encoding="utf-8")
    return md_path, js_path


def resolve_research_webhook() -> Optional[str]:
    """Research/Shadow channel ONLY — never LIVE webhook."""
    for key in (
        "AGY_RESEARCH_DISCORD_WEBHOOK",
        "RUNTIME100_DISCORD_WEBHOOK",
        "DISCORD_OBSERVATION_WEBHOOK_URL",
    ):
        v = os.environ.get(key, "").strip()
        if v:
            # Safety: refuse if equals LIVE webhook
            live = (
                os.environ.get("DISCORD_LIVE_WEBHOOK_URL")
                or os.environ.get("DISCORD_TF2B_WOBI3_LIVE_WEBHOOK_URL")
                or ""
            ).strip()
            if live and v == live:
                raise RuntimeError("Refusing to post research to LIVE webhook")
            return v
    if WEBHOOK_CFG.exists():
        try:
            cfg = json.loads(WEBHOOK_CFG.read_text(encoding="utf-8"))
            for k in ("hourly_rd_digest_webhook", "cursor_research_webhook", "default_research_webhook"):
                url = str(cfg.get(k) or "").strip()
                if url:
                    live = (
                        os.environ.get("DISCORD_LIVE_WEBHOOK_URL")
                        or os.environ.get("DISCORD_TF2B_WOBI3_LIVE_WEBHOOK_URL")
                        or ""
                    ).strip()
                    if live and url == live:
                        raise RuntimeError("Refusing to post research to LIVE webhook")
                    return url
        except RuntimeError:
            raise
        except Exception:
            pass
    return None


def post_research_discord(text: str) -> Tuple[bool, str]:
    url = resolve_research_webhook()
    if not url:
        return False, "research_webhook_unresolved"
    # Final guard
    live = (
        os.environ.get("DISCORD_LIVE_WEBHOOK_URL")
        or os.environ.get("DISCORD_TF2B_WOBI3_LIVE_WEBHOOK_URL")
        or ""
    ).strip()
    if live and url == live:
        return False, "blocked_live_webhook"
    payload = json.dumps({"content": text[:DISCORD_CONTENT_MAX]}, ensure_ascii=False).encode(
        "utf-8"
    )
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Agy-SignalInteractionLab/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= int(resp.status) < 300, f"http_{resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTPError:{exc.code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}:{exc}"


def main(argv: Optional[List[str]] = None) -> int:
    _load_dotenv()
    ap = argparse.ArgumentParser(description="4-signal interaction lab (read-only)")
    ap.add_argument("--post-research-discord", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="Skip Discord even if --post")
    args = ap.parse_args(argv)

    print(
        f"[signal_lab] start AUTO_APPLY_LIVE={AUTO_APPLY_LIVE} WIRE={WIRE} LIVE={LIVE}",
        flush=True,
    )
    bundle = run_analysis()
    md, js = write_reports(bundle)
    print(bundle.japanese_summary, flush=True)
    print(f"[signal_lab] wrote {md} / {js}", flush=True)

    if args.post_research_discord and not args.dry_run:
        ok, detail = post_research_discord(bundle.japanese_summary)
        print(f"[signal_lab] discord_research ok={ok} detail={detail}", flush=True)
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
