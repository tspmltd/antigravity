#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/prot_normal_paired.py — Paired PROT vs Normal + honest scorecards.

Only complete pairs (BASE + BASE_PROT) are included. Incomplete / MLB-only
rows are excluded from the defence delta. CH_* clones must be filtered out
before calling paired/sum aggregations. LIVE never applied.
"""
from __future__ import annotations

import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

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


def _name_of(row: Mapping[str, Any]) -> str:
    return str(row.get("name") or row.get("strategy") or row.get("strategy_id") or "")


def _trades_of(row: Mapping[str, Any]) -> int:
    try:
        return int(row.get("trades") or row.get("n") or 0)
    except (TypeError, ValueError):
        return 0


def _pnl_bp_of(row: Mapping[str, Any]) -> float:
    for k in ("pnl_bp", "total_pnl_bp", "net_bp", "ret_bp_sum", "sum_ret_bp"):
        if k in row and row.get(k) is not None:
            try:
                return float(row[k])
            except (TypeError, ValueError):
                continue
    return 0.0


def _wins_of(row: Mapping[str, Any]) -> float:
    if "wins" in row and row.get("wins") is not None:
        try:
            return float(row["wins"])
        except (TypeError, ValueError):
            pass
    wr = row.get("win_rate")
    tr = _trades_of(row)
    if wr is None or tr <= 0:
        return 0.0
    try:
        w = float(wr)
    except (TypeError, ValueError):
        return 0.0
    # win_rate may be percent (0-100) or fraction (0-1)
    if w > 1.0:
        return tr * (w / 100.0)
    return tr * w


def is_challenger_clone_name(name: str) -> bool:
    return str(name or "").startswith("CH_")


def is_prot_core_name(name: str) -> bool:
    """True for BASE_PROT (not MLB overlays)."""
    n = str(name or "")
    if n.endswith("_PROT_MLB"):
        return False
    return n.endswith("_PROT")


def normal_base_of_prot(prot_name: str) -> Optional[str]:
    if not is_prot_core_name(prot_name):
        return None
    return prot_name[: -len("_PROT")]


def median_bp(rets: Sequence[float]) -> float:
    if not rets:
        return 0.0
    return float(statistics.median(rets))


def leave_top_k_net_bp(rets: Sequence[float], k: int = 3) -> float:
    """Sum after dropping the k largest (best) trades — outlier-robust Net."""
    if not rets:
        return 0.0
    if k <= 0 or len(rets) <= k:
        return float(sum(rets))
    ordered = sorted((float(x) for x in rets), reverse=True)
    return float(sum(ordered[k:]))


def profit_factor(rets: Sequence[float]) -> float:
    wins = sum(float(x) for x in rets if float(x) > 0)
    losses = sum(-float(x) for x in rets if float(x) < 0)
    if losses <= 1e-12:
        return 99.0 if wins > 0 else 0.0
    return float(wins / losses)


def max_drawdown_bp(rets: Sequence[float]) -> float:
    peak = 0.0
    equity = 0.0
    max_dd = 0.0
    for r in rets:
        equity += float(r)
        if equity > peak:
            peak = equity
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
    return float(max_dd)


def scorecard_from_rets(
    strategy: str,
    rets: Sequence[float],
    *,
    category: str = "",
) -> Dict[str, Any]:
    vals = [float(x) for x in rets]
    n = len(vals)
    wins = sum(1 for x in vals if x > 0)
    sum_bp = float(sum(vals))
    return {
        "name": strategy,
        "strategy": strategy,
        "category": category,
        "trades": n,
        "n": n,
        "wins": wins,
        "win_rate": (100.0 * wins / n) if n else 0.0,
        "pnl_bp": round(sum_bp, 4),
        "sum_ret_bp": round(sum_bp, 4),
        "median_bp": round(median_bp(vals), 4),
        "leave_top3_net_bp": round(leave_top_k_net_bp(vals, 3), 4),
        "pf": round(profit_factor(vals), 4),
        "max_dd_bp": round(max_drawdown_bp(vals), 4),
        "max_drawdown_bp": round(max_drawdown_bp(vals), 4),
    }


def fill_identity_key(row: Mapping[str, Any]) -> Tuple[Any, ...]:
    """Identity for clone-dedup (excludes strategy name)."""
    return (
        row.get("entry_time"),
        row.get("exit_time") or row.get("time"),
        row.get("side"),
        row.get("entry_px"),
        row.get("exit_px"),
        round(float(row.get("ret_bp") or 0.0), 4),
    )


def filter_representative_rows(
    rows: Sequence[Mapping[str, Any]],
) -> List[Mapping[str, Any]]:
    """Drop CH_* clone rows from aggregate inputs."""
    return [r for r in rows if not is_challenger_clone_name(_name_of(r))]


def extract_complete_pairs(
    rows: Sequence[Mapping[str, Any]],
) -> List[Tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """Return list of (normal_row, prot_row) for complete pairs only."""
    by_name: Dict[str, Mapping[str, Any]] = {}
    for r in filter_representative_rows(rows):
        n = _name_of(r)
        if n:
            by_name[n] = r
    pairs: List[Tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    for n, row in by_name.items():
        if not is_prot_core_name(n):
            continue
        base = normal_base_of_prot(n)
        if not base or base not in by_name:
            continue
        pairs.append((by_name[base], row))
    pairs.sort(key=lambda x: _name_of(x[1]))
    return pairs


def compute_paired_prot_normal(
    rows: Sequence[Mapping[str, Any]],
    *,
    active_n: Optional[int] = None,
    pruned_n: Optional[int] = None,
) -> Dict[str, Any]:
    """Paired-only PROT vs Normal defence delta (complete pairs only).

    CH_* clones are excluded. Unpaired / MLB-only rows never enter the delta.
    """
    pairs = extract_complete_pairs(rows)
    paired_n = len(pairs)

    prot_trades = sum(_trades_of(p) for _, p in pairs)
    norm_trades = sum(_trades_of(n) for n, _ in pairs)
    prot_pnl = sum(_pnl_bp_of(p) for _, p in pairs)
    norm_pnl = sum(_pnl_bp_of(n) for n, _ in pairs)
    prot_wins = sum(_wins_of(p) for _, p in pairs)
    norm_wins = sum(_wins_of(n) for n, _ in pairs)
    prot_wr = (100.0 * prot_wins / prot_trades) if prot_trades > 0 else 0.0
    norm_wr = (100.0 * norm_wins / norm_trades) if norm_trades > 0 else 0.0
    defence_delta = prot_pnl - norm_pnl
    avg_prot = (prot_pnl / paired_n) if paired_n else 0.0
    avg_norm = (norm_pnl / paired_n) if paired_n else 0.0

    # Median-of-pair medians when available (honest secondary)
    prot_meds = [
        float(p.get("median_bp"))
        for _, p in pairs
        if p.get("median_bp") is not None
    ]
    norm_meds = [
        float(n.get("median_bp"))
        for n, _ in pairs
        if n.get("median_bp") is not None
    ]
    paired_median_delta = (
        (statistics.mean(prot_meds) - statistics.mean(norm_meds))
        if prot_meds and norm_meds
        else None
    )

    rep_rows = filter_representative_rows(rows)
    total_rows = len(rep_rows)
    act = int(active_n) if active_n is not None else total_rows
    prn = int(pruned_n) if pruned_n is not None else 0

    med_line = ""
    if paired_median_delta is not None:
        med_line = (
            f"- **Paired medianΔ (mean of strategy median_bp):** "
            f"**{paired_median_delta:+.2f} bp**"
        )

    summary_lines = [
        f"- **Paired N={paired_n}** (complete BASE↔BASE_PROT only; CH/unpaired/MLB excluded)",
        (
            f"- **急落回避付き (PROT paired {paired_n}種):** "
            f"Trades={prot_trades} | WR={prot_wr:.1f}% | Total PnL=**{prot_pnl:+.2f} bp** "
            f"| Avg=**{avg_prot:+.2f} bp**"
        ),
        (
            f"- **通常版 (Normal paired {paired_n}種):** "
            f"Trades={norm_trades} | WR={norm_wr:.1f}% | Total PnL=**{norm_pnl:+.2f} bp** "
            f"| Avg=**{avg_norm:+.2f} bp**"
        ),
        f"- **防衛差分 (Paired PROT合計 − Paired Normal合計):** **{defence_delta:+.2f} bp**",
    ]
    if med_line:
        summary_lines.append(med_line)

    discord_value = (
        f"• **Paired N={paired_n}** (complete BASE↔BASE_PROT only; CH excluded)\n"
        f"• 🛡️ **PROT paired {paired_n}種:** {prot_trades}戦 / **{prot_pnl:+.2f} bp** "
        f"(勝率 {prot_wr:.1f}% / Avg {avg_prot:+.2f} bp)\n"
        f"• ⚪ **Normal paired {paired_n}種:** {norm_trades}戦 / **{norm_pnl:+.2f} bp** "
        f"(勝率 {norm_wr:.1f}% / Avg {avg_norm:+.2f} bp)\n"
        f"• ⚡ **防衛差分 (Paired PROT−Normal):** **{defence_delta:+.2f} bp**"
    )
    if paired_median_delta is not None:
        discord_value += f"\n• 📐 **Paired medianΔ:** **{paired_median_delta:+.2f} bp**"

    footer = (
        f"Unified DRYRUN Platform "
        f"(Active={act} Pruned={prn} Paired={paired_n} Representative)"
    )
    total_line = (
        f"**Total Strategies:** {total_rows} "
        f"(Active={act} / Pruned={prn} / Paired PROT↔Normal={paired_n})  "
    )

    return {
        "paired_n": paired_n,
        "pair_names": [_name_of(p) for _, p in pairs],
        "prot_trades": prot_trades,
        "norm_trades": norm_trades,
        "prot_pnl_bp": round(prot_pnl, 4),
        "norm_pnl_bp": round(norm_pnl, 4),
        "prot_wr_pct": round(prot_wr, 4),
        "norm_wr_pct": round(norm_wr, 4),
        "avg_prot_bp": round(avg_prot, 4),
        "avg_norm_bp": round(avg_norm, 4),
        "defence_delta_bp": round(defence_delta, 4),
        "paired_median_delta_bp": (
            round(paired_median_delta, 4) if paired_median_delta is not None else None
        ),
        "active_n": act,
        "pruned_n": prn,
        "summary_md_lines": summary_lines,
        "discord_value": discord_value,
        "footer": footer,
        "total_strategies_line": total_line,
        "LIVE": LIVE,
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
    }
