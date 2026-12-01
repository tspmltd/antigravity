#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TF DRYRUN hourly reporter & Discord notifier.

Reads tf_dryrun_ledger.jsonl and heartbeat.json.
Summarizes performance (Total and Last 1 Hour) for all TF strategies,
with special focus on TF_BREAKOUT_FLOW_900, plus Model1/Model2
3-strategy portfolio realtime block (OH + BO_EV + TAKER).

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[3]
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
)

JST = timezone(timedelta(hours=9))
DEFAULT_OUT_DIR = ROOT / "data" / "mm_research" / "tf_dryrun"
DEFAULT_LEDGER = DEFAULT_OUT_DIR / "tf_dryrun_ledger.jsonl"
DEFAULT_HEARTBEAT = DEFAULT_OUT_DIR / "heartbeat.json"
PORTFOLIO_RT_JSON = DEFAULT_OUT_DIR / "portfolio_3strat_realtime.json"
WEBHOOK_CONFIG = ROOT / "data" / "config" / "discord_webhooks.json"
DISCORD_CONTENT_MAX = 1950


def get_webhook_url() -> Optional[str]:
    if not WEBHOOK_CONFIG.exists():
        return None
    try:
        cfg = json.loads(WEBHOOK_CONFIG.read_text(encoding="utf-8"))
        return cfg.get("unified_dryrun_webhook") or cfg.get("default_research_webhook")
    except Exception:
        return None


def send_discord(content: str, webhook_url: Optional[str] = None) -> bool:
    url = webhook_url or get_webhook_url()
    if not url:
        return False
    payload = json.dumps({"content": content[:DISCORD_CONTENT_MAX]}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "Agy-TfDryrunReporter/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        print(f"[report_tf_dryrun] Discord send error: {exc}", file=sys.stderr)
        return False


def load_trades(ledger_path: Path) -> List[Dict[str, Any]]:
    if not ledger_path.exists():
        return []
    trades = []
    with ledger_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                trades.append(json.loads(line))
            except Exception:
                continue
    return trades


def _leave_top3_net(pnls: Sequence[float]) -> float:
    if not pnls:
        return 0.0
    arr = sorted((float(x) for x in pnls), reverse=True)
    if len(arr) <= 3:
        return 0.0
    return float(sum(arr[3:]))


def _median(pnls: Sequence[float]) -> float:
    if not pnls:
        return 0.0
    s = sorted(float(x) for x in pnls)
    n = len(s)
    mid = n // 2
    if n % 2:
        return float(s[mid])
    return float((s[mid - 1] + s[mid]) / 2.0)


def _pf_str(pf: Optional[float]) -> str:
    if pf is None:
        return "NA"
    if isinstance(pf, float) and (math.isinf(pf) or math.isnan(pf)):
        return "inf" if math.isinf(pf) else "NA"
    return f"{pf:.3f}"


def _fmt_model_line(tag: str, res: Any, *, median_bp: float, leave_top3: float) -> str:
    return (
        f"• {tag}: N={res.trades_n} Skip={res.skipped_dup_n} Netted={res.netted_n} "
        f"Net={res.total_net_bp:+.1f}bp med={median_bp:+.1f} "
        f"L3={leave_top3:+.1f} WR={res.winrate_pct:.1f}% "
        f"PF={_pf_str(res.pf)} MaxDD={res.max_dd_bp:+.1f} "
        f"Calmar={_pf_str(res.calmar)}"
    )


def compute_portfolio_realtime(
    ledger_path: Path,
    *,
    now_ts: float,
) -> Dict[str, Any]:
    """Causal Model1/Model2 snapshot from TF ledger (3 winning strats only)."""
    from scripts.research.backtest_3strategies_portfolio import (
        ALL_STRATS,
        load_trades as load_port_trades,
        sim_model1,
        sim_model2,
    )

    all_t = load_port_trades(ledger_path)
    one_h = [t for t in all_t if t.exit_ts >= (now_ts - 3600.0)]
    by_n = {s: sum(1 for t in all_t if t.strategy_id == s) for s in ALL_STRATS}

    def _pack(window: str, trades: list) -> Dict[str, Any]:
        if not trades:
            empty = {
                "window": window,
                "n_raw": 0,
                "Model1": None,
                "Model2": None,
                "status": "INSUFFICIENT_DATA",
            }
            return empty
        m1 = sim_model1(trades)
        m2 = sim_model2(trades)
        # Reconstruct accepted pnl series for median / leave-top3 (Model1=all; Model2=accepted)
        pnls_m1 = [t.pnl_bp for t in sorted(trades, key=lambda x: (x.entry_ts, x.exit_ts, x.strategy_id))]
        # Model2 accepted pnls: re-derive via sim totals consistency — use causal walk
        from scripts.research.backtest_3strategies_portfolio import (
            TREND_STRATS,
            _open_trend_same_dir,
            NETTING_SAVE_BP,
            STRAT_OVERHEAT,
        )

        ordered = sorted(trades, key=lambda x: (x.entry_ts, x.exit_ts, x.strategy_id))
        open_pos = []
        pnls_m2: List[float] = []
        netting_credit = 0.0
        for t in ordered:
            open_pos = [p for p in open_pos if p.exit_ts > t.entry_ts]
            if t.strategy_id in TREND_STRATS and _open_trend_same_dir([(p, 1.0) for p in open_pos], t):
                continue
            if t.strategy_id == STRAT_OVERHEAT:
                for p in open_pos:
                    if p.strategy_id in TREND_STRATS and p.sign != t.sign:
                        if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                            netting_credit += NETTING_SAVE_BP
            elif t.strategy_id in TREND_STRATS:
                for p in open_pos:
                    if p.strategy_id == STRAT_OVERHEAT and p.sign != t.sign:
                        if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                            netting_credit += NETTING_SAVE_BP
            open_pos.append(t)
            pnls_m2.append(t.pnl_bp)
        if netting_credit > 0 and pnls_m2:
            pnls_m2 = list(pnls_m2)
            pnls_m2[-1] = pnls_m2[-1] + netting_credit

        def _row(res: Any, pnls: Sequence[float]) -> Dict[str, Any]:
            return {
                "Trades_N": res.trades_n,
                "Skipped_Dup_N": res.skipped_dup_n,
                "Netted_N": res.netted_n,
                "Total_Net_bp": res.total_net_bp,
                "Median_bp": round(_median(pnls), 6),
                "Leave_top3_net_bp": round(_leave_top3_net(pnls), 6),
                "WinRate_pct": res.winrate_pct,
                "Profit_Factor": res.pf,
                "Max_DD_bp": res.max_dd_bp,
                "Calmar_Ratio": res.calmar,
                "Sharpe_Trade": res.sharpe_trade,
            }

        return {
            "window": window,
            "n_raw": len(trades),
            "Model1": _row(m1, pnls_m1),
            "Model2": _row(m2, pnls_m2),
            "status": "OK",
            "_res": {"m1": m1, "m2": m2, "pnls_m1": pnls_m1, "pnls_m2": pnls_m2},
        }

    snap = {
        "ts_jst": datetime.fromtimestamp(now_ts, JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "strategies": list(ALL_STRATS),
        "trades_by_strategy": by_n,
        "adopted_models": ["Model1_PARALLEL_1x", "Model2_CAP_NETTING_1x"],
        "ALL": _pack("ALL", all_t),
        "LAST_1H": _pack("LAST_1H", one_h),
        "source": str(ledger_path),
    }
    return snap


def format_portfolio_block(snap: Dict[str, Any]) -> List[str]:
    lines = [
        "**【3戦略統合ポートフォリオリアルタイム実績】**",
        "採用: Model1=並列1.0x / Model2=順張り重複キャップ+内部ネッティング",
        f"構成: OH={snap['trades_by_strategy'].get('TF_OVERHEAT_STALL_900', 0)} "
        f"BO_EV={snap['trades_by_strategy'].get('TF_BREAKOUT_FLOW_EV_900', 0)} "
        f"TAKER={snap['trades_by_strategy'].get('TF_TAKER_TREND_VR20_IMB85_120', 0)}",
    ]
    for key, label in (("ALL", "累計"), ("LAST_1H", "直近1h")):
        block = snap.get(key) or {}
        if block.get("status") != "OK" or not block.get("_res"):
            lines.append(f"• {label}: INSUFFICIENT_DATA N=0")
            continue
        r = block["_res"]
        lines.append(
            _fmt_model_line(
                f"M1{label}",
                r["m1"],
                median_bp=_median(r["pnls_m1"]),
                leave_top3=_leave_top3_net(r["pnls_m1"]),
            )
        )
        lines.append(
            _fmt_model_line(
                f"M2{label}",
                r["m2"],
                median_bp=_median(r["pnls_m2"]),
                leave_top3=_leave_top3_net(r["pnls_m2"]),
            )
        )
    return lines


def save_portfolio_snapshot(snap: Dict[str, Any], path: Path = PORTFOLIO_RT_JSON) -> None:
    out = dict(snap)
    # strip non-JSON helpers
    for w in ("ALL", "LAST_1H"):
        if isinstance(out.get(w), dict):
            out[w] = {k: v for k, v in out[w].items() if k != "_res"}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def generate_report(
    ledger_path: Path = DEFAULT_LEDGER,
    heartbeat_path: Path = DEFAULT_HEARTBEAT,
    now: Optional[datetime] = None,
    *,
    save_snapshot: bool = True,
) -> str:
    now_jst = now or datetime.now(JST)
    now_ts = now_jst.timestamp()
    one_hour_ago_ts = now_ts - 3600.0

    hb = {}
    if heartbeat_path.exists():
        try:
            hb = json.loads(heartbeat_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    trades = load_trades(ledger_path)

    # Strategy stats
    from scripts.research.tf_dryrun.strategies import TF_STRATEGIES

    specs = {s.strategy_id: s for s in TF_STRATEGIES}

    by_strat: Dict[str, Dict[str, Any]] = {}
    for sid in specs:
        by_strat[sid] = {
            "all_trades": [],
            "last_1h_trades": [],
        }

    for tr in trades:
        sid = tr.get("strategy_id")
        if sid in by_strat:
            by_strat[sid]["all_trades"].append(tr)
            exit_ts = tr.get("exit_ts", 0.0)
            if exit_ts >= one_hour_ago_ts:
                by_strat[sid]["last_1h_trades"].append(tr)

    # Portfolio Model1/Model2 realtime (adopted)
    port_snap = compute_portfolio_realtime(ledger_path, now_ts=now_ts)
    if save_snapshot:
        try:
            save_portfolio_snapshot(port_snap)
        except Exception as exc:
            print(f"[report_tf_dryrun] portfolio snapshot save error: {exc}", file=sys.stderr)

    lines = [
        f"📊 **[TF DRYRUN 1時間毎レポート]** ({now_jst.strftime('%Y-%m-%d %H:%M:%S JST')})",
        f"• Status: WIRE={WIRE} LIVE={LIVE} Cycles={hb.get('cycles', 'N/A')} RSS={hb.get('peak_rss_mb', 0):.1f}MB",
        f"• Total Trades in Ledger: {len(trades)}",
        "",
    ]
    lines.extend(format_portfolio_block(port_snap))
    lines.append("")
    lines.append("**【ブレイクアウト A/B 比較（固定900s vs 2段階EV制御）】**")

    def calc_metrics(tr_list: List[Dict[str, Any]]) -> Dict[str, Any]:
        n = len(tr_list)
        if n == 0:
            return {"n": 0, "pnl": 0.0, "wr": 0.0, "mean_hold": 0.0, "sl_n": 0, "hz_n": 0, "stag_n": 0, "surge_n": 0, "ev_bp": 0.0}
        pnl_sum = sum(float(t.get("pnl_bp", 0.0)) for t in tr_list)
        wins = sum(1 for t in tr_list if float(t.get("pnl_bp", 0.0)) > 0)
        holds = [float(t.get("hold_s", 0.0)) for t in tr_list]
        sl_n = sum(1 for t in tr_list if "SL" in str(t.get("exit_kind", "")))
        hz_n = sum(1 for t in tr_list if "HORIZON" in str(t.get("exit_kind", "")))
        stag_n = sum(1 for t in tr_list if "EV_STAGNATION" in str(t.get("exit_kind", "")))
        surge_n = sum(1 for t in tr_list if "EV_SURGE" in str(t.get("exit_kind", "")))
        return {
            "n": n,
            "pnl": pnl_sum,
            "wr": (wins / n) * 100.0,
            "mean_hold": sum(holds) / n if holds else 0.0,
            "sl_n": sl_n,
            "hz_n": hz_n,
            "stag_n": stag_n,
            "surge_n": surge_n,
            "ev_bp": pnl_sum / n,
        }

    # 1. Baseline: TF_BREAKOUT_FLOW_900
    b_stats = by_strat.get("TF_BREAKOUT_FLOW_900", {})
    b_1h = calc_metrics(b_stats.get("last_1h_trades", []))
    b_all = calc_metrics(b_stats.get("all_trades", []))
    lines.append("• **① TF_BREAKOUT_FLOW_900** (ベースライン: 固定900s / -90bp SL)")
    lines.append(f"  - 直近1h: N={b_1h['n']} | PnL={b_1h['pnl']:+.2f}bp | WR={b_1h['wr']:.1f}% | SL={b_1h['sl_n']} | HZ={b_1h['hz_n']}")
    lines.append(f"  - 累計:   N={b_all['n']} | PnL={b_all['pnl']:+.2f}bp | WR={b_all['wr']:.1f}% | EV={b_all['ev_bp']:+.2f}bp/t | 平均保有={b_all['mean_hold']:.1f}s")

    # 2. EV-managed: TF_BREAKOUT_FLOW_EV_900
    ev_stats = by_strat.get("TF_BREAKOUT_FLOW_EV_900", {})
    ev_1h = calc_metrics(ev_stats.get("last_1h_trades", []))
    ev_all = calc_metrics(ev_stats.get("all_trades", []))
    lines.append("• **② TF_BREAKOUT_FLOW_EV_900** (EV制御: 停滞時受動LIMIT / 急悪化時クロスLIMIT)")
    lines.append(f"  - 直近1h: N={ev_1h['n']} | PnL={ev_1h['pnl']:+.2f}bp | WR={ev_1h['wr']:.1f}% | 停滞LIMIT={ev_1h['stag_n']} | 急悪化={ev_1h['surge_n']} | SL={ev_1h['sl_n']}")
    lines.append(f"  - 累計:   N={ev_all['n']} | PnL={ev_all['pnl']:+.2f}bp | WR={ev_all['wr']:.1f}% | EV={ev_all['ev_bp']:+.2f}bp/t | 平均保有={ev_all['mean_hold']:.1f}s")

    lines.append("")
    lines.append("**【全戦略サマリー（直近1時間 / 累計）】**")
    lines.append("```text")
    lines.append(f"{'Strategy ID':<22} | {'1h N':>4} {'1h PnL':>8} | {'All N':>5} {'All PnL':>9} {'WR%':>5}")
    lines.append("-" * 60)
    for sid, data in by_strat.items():
        m1 = calc_metrics(data["last_1h_trades"])
        ma = calc_metrics(data["all_trades"])
        lines.append(
            f"{sid:<22} | {m1['n']:>4} {m1['pnl']:>+7.1f}b | {ma['n']:>5} {ma['pnl']:>+8.1f}b {ma['wr']:>4.0f}%"
        )
    lines.append("```")

    # code_tag split (施策前後が混ざらないように)
    def _tag_stats(tr_list: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        buckets: Dict[str, List[float]] = {}
        for t in tr_list:
            tag = str(t.get("code_tag") or "untagged")
            buckets.setdefault(tag, []).append(float(t.get("pnl_bp") or 0.0))
        out: Dict[str, Dict[str, Any]] = {}
        for tag, pnls in sorted(buckets.items()):
            n = len(pnls)
            if n == 0:
                out[tag] = {"N": 0, "WR": 0.0, "med": 0.0, "L3": 0.0, "PF": 0.0, "sum_bp": 0.0}
                continue
            wins = sum(1 for p in pnls if p > 0)
            ordered = sorted(pnls)
            mid = n // 2
            med = float(ordered[mid]) if n % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])
            l3 = float(sum(ordered[: min(3, n)]))
            gp = sum(p for p in pnls if p > 0)
            gl = abs(sum(p for p in pnls if p < 0))
            pf = (gp / gl) if gl > 1e-12 else (999.0 if gp > 0 else 0.0)
            out[tag] = {
                "N": n,
                "WR": wins / n,
                "med": med,
                "L3": l3,
                "PF": pf,
                "sum_bp": float(sum(pnls)),
            }
        return out

    last_1h_all = [t for t in trades if float(t.get("exit_ts") or 0.0) >= one_hour_ago_ts]
    tag_1h = _tag_stats(last_1h_all)
    tag_all = _tag_stats(trades)
    if tag_1h or tag_all:
        lines.append("")
        lines.append("**【code_tag 別（直近1h / 累計）】**")
        for tag in sorted(set(tag_1h) | set(tag_all)):
            a = tag_1h.get(tag) or {"N": 0, "WR": 0.0, "med": 0.0, "L3": 0.0, "PF": 0.0, "sum_bp": 0.0}
            b = tag_all.get(tag) or {"N": 0, "WR": 0.0, "med": 0.0, "L3": 0.0, "PF": 0.0, "sum_bp": 0.0}
            lines.append(
                f"• `{tag}` 1h N={a['N']} WR={a['WR']:.2f} med={a['med']:+.2f} "
                f"L3={a['L3']:+.1f} PF={a['PF']:.2f} sum={a['sum_bp']:+.1f} | "
                f"all N={b['N']} WR={b['WR']:.2f} med={b['med']:+.2f} "
                f"L3={b['L3']:+.1f} PF={b['PF']:.2f} sum={b['sum_bp']:+.1f}"
            )

    text = "\n".join(lines)
    # Prefer portfolio + A/B if Discord budget exceeded: keep head, trim strategy table rows
    if len(text) > DISCORD_CONTENT_MAX:
        marker = "**【全戦略サマリー（直近1時間 / 累計）】**"
        if marker in text:
            head, _, tail = text.partition(marker)
            budget = DISCORD_CONTENT_MAX - len(head) - len(marker) - 20
            trimmed_tail = tail[: max(0, budget)]
            if len(trimmed_tail) < len(tail):
                trimmed_tail = trimmed_tail.rstrip() + "\n…(truncated)"
            text = head + marker + trimmed_tail
    return text[:DISCORD_CONTENT_MAX]


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="TF DRYRUN Hourly Reporter")
    ap.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    ap.add_argument("--heartbeat", type=Path, default=DEFAULT_HEARTBEAT)
    ap.add_argument("--discord", action="store_true", help="Send report to Discord webhook")
    ap.add_argument("--print-only", action="store_true", help="Print report to stdout")
    args = ap.parse_args(argv)

    report_text = generate_report(ledger_path=args.ledger, heartbeat_path=args.heartbeat)
    print(report_text)

    if args.discord:
        ok = send_discord(report_text)
        print(f"[report_tf_dryrun] Discord send result: {ok}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
