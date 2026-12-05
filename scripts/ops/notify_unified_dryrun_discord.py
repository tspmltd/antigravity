#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Send Unified DRYRUN Leaderboard notification to Discord Webhook."""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Tuple

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

DEFAULT_WEBHOOK = "https://discord.com/api/webhooks/1486980493063749722/e4REYO2Fvy8PoVXvcBRrZEc7lTWDzCLwJovisjk5GJIvXUjUsGlvsrDjwMygwBYMFtI9"
LEADERBOARD_MD = AG / "data" / "mm_research" / "unified_dryrun" / "leaderboard.md"
LEDGER_FILE = AG / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
PID_FILE = AG / "data" / "unified_dryrun_platform.pid"
PRUNED_REGISTRY = AG / "data" / "strategies" / "pruned_registry.json"

JST = timezone(timedelta(hours=9))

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


def _pruned_count() -> int:
    if not PRUNED_REGISTRY.exists():
        return 0
    try:
        data = json.loads(PRUNED_REGISTRY.read_text(encoding="utf-8"))
        return sum(
            1
            for r in (data.get("pruned") or [])
            if str(r.get("status") or "") == "PRUNED"
        )
    except Exception:
        return 0


def parse_leaderboard_file() -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Parse leaderboard.md to structured rows."""
    if not LEADERBOARD_MD.exists():
        return {}, []

    meta: Dict[str, Any] = {}
    rows: List[Dict[str, Any]] = []

    with LEADERBOARD_MD.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if line.startswith("**Generated:**"):
                meta["generated"] = line.split("**Generated:**")[1].strip()
            elif line.startswith("**Uptime:**"):
                meta["uptime"] = line.split("**Uptime:**")[1].strip()
            elif line.startswith("**Total Strategies:**"):
                meta["total_strategies"] = line.split("**Total Strategies:**")[1].strip()
            elif line.startswith("| #"):
                # New: | Rank | Strategy | Category | N | median_bp | leave_top3 | PF | MaxDD | Sum | WR | Pos |
                # Legacy: | Rank | Strategy | Category | Trades | WinRate | Total PnL | ... |
                parts = [p.strip() for p in line.split("|")[1:-1]]
                if len(parts) < 8:
                    continue
                rank_str = parts[0].replace("#", "")
                strat_name = parts[1].replace("*", "")
                if strat_name.startswith("CH_"):
                    continue  # never score clone rows
                category = parts[2]
                try:
                    # Detect new honest format via header-independent heuristics:
                    # col4 = N (int), col5 = median (signed float, not percent)
                    trades = int(parts[3].replace("*", ""))
                    looks_new = (
                        len(parts) >= 11
                        and "%" not in parts[4]
                        and "円" not in "".join(parts[5:8])
                    )
                    if looks_new:
                        median_bp = float(parts[4].replace("*", "").replace("+", "") or 0)
                        leave_top3 = float(parts[5].replace("*", "").replace("+", "") or 0)
                        pf = float(parts[6] or 0)
                        max_dd = float(parts[7] or 0)
                        pnl_bp = float(parts[8].replace("*", "").replace("+", "") or 0)
                        win_rate = float(parts[9].replace("%", "") or 0)
                        current_pos = parts[10].replace("`", "")
                        rows.append({
                            "rank": int(rank_str),
                            "name": strat_name,
                            "category": category,
                            "trades": trades,
                            "n": trades,
                            "median_bp": median_bp,
                            "leave_top3_net_bp": leave_top3,
                            "pf": pf,
                            "win_rate": win_rate,
                            "pnl_bp": pnl_bp,
                            "pnl_jpy": 0.0,
                            "avg_ev": median_bp,
                            "avg_hold": "-",
                            "max_dd": max_dd,
                            "max_dd_bp": max_dd,
                            "current_pos": current_pos,
                        })
                    else:
                        win_rate_str = parts[4].replace("%", "")
                        win_rate = float(win_rate_str) if win_rate_str else 0.0
                        pnl_bp_str = parts[5].replace("*", "").replace("+", "")
                        pnl_bp = float(pnl_bp_str) if pnl_bp_str else 0.0
                        pnl_jpy_str = parts[6].replace("円", "").replace("+", "")
                        pnl_jpy = float(pnl_jpy_str) if pnl_jpy_str else 0.0
                        avg_ev = float(parts[7].replace("+", "")) if parts[7] else 0.0
                        avg_hold = parts[8]
                        max_dd = float(parts[9]) if parts[9] else 0.0
                        current_pos = parts[10].replace("`", "")
                        rows.append({
                            "rank": int(rank_str),
                            "name": strat_name,
                            "category": category,
                            "trades": trades,
                            "win_rate": win_rate,
                            "pnl_bp": pnl_bp,
                            "pnl_jpy": pnl_jpy,
                            "avg_ev": avg_ev,
                            "avg_hold": avg_hold,
                            "max_dd": max_dd,
                            "current_pos": current_pos,
                        })
                except (TypeError, ValueError):
                    continue

    return meta, rows


def build_discord_payload(meta: Dict[str, Any], rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    # Representative rows only (CH already filtered in parser)
    total_trades = sum(r["trades"] for r in rows)
    total_wins = sum(int(round(r["trades"] * r["win_rate"] / 100.0)) for r in rows)
    overall_wr = (100.0 * total_wins / total_trades) if total_trades > 0 else 0.0
    total_pnl_bp = sum(r["pnl_bp"] for r in rows)

    # Check daemon PID status
    daemon_status = "🟢 稼働中"
    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text().strip())
            os.kill(pid, 0)
        except Exception:
            daemon_status = "🔴 停止中"
    else:
        daemon_status = "⚪ 未起動"

    embed_color = 0x2ecc71 if total_pnl_bp >= 0 else 0xe74c3c

    now_jst = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")
    uptime_str = meta.get("uptime", "計測中")

    from scripts.research.prot_normal_paired import compute_paired_prot_normal

    pruned_n = _pruned_count()
    active_n = len(rows)
    paired = compute_paired_prot_normal(rows, active_n=active_n, pruned_n=pruned_n)
    prot_summary = paired["discord_value"]

    # TOP 3 by median / leave_top3 (rows already ranked that way in new MD)
    top3_lines = []
    medals = ["🥇", "🥈", "🥉"]
    for i, r in enumerate(rows[:3]):
        med = medals[i] if i < len(medals) else f"#{i+1}"
        med_bp = float(r.get("median_bp", r.get("avg_ev", 0.0)) or 0.0)
        l3 = float(r.get("leave_top3_net_bp", 0.0) or 0.0)
        pf = float(r.get("pf", 0.0) or 0.0)
        top3_lines.append(
            f"{med} **{r['name']}**: med=**{med_bp:+.2f}** L3=**{l3:+.2f}** "
            f"PF={pf:.2f} N={r['trades']} sum={r['pnl_bp']:+.2f}"
        )
    top3_text = "\n".join(top3_lines) if top3_lines else "※取引履歴なし（待機中）"

    tbl_lines = ["Rank Strategy         N   med    L3    PF"]
    tbl_lines.append("-" * 47)
    for r in rows[:12]:
        strat_short = (r["name"][:16]).ljust(16)
        med_bp = float(r.get("median_bp", r.get("avg_ev", 0.0)) or 0.0)
        l3 = float(r.get("leave_top3_net_bp", 0.0) or 0.0)
        pf = float(r.get("pf", 0.0) or 0.0)
        tr_str = str(r["trades"]).rjust(3)
        med_str = f"{med_bp:+.1f}".rjust(6)
        l3_str = f"{l3:+.1f}".rjust(6)
        pf_str = f"{pf:.2f}".rjust(5)
        tbl_lines.append(
            f"#{r['rank']:02d}  {strat_short} {tr_str} {med_str} {l3_str} {pf_str}"
        )

    tbl_code = "```\n" + "\n".join(tbl_lines) + "\n```"

    embed = {
        "title": "📊 【1時間報】Unified DRYRUN リーダーボード (Representative)",
        "description": (
            f"精鋭 {len(rows)} 戦略 "
            f"(Active={active_n} / Pruned={pruned_n} / Paired={paired['paired_n']}) "
            f"· CH除外 · median/L3標準 · Paired PROTΔ only"
        ),
        "color": embed_color,
        "fields": [
            {
                "name": "📈 全体サマリー (representative, no CH clone sum)",
                "value": (
                    f"• **ステータス:** {daemon_status} (Uptime: {uptime_str})\n"
                    f"• **代表戦略トレード合計:** **{total_trades} 回** "
                    f"(勝率: **{overall_wr:.1f}%**)\n"
                    f"• **代表合計損益:** **{total_pnl_bp:+.2f} bp** "
                    f"(参考・戦略横断合算)\n"
                    f"• **Active/Pruned:** {active_n}/{pruned_n}\n"
                ),
                "inline": False,
            },
            {
                "name": "🛡️ PROT vs Normal (Complete Pairs Only)",
                "value": prot_summary,
                "inline": False,
            },
            {
                "name": "🏆 TOP 3 (median → leave_top3)",
                "value": top3_text,
                "inline": False,
            },
            {
                "name": "📋 ランキング (上位12)",
                "value": tbl_code,
                "inline": False,
            },
        ],
        "footer": {
            "text": f"{paired['footer']} • {now_jst}",
        },
    }

    return {
        "username": "Unified DRYRUN Hub",
        "avatar_url": "https://cdn-icons-png.flaticon.com/512/2620/2620606.png",
        "embeds": [embed],
    }


def send_discord_notification(webhook_url: str = DEFAULT_WEBHOOK) -> bool:
    meta, rows = parse_leaderboard_file()
    if not rows:
        print("WARN: No strategy rows found in leaderboard.md. Skipping Discord notification.")
        return False

    payload = build_discord_payload(meta, rows)
    data = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "AntigravityUnifiedDryrun/1.0"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status in (200, 204):
                print(f"SUCCESS: Sent leaderboard update to Discord ({datetime.now(JST).isoformat()})")
                return True
            else:
                print(f"ERROR: Discord webhook returned status {resp.status}")
                return False
    except Exception as exc:
        print(f"ERROR: Failed to send to Discord webhook: {exc}")
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--webhook", default=DEFAULT_WEBHOOK, help="Discord webhook URL")
    args = ap.parse_args()

    ok = send_discord_notification(args.webhook)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
