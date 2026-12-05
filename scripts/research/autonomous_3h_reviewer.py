#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/autonomous_3h_reviewer.py — 3h autonomous review & SHADOW self-repair.

Schedule: 00:05 / 03:05 / 06:05 / 09:05 / 12:05 / 15:05 / 18:05 / 21:05 JST
Steps: analyze UNIFIED A/B + CF → SHADOW purge / Lane-B LUT rollback →
       autonomous_strategy_factory → strategy_postmortem_pruner → Discord

Governance Lock (immutable):
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY_LIVE = False
Lane A baseline (MS1x2_PROT) is never mutated.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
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
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
ACTIVE_RULES = ROOT / "data" / "config" / "active_shadow_rules.json"
LUT_PATH = ROOT / "data" / "config" / "distilled_policy_lut.json"
AUDIT_PATH = ROOT / "data" / "audit" / "autonomous_3h_review.jsonl"
EPOCH_PATH = ROOT / "data" / "config" / "unified_ab_epoch.json"
WEBHOOKS_CFG = ROOT / "data" / "config" / "discord_webhooks.json"

PURGE_TRIG_MIN = 10
PURGE_BAD_SKIP_PCT = 20.0
# Phase C: do not AUTO_AB_ROLLBACK before N>=30 on new ContEV epoch
AB_N_MIN = 30
min_n_for_rollback = AB_N_MIN
AB_CUM_DELTA_CUT = -30.0

LANE_A_FROZEN = ("MS1x2_PROT",)


def _now() -> datetime:
    return datetime.now(JST)


def _assert_gov() -> None:
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY is False
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"


def resolve_webhook_url() -> str:
    if WEBHOOKS_CFG.exists():
        try:
            data = json.loads(WEBHOOKS_CFG.read_text(encoding="utf-8"))
            url = (
                data.get("cursor_research_webhook")
                or data.get("default_research_webhook")
                or ""
            )
            if url:
                return str(url)
        except Exception:
            pass
    return (
        "https://discord.com/api/webhooks/1570612187016339536/"
        "IrcGwpQ_R2VoKK67bKHHngRXFxTIzwr_nifzNU_knydNKMFkQzfhhI7ZBcv4-w5G7DUy"
    )


def window_3h(now: Optional[datetime] = None) -> Tuple[datetime, datetime]:
    """[H-3, H) hour-aligned where H = current hour floor."""
    t = now or _now()
    end = t.replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(hours=3)
    return start, end


def analyze_ab_3h(
    ledger_path: Path = UNIFIED_LEDGER,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Step1: UNIFIED A/B metrics for 3h + cum (Lane-B-aligned)."""
    _assert_gov()
    from scripts.research.unified_ab_metrics import compute_ab_delta, _parse_ts, PAIRS

    if start is None or end is None:
        start, end = window_3h()
    ab = compute_ab_delta(ledger_path, start, end)
    h3 = ab.get("h1") or {}
    cum = ab.get("cum") or {}

    # Win-rate / hold-time differentials on 3h window (Lane B start-aligned)
    by: Dict[str, List[Dict[str, Any]]] = {a: [] for a, b in PAIRS}
    by.update({b: [] for a, b in PAIRS})
    if ledger_path.exists():
        with ledger_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                s = str(o.get("strategy") or "")
                if s not in by:
                    continue
                ts = _parse_ts(o)
                if ts is None or ts < start or ts >= end:
                    continue
                by[s].append(o)

    def _wr_hold(rows: List[Dict[str, Any]]) -> Tuple[float, float, int]:
        if not rows:
            return 0.0, 0.0, 0
        wins = 0
        holds = 0.0
        n = 0
        for r in rows:
            try:
                ret = float(r.get("ret_bp") or 0.0)
                hold = float(r.get("hold_s") or 0.0)
            except Exception:
                continue
            n += 1
            if ret > 0:
                wins += 1
            holds += hold
        if n <= 0:
            return 0.0, 0.0, 0
        return 100.0 * wins / n, holds / n, n

    wr_diffs: Dict[str, Any] = {}
    for a, b in PAIRS:
        # align A to first B timestamp inside window
        b_rows = by.get(b) or []
        a_rows = by.get(a) or []
        if b_rows:
            t0 = None
            for r in b_rows:
                ts = _parse_ts(r)
                if ts is None:
                    continue
                if t0 is None or ts < t0:
                    t0 = ts
            if t0 is not None:
                a_rows = [r for r in a_rows if (_parse_ts(r) or t0) >= t0]
        wr_a, hold_a, na = _wr_hold(a_rows)
        wr_b, hold_b, nb = _wr_hold(b_rows)
        wr_diffs[f"{a}_vs_{b}"] = {
            "wr_a_pct": round(wr_a, 2),
            "wr_b_pct": round(wr_b, 2),
            "wr_delta_pct": round(wr_b - wr_a, 2),
            "hold_a_s": round(hold_a, 3),
            "hold_b_s": round(hold_b, 3),
            "hold_delta_s": round(hold_b - hold_a, 3),
            "n_a": na,
            "n_b": nb,
        }

    return {
        "window_start_jst": start.isoformat(),
        "window_end_jst": end.isoformat(),
        "n": int(h3.get("n") or 0),
        "delta_bp_3h": float(h3.get("delta_bp") or 0.0),
        "cum_delta_bp": float(cum.get("delta_bp") or 0.0),
        "n_cum": int(cum.get("n") or 0),
        "bad_skip_pct": float(h3.get("bad_skip_pct") or 0.0),
        "pairs_3h": h3.get("pairs") or {},
        "pairs_cum": cum.get("pairs") or {},
        "wr_hold_diffs": wr_diffs,
        "line": (
            f"UNIFIED A/B 3h: N={int(h3.get('n') or 0)} | "
            f"3h Δ={float(h3.get('delta_bp') or 0.0):+.2f}bp | "
            f"Cum Δ={float(cum.get('delta_bp') or 0.0):+.2f}bp | LIVE=OFF"
        ),
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
    }


def analyze_cf_3h(
    ledger_path: Path = UNIFIED_LEDGER,
    rules_path: Path = ACTIVE_RULES,
    start: Optional[datetime] = None,
    end: Optional[datetime] = None,
    enrich_book: bool = False,
) -> Dict[str, Any]:
    """Step1: UNIFIED_CF for active SHADOW rules over 3h window."""
    _assert_gov()
    from scripts.research.shadow_counterfactual_1h import run_shadow_counterfactual_1h

    if start is None or end is None:
        start, end = window_3h()
    out = run_shadow_counterfactual_1h(
        hour_start=start,
        hour_end=end,
        ledger_path=ledger_path,
        rules_path=rules_path,
        enrich_book=enrich_book,
    )
    rows: List[Dict[str, Any]] = []
    for r in out.get("results") or []:
        trig = int(r.get("triggered_count") or r.get("blocked_count") or 0)
        saved = float(r.get("saved_bp") or 0.0)
        remaining = float(r.get("remaining_net_bp") or 0.0)
        bad = int(r.get("bad_skip_count") or 0)
        bad_pct = (100.0 * bad / trig) if trig > 0 else 0.0
        rows.append(
            {
                "rule_id": r.get("rule_id"),
                "family": r.get("family"),
                "trig": trig,
                "saved_bp": round(saved, 4),
                "remaining_net_bp": round(remaining, 4),
                "force_cross_slip_bp": r.get("force_cross_slip_bp"),
                "effective_exit_bp": r.get("effective_exit_bp"),
                "bad_skip": bad,
                "bad_skip_pct": round(bad_pct, 2),
            }
        )
    return {
        "window_start_jst": start.isoformat(),
        "window_end_jst": end.isoformat(),
        "unified_trades_n": int(out.get("unified_trades_n") or 0),
        "rules": rows,
        "governance_lock": out.get("governance_lock"),
    }


def _atomic_write_json(path: Path, doc: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp"
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _load_critic_rejected_ids(
    rejected_path: Path | None = None,
) -> set:
    """Load critic-rejected rule ids (pin exception still honors this gate)."""
    path = rejected_path or (ROOT / "data" / "audit" / "critic_rejected_rules.json")
    ids: set = set()
    if not path.exists():
        return ids
    try:
        rej = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return ids
    if isinstance(rej, dict):
        rr = rej.get("rejected_rules", rej)
        if isinstance(rr, dict):
            ids = {str(k) for k in rr.keys()}
        elif isinstance(rr, list):
            ids = {str(r.get("rule_id")) for r in rr if isinstance(r, dict) and r.get("rule_id")}
    elif isinstance(rej, list):
        ids = {str(r.get("rule_id")) for r in rej if isinstance(r, dict) and r.get("rule_id")}
    return ids


def purge_losing_shadow_rules(
    cf: Dict[str, Any],
    rules_path: Path = ACTIVE_RULES,
    *,
    critic_rejected_path: Path | None = None,
) -> List[Dict[str, Any]]:
    """Disable SHADOW rules with Trig>=10 and (Saved<0 or BadSkip%>20).

    Pin protection (Phase A):
      Rules with ``shadow_lane_pin: true`` are NEVER AUTO_PURGED / disabled here
      (InventoryHazard observe instruments must survive CF losses).
      Exception: if rule_id is present in critic_rejected_rules.json, the pin is
      not protected and the rule may be disabled like any other rule.
    """
    _assert_gov()
    actions: List[Dict[str, Any]] = []
    if not rules_path.exists():
        return actions
    doc = json.loads(rules_path.read_text(encoding="utf-8"))
    gl = doc.get("governance_lock") or {}
    assert gl.get("LIVE") == "OFF"
    assert gl.get("WIRE") == "NO"
    assert int(gl.get("ENFORCE", 1)) == 0
    assert gl.get("AUTO_APPLY_LIVE") is False

    critic_rejected_ids = _load_critic_rejected_ids(critic_rejected_path)

    lose_ids = set()
    for r in cf.get("rules") or []:
        trig = int(r.get("trig") or 0)
        saved = float(r.get("saved_bp") or 0.0)
        bad_pct = float(r.get("bad_skip_pct") or 0.0)
        if trig >= PURGE_TRIG_MIN and (saved < 0.0 or bad_pct > PURGE_BAD_SKIP_PCT):
            lose_ids.add(str(r.get("rule_id")))

    changed = False
    for rule in doc.get("active_rules") or []:
        rid = str(rule.get("rule_id") or "")
        if not (rid in lose_ids and rule.get("enabled", True)):
            continue
        # Pin protect unless critic-rejected
        if bool(rule.get("shadow_lane_pin")) and rid not in critic_rejected_ids:
            actions.append(
                {
                    "action": "PIN_PROTECTED_SKIP_PURGE",
                    "rule_id": rid,
                    "reason": "shadow_lane_pin=true",
                }
            )
            continue
        rule["enabled"] = False
        rule["status"] = "AUTO_PURGED_3H"
        rule["purged_at_jst"] = _now().isoformat()
        rule["purge_reason"] = {
            "trig_min": PURGE_TRIG_MIN,
            "saved_bp_lt": 0.0,
            "bad_skip_pct_gt": PURGE_BAD_SKIP_PCT,
            "critic_rejected": rid in critic_rejected_ids,
        }
        changed = True
        actions.append({"action": "AUTO_PURGED_3H", "rule_id": rid})

    if changed:
        doc["updated_at_jst"] = _now().isoformat()
        doc["governance_lock"] = {
            "WIRE": "NO",
            "ENFORCE": 0,
            "LIVE": "OFF",
            "AUTO_APPLY_LIVE": False,
        }
        doc["target_env"] = "UNIFIED_DRYRUN_SHADOW"
        _atomic_write_json(rules_path, doc)
    return actions


def reset_lut_treatment_modules(
    lut_path: Path = LUT_PATH,
    epoch_path: Path = EPOCH_PATH,
) -> Dict[str, Any]:
    """Zero ReservationSkew offsets + raise InventoryHazard exit threshold (disable)."""
    _assert_gov()
    doc: Dict[str, Any]
    if lut_path.exists():
        doc = json.loads(lut_path.read_text(encoding="utf-8"))
    else:
        doc = {}
    doc["governance_lock"] = {
        "WIRE": "NO",
        "ENFORCE": 0,
        "LIVE": "OFF",
        "AUTO_APPLY_LIVE": False,
    }
    sk = doc.setdefault("reservation_skew", {})
    sk["default_offset_adjust_bp"] = 0.0
    table = sk.get("table") or {}
    for k, cell in list(table.items()):
        if isinstance(cell, dict):
            cell["offset_adjust_bp"] = 0.0
            cell["disabled_by"] = "AUTO_AB_ROLLBACK_3H"
        table[k] = cell
    sk["table"] = table
    sk["enabled"] = False

    hz = doc.setdefault("inventory_hazard", {})
    hz["default_p_hardstop"] = 0.0
    hz["exit_p_threshold"] = 1.01  # never fires
    hz_table = hz.get("table") or {}
    for k, cell in list(hz_table.items()):
        if isinstance(cell, dict):
            cell["p_hardstop"] = 0.0
            cell["disabled_by"] = "AUTO_AB_ROLLBACK_3H"
        hz_table[k] = cell
    hz["table"] = hz_table
    hz["enabled"] = False
    doc["entry_veto_enabled"] = False
    doc["updated_at_jst"] = _now().isoformat()
    doc["rollback_note"] = "LaneB treatment modules zeroed; LaneA untouched"
    _atomic_write_json(lut_path, doc)

    epoch = {
        "epoch_id": f"AB_EPOCH_{_now().strftime('%Y%m%d_%H%M%S')}",
        "started_at_jst": _now().isoformat(),
        "reason": "AUTO_AB_ROLLBACK_3H",
        "lane_a_frozen": list(LANE_A_FROZEN),
        "governance_lock": {
            "WIRE": "NO",
            "ENFORCE": 0,
            "LIVE": "OFF",
            "AUTO_APPLY_LIVE": False,
        },
    }
    _atomic_write_json(epoch_path, epoch)
    return {"lut_reset": True, "epoch": epoch}


def maybe_ab_rollback(
    ab: Dict[str, Any],
    lut_path: Path = LUT_PATH,
    epoch_path: Path = EPOCH_PATH,
) -> Optional[Dict[str, Any]]:
    """If N>=min_n_for_rollback (30) and Cum Δbp <= -30 → disable Lane-B treatments."""
    _assert_gov()
    n = int(ab.get("n_cum") or ab.get("n") or 0)
    cum = float(ab.get("cum_delta_bp") or 0.0)
    gate = int(min_n_for_rollback)
    # Prefer cum; if cum N small, fall back to 3h window N/delta
    n_use = n if n >= gate else int(ab.get("n") or 0)
    delta_use = cum if n >= gate else float(ab.get("delta_bp_3h") or 0.0)
    if n_use >= gate and delta_use <= AB_CUM_DELTA_CUT:
        detail = reset_lut_treatment_modules(lut_path=lut_path, epoch_path=epoch_path)
        return {
            "action": "AUTO_AB_ROLLBACK_3H",
            "n": n_use,
            "cum_delta_bp": delta_use,
            "threshold_bp": AB_CUM_DELTA_CUT,
            **detail,
        }
    return None


def maybe_retrain(trigger: bool, dry_run: bool = False) -> Dict[str, Any]:
    """Call ml_auto_trainer when repairs fired. ENTRY_VETO stays disabled inside trainer."""
    _assert_gov()
    if not trigger:
        return {"ran": False, "reason": "not_triggered"}
    if dry_run:
        return {"ran": False, "reason": "dry_run"}
    cmd = [
        "nice",
        "-n",
        "19",
        "ionice",
        "-c",
        "3",
        sys.executable,
        str(ROOT / "scripts" / "research" / "ml_auto_trainer.py"),
    ]
    env = os.environ.copy()
    env["OMP_NUM_THREADS"] = "1"
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
        )
        out = (proc.stdout or "")[-2000:]
        err = (proc.stderr or "")[-500:]
        print(out, flush=True)
        if err:
            print(err, file=sys.stderr, flush=True)
        return {"ran": True, "rc": proc.returncode, "stdout_tail": out[-400:]}
    except Exception as e:
        return {"ran": True, "rc": -1, "error": f"{type(e).__name__}: {e}"}


def notify_shadow_sync() -> Dict[str, Any]:
    """Restart SHADOW sync daemon so purged rules reload (LIVE untouched)."""
    _assert_gov()
    try:
        proc = subprocess.run(
            ["sudo", "systemctl", "restart", "agy-shadow-sync.service"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return {"restarted": True, "rc": proc.returncode}
    except Exception as e:
        return {"restarted": False, "error": f"{type(e).__name__}: {e}"}


def append_audit(record: Dict[str, Any], path: Path = AUDIT_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def send_discord_report(
    ab: Dict[str, Any],
    cf: Dict[str, Any],
    actions: List[Dict[str, Any]],
    stdout_sha8: str,
    webhook_url: Optional[str] = None,
    dry_run: bool = False,
    factory_summary: Optional[Dict[str, Any]] = None,
) -> int:
    """Step4: 3h autonomous review Discord embed."""
    _assert_gov()
    if dry_run:
        print("[discord] dry_run skip send", flush=True)
        return 0
    factory_summary = factory_summary or {}

    now_jst = _now().strftime("%Y-%m-%d %H:%M:%S JST")
    action_txt = "NO_CHANGE"
    if actions:
        action_txt = "\n".join(
            f"• `{a.get('action')}` " + (
                f"rule=`{a.get('rule_id')}`" if a.get("rule_id") else
                f"n={a.get('n')} cumΔ={a.get('cum_delta_bp')}"
            )
            for a in actions
        )

    cf_lines = []
    for r in (cf.get("rules") or [])[:12]:
        cf_lines.append(
            f"• `{r.get('rule_id')}` Trig={r.get('trig')} "
            f"Saved={float(r.get('saved_bp') or 0):+.2f}bp "
            f"Remaining Net={float(r.get('remaining_net_bp') or 0):+.2f}bp "
            f"BadSkip={r.get('bad_skip')} ({float(r.get('bad_skip_pct') or 0):.1f}%)"
        )
    wr_lines = []
    for k, v in (ab.get("wr_hold_diffs") or {}).items():
        wr_lines.append(
            f"• `{k}` WRΔ={v.get('wr_delta_pct'):+.2f}pp "
            f"HoldΔ={v.get('hold_delta_s'):+.2f}s"
        )

    embed = {
        "title": "3h Autonomous Review (SHADOW/DRYRUN only)",
        "color": 0xE67E22 if actions else 0x2ECC71,
        "fields": [
            {"name": "集計時刻 (JST)", "value": now_jst, "inline": True},
            {
                "name": "④ ガバナンスロック確認",
                "value": (
                    f"WIRE={WIRE} / ENFORCE={ENFORCE} / LIVE={LIVE} / "
                    f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}"
                ),
                "inline": False,
            },
            {
                "name": "① 直近3時間 A/B 診断結果",
                "value": (
                    f"{ab.get('line')}\n"
                    f"window=`{ab.get('window_start_jst')} .. {ab.get('window_end_jst')}`\n"
                    + ("\n".join(wr_lines) if wr_lines else "(wr/hold n/a)")
                )[:1024],
                "inline": False,
            },
            {
                "name": "② SHADOW 反実仮想（CF）内訳",
                "value": ("\n".join(cf_lines) if cf_lines else "(no active rules)")[:1024],
                "inline": False,
            },
            {
                "name": "③ 自動実施した修正・切り戻しアクション",
                "value": action_txt[:1024],
                "inline": False,
            },
            {
                "name": "stdout SHA256",
                "value": f"`{stdout_sha8}`",
                "inline": True,
            },
            {
                "name": "⑤ Strategy Factory (OFF) / Tape Feature Lab",
                "value": (
                    f"factory skipped={factory_summary.get('skipped')} "
                    f"reason={factory_summary.get('reason')}\n"
                    f"discovered={factory_summary.get('discovered') if factory_summary else []}\n"
                    f"adopted={factory_summary.get('adopted') if factory_summary else []}\n"
                    f"retired={factory_summary.get('retired') if factory_summary else []}\n"
                    f"promoted={factory_summary.get('promoted') if factory_summary else []}\n"
                    f"TF_queue={factory_summary.get('tape_feature_queue')}\n"
                    f"TF_ledger_24h={factory_summary.get('tf_ledger_24h')}\n"
                    f"LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}"
                )[:1024],
                "inline": False,
            },
            {
                "name": "⑥ Auto-Prune / Post-Mortem",
                "value": (
                    "\n".join(
                        f"AUTO_PRUNED_3H strategy={a.get('strategy_id')} "
                        f"reason={a.get('reason')} doc={a.get('doc')}"
                        for a in (factory_summary.get("prune_actions") or [])
                        if a.get("action") == "AUTO_PRUNED_3H"
                    )
                    or "(no prune)"
                )[:1024],
                "inline": False,
            },
        ],
        "footer": {
            "text": "autonomous_3h_reviewer · LaneA frozen · LIVE=OFF · AUTO_APPLY_LIVE=False"
        },
    }
    payload = {"embeds": [embed]}
    body = json.dumps(payload).encode("utf-8")
    target = webhook_url or resolve_webhook_url()
    req = urllib.request.Request(
        target,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "Agy3hReviewer/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = int(resp.status)
            print(f"[discord] HTTP {status}", flush=True)
            return status
    except urllib.error.HTTPError as e:
        print(f"[discord] HTTPError {e.code}", flush=True)
        return int(e.code)
    except Exception as e:
        print(f"[discord] ERROR {type(e).__name__}: {e}", flush=True)
        return -1


def run_review_cycle(
    *,
    ledger_path: Path = UNIFIED_LEDGER,
    rules_path: Path = ACTIVE_RULES,
    lut_path: Path = LUT_PATH,
    audit_path: Path = AUDIT_PATH,
    epoch_path: Path = EPOCH_PATH,
    enrich_book: bool = False,
    retrain: bool = True,
    restart_sync: bool = True,
    send_discord: bool = True,
    dry_run: bool = False,
    run_factory: bool = False,  # GO 2026-11-21: CH clone factory off by default
    ab_override: Optional[Dict[str, Any]] = None,
    cf_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute full 3h review pipeline. Lane A never mutated."""
    _assert_gov()
    start, end = window_3h()
    print(
        f"[GOVERNANCE] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    print(f"[3H_WINDOW] {start.isoformat()} .. {end.isoformat()}", flush=True)

    ab = ab_override if ab_override is not None else analyze_ab_3h(ledger_path, start, end)
    cf = (
        cf_override
        if cf_override is not None
        else analyze_cf_3h(ledger_path, rules_path, start, end, enrich_book=enrich_book)
    )
    print(f"[AB] {ab.get('line')}", flush=True)
    for r in cf.get("rules") or []:
        print(
            f"[CF] {r.get('rule_id')} Trig={r.get('trig')} "
            f"Saved={float(r.get('saved_bp') or 0):+.2f}bp "
            f"Remaining Net={float(r.get('remaining_net_bp') or 0):+.2f}bp "
            f"BadSkip={r.get('bad_skip')}",
            flush=True,
        )

    actions: List[Dict[str, Any]] = []
    if not dry_run:
        actions.extend(purge_losing_shadow_rules(cf, rules_path))
        rb = maybe_ab_rollback(ab, lut_path=lut_path, epoch_path=epoch_path)
        if rb:
            actions.append(rb)
    else:
        # Evaluate would-be actions without writing
        for r in cf.get("rules") or []:
            trig = int(r.get("trig") or 0)
            saved = float(r.get("saved_bp") or 0.0)
            bad_pct = float(r.get("bad_skip_pct") or 0.0)
            if trig >= PURGE_TRIG_MIN and (saved < 0.0 or bad_pct > PURGE_BAD_SKIP_PCT):
                actions.append(
                    {
                        "action": "AUTO_PURGED_3H",
                        "rule_id": r.get("rule_id"),
                        "dry_run": True,
                    }
                )
        n_use = int(ab.get("n_cum") or ab.get("n") or 0)
        if n_use < AB_N_MIN:
            n_use = int(ab.get("n") or 0)
            delta_use = float(ab.get("delta_bp_3h") or 0.0)
        else:
            delta_use = float(ab.get("cum_delta_bp") or 0.0)
        if n_use >= AB_N_MIN and delta_use <= AB_CUM_DELTA_CUT:
            actions.append(
                {
                    "action": "AUTO_AB_ROLLBACK_3H",
                    "n": n_use,
                    "cum_delta_bp": delta_use,
                    "dry_run": True,
                }
            )

    retrain_info = {"ran": False, "reason": "no_action"}
    sync_info = {"restarted": False, "reason": "no_action"}
    if actions and not dry_run:
        if retrain:
            retrain_info = maybe_retrain(True, dry_run=False)
        if restart_sync:
            sync_info = notify_shadow_sync()

    # Strategy factory: discovery → gate → arena adopt → retire/promote-notify
    factory_summary: Dict[str, Any] = {}
    # Tape Feature Lab queue + TF_ ledger summary (factory stays OFF by default)
    try:
        from scripts.research.tape_feature_lab.queue_io import (  # noqa: WPS433
            DEFAULT_BACKLOG,
            summarize_queue,
        )

        factory_summary["tape_feature_queue"] = summarize_queue(DEFAULT_BACKLOG)
    except Exception as e:
        factory_summary["tape_feature_queue"] = {"error": f"{type(e).__name__}: {e}"}
    try:
        exp_ledger = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
        tf24 = {"total": 0, "PASS": 0, "FAIL": 0, "NEED_MORE_DATA": 0}
        cutoff = end - timedelta(hours=24)
        if exp_ledger.exists():
            with exp_ledger.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:
                        continue
                    hid = str(r.get("hypothesis_id") or "")
                    fam = str(r.get("family") or "")
                    if not (hid.startswith("TF_") or fam == "TAPE_FEATURE_LAB_STAGE2"):
                        continue
                    ts_s = r.get("ts_jst") or r.get("timestamp")
                    if not ts_s:
                        continue
                    try:
                        ts = datetime.fromisoformat(str(ts_s))
                    except Exception:
                        continue
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=JST)
                    if ts < cutoff:
                        continue
                    tf24["total"] += 1
                    v = str(r.get("verdict") or "")
                    if v in tf24:
                        tf24[v] = int(tf24[v]) + 1
        factory_summary["tf_ledger_24h"] = tf24
    except Exception as e:
        factory_summary["tf_ledger_24h"] = {"error": f"{type(e).__name__}: {e}"}

    if not run_factory:
        factory_summary["skipped"] = True
        factory_summary["reason"] = "run_factory=False"
        print("[FACTORY] SKIPPED run_factory=False", flush=True)
    else:
        try:
            from scripts.research.autonomous_strategy_factory import (  # noqa: WPS433
                run_factory_cycle,
            )

            _tq = factory_summary.get("tape_feature_queue")
            _tf = factory_summary.get("tf_ledger_24h")
            factory_summary = run_factory_cycle(
                dry_run=dry_run,
                send_discord=False,
            )
            factory_summary["tape_feature_queue"] = _tq
            factory_summary["tf_ledger_24h"] = _tf
            print(
                f"[FACTORY] discovered={len(factory_summary.get('discovered') or [])} "
                f"adopted={len(factory_summary.get('adopted') or [])} "
                f"retired={len(factory_summary.get('retired') or [])} "
                f"promoted={len(factory_summary.get('promoted') or [])}",
                flush=True,
            )
        except Exception as e:
            factory_summary["error"] = f"{type(e).__name__}: {e}"
            print(f"[FACTORY] ERROR {factory_summary['error']}", flush=True)

    # Post-mortem auto-prune (status=PRUNED; process stays up)
    prune_summary: Dict[str, Any] = {}
    try:
        from scripts.research.strategy_postmortem_pruner import (  # noqa: WPS433
            run_postmortem_prune,
        )

        prune_summary = run_postmortem_prune(dry_run=dry_run, join_features=True)
        prune_actions = list(prune_summary.get("actions") or [])
        actions.extend(prune_actions)
        factory_summary = dict(factory_summary or {})
        factory_summary["prune_actions"] = prune_actions
        factory_summary["pruned"] = prune_summary.get("pruned") or []
        print(
            f"[PRUNE] n={len(prune_actions)} pruned={factory_summary.get('pruned')}",
            flush=True,
        )
    except Exception as e:
        prune_summary = {"error": f"{type(e).__name__}: {e}"}
        print(f"[PRUNE] ERROR {prune_summary['error']}", flush=True)

    action_label = "NO_CHANGE" if not actions else "REPAIRED"
    sig = json.dumps(
        {
            "ab": ab.get("line"),
            "actions": actions,
            "cf_n": len(cf.get("rules") or []),
            "factory": {
                "adopted": factory_summary.get("adopted"),
                "retired": factory_summary.get("retired"),
                "promoted": factory_summary.get("promoted"),
                "pruned": factory_summary.get("pruned"),
            },
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    sha8 = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:8]

    record = {
        "ts_jst": _now().isoformat(),
        "window_start_jst": start.isoformat(),
        "window_end_jst": end.isoformat(),
        "action_label": action_label,
        "actions": actions if actions else [{"action": "NO_CHANGE"}],
        "ab": ab,
        "cf": cf,
        "retrain": retrain_info,
        "shadow_sync": sync_info,
        "factory": factory_summary,
        "prune": prune_summary,
        "lane_a_frozen": list(LANE_A_FROZEN),
        "stdout_sha256": sha8,
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "dry_run": dry_run,
    }
    if not dry_run:
        append_audit(record, audit_path)

    http_status = 0
    if send_discord:
        http_status = send_discord_report(
            ab,
            cf,
            actions if actions else [{"action": "NO_CHANGE"}],
            sha8,
            dry_run=dry_run,
            factory_summary=factory_summary,
        )

    print(
        f"[RESULT] ACTION={action_label} n_actions={len(actions)} "
        f"SHA256={sha8} discord_http={http_status} LIVE=OFF",
        flush=True,
    )
    return record


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Agy 3h autonomous SHADOW review")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-discord", action="store_true")
    ap.add_argument("--no-retrain", action="store_true")
    ap.add_argument("--no-restart-sync", action="store_true")
    ap.add_argument("--enrich-book", action="store_true")
    ap.add_argument(
        "--run-factory",
        action="store_true",
        help="Opt-in CH_* factory (default OFF; DISABLE_STRATEGY_FACTORY=1)",
    )
    args = ap.parse_args(argv)
    _assert_gov()
    run_review_cycle(
        enrich_book=bool(args.enrich_book),
        retrain=not args.no_retrain,
        restart_sync=not args.no_restart_sync,
        send_discord=not args.no_discord,
        dry_run=bool(args.dry_run),
        run_factory=bool(args.run_factory),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
