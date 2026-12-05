# -*- coding: utf-8 -*-
"""Auto-spec lifecycle: reject on fail streaks; promote for human review only.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from scripts.research.tape_feature_lab.auto_gen.grammar import ComboSpec
from scripts.research.tape_feature_lab.auto_gen.registry import (
    DEFAULT_PROMOTIONS_PATH,
    DEFAULT_REGISTRY_PATH,
    append_promotion,
    list_active_specs,
    load_specs,
    upsert_specs,
)

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
MAX_ACTIVE_AUTO = 10  # keep Stage1 n_features (builtin+auto) <=70 under MemoryMax=1536M
STAGE1_FAIL_REJECT = 3
STAGE2_FAIL_REJECT = 2
STAGE2_NEED_MORE_REJECT = 4
FORWARD_PASS_PROMOTE = 2  # consecutive Stage2 PASS → CANDIDATE_PROMOTED_FOR_REVIEW


def prune_active_to_cap(
    *,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
    cap: int = MAX_ACTIVE_AUTO,
) -> int:
    """Reject high-fail / older actives first when over cap. Returns n rejected."""
    active = list_active_specs(registry_path)
    if len(active) <= cap:
        return 0
    # Worst first: high fail streaks, then older created_run_id, then name.
    ranked_worst_first = sorted(
        active,
        key=lambda s: (
            -(int(s.stage1_fail_streak) + int(s.stage2_fail_streak)),
            s.created_run_id or "",
            s.name,
        ),
    )
    n_reject = len(active) - int(cap)
    reject = ranked_worst_first[:n_reject]
    for s in reject:
        s.status = "rejected"
        s.note = (s.note + " | pruned_active_cap")[:180]
    if reject:
        upsert_specs(reject, path=registry_path)
    return len(reject)


def apply_stage1_lifecycle(
    stage1_report: Dict[str, Any],
    *,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
) -> Dict[str, Any]:
    """Update fail streaks from Stage1 scorecard rows for origin=auto features."""
    by_name = {s.name: s for s in load_specs(registry_path)}
    changed: List[ComboSpec] = []
    rejected = 0
    for row in stage1_report.get("results") or []:
        feat = str(row.get("feature") or "")
        if not feat.startswith("auto_"):
            continue
        spec = by_name.get(feat)
        if spec is None or spec.status != "active":
            continue
        if row.get("any_oos_pass"):
            # also require IS floor already applied in stage1; treat pass as reset
            spec.stage1_fail_streak = 0
        else:
            spec.stage1_fail_streak = int(spec.stage1_fail_streak) + 1
            if spec.stage1_fail_streak >= STAGE1_FAIL_REJECT:
                spec.status = "rejected"
                spec.note = f"auto_reject stage1_fail_streak={spec.stage1_fail_streak}"[:180]
                rejected += 1
        changed.append(spec)
    if changed:
        upsert_specs(changed, path=registry_path)
    prune_active_to_cap(registry_path=registry_path)
    return {"updated": len(changed), "rejected": rejected}


def _streak_key(feat: str, profile: str, horizon_s: int) -> str:
    return f"{feat}|{profile}|{int(horizon_s)}"


def apply_stage2_lifecycle(
    stage2_report: Dict[str, Any],
    *,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
    promotions_path: Path = DEFAULT_PROMOTIONS_PATH,
    promote_n: int = FORWARD_PASS_PROMOTE,
) -> Dict[str, Any]:
    """Update Stage2 fail / need_more / forward_pass streaks; promote for review only."""
    by_name = {s.name: s for s in load_specs(registry_path)}
    changed: List[ComboSpec] = []
    rejected = 0
    promoted = 0
    run_id = str(stage2_report.get("run_id") or "")

    for row in stage2_report.get("results") or []:
        feat = str(row.get("feature") or "")
        if not feat.startswith("auto_"):
            continue
        spec = by_name.get(feat)
        if spec is None or spec.status not in ("active", "rejected"):
            # still allow streak update only for active
            continue
        if spec.status != "active":
            continue
        profile = str(row.get("profile") or "")
        horizon = int(row.get("horizon_s") or 0)
        key = _streak_key(feat, profile, horizon)
        oos_n = int((row.get("OOS") or {}).get("N") or 0)
        passed = bool(row.get("OOS_pass"))

        if passed:
            spec.stage2_fail_streak = 0
            spec.stage2_need_more_streak = 0
            streak = int(spec.forward_pass_streaks.get(key, 0)) + 1
            spec.forward_pass_streaks[key] = streak
            if streak >= int(promote_n) and spec.promotion_state != "CANDIDATE_PROMOTED_FOR_REVIEW":
                # only mark promotion once per key via promotions file; spec flag global
                if streak == int(promote_n):
                    append_promotion(
                        {
                            "state": "CANDIDATE_PROMOTED_FOR_REVIEW",
                            "feature": feat,
                            "profile": profile,
                            "horizon_s": horizon,
                            "spec_hash": spec.spec_hash,
                            "forward_pass_streak": streak,
                            "run_id": run_id,
                            "ts_jst": datetime.now(JST).isoformat(),
                            "AUTO_APPLY_LIVE": False,
                            "note": "Human review only; no LIVE/dryrun apply",
                        },
                        path=promotions_path,
                    )
                    spec.promotion_state = "CANDIDATE_PROMOTED_FOR_REVIEW"
                    promoted += 1
        else:
            # reset forward streak on fail
            spec.forward_pass_streaks[key] = 0
            if oos_n < 30:
                spec.stage2_need_more_streak = int(spec.stage2_need_more_streak) + 1
                if spec.stage2_need_more_streak >= STAGE2_NEED_MORE_REJECT:
                    spec.status = "rejected"
                    spec.note = (
                        f"auto_reject need_more_streak={spec.stage2_need_more_streak}"
                    )[:180]
                    rejected += 1
            else:
                spec.stage2_fail_streak = int(spec.stage2_fail_streak) + 1
                spec.stage2_need_more_streak = 0
                if spec.stage2_fail_streak >= STAGE2_FAIL_REJECT:
                    spec.status = "rejected"
                    spec.note = (
                        f"auto_reject stage2_fail_streak={spec.stage2_fail_streak}"
                    )[:180]
                    rejected += 1
        changed.append(spec)

    if changed:
        upsert_specs(changed, path=registry_path)
    prune_active_to_cap(registry_path=registry_path)
    return {"updated": len(changed), "rejected": rejected, "promoted": promoted}


def forward_streak(feat: str, profile: str, horizon_s: int,
                   *, registry_path: Path = DEFAULT_REGISTRY_PATH) -> int:
    spec = None
    for s in load_specs(registry_path):
        if s.name == feat:
            spec = s
            break
    if spec is None:
        return 0
    return int(spec.forward_pass_streaks.get(_streak_key(feat, profile, horizon_s), 0))


def max_forward_streak(feat: str, *, registry_path: Path = DEFAULT_REGISTRY_PATH) -> int:
    for s in load_specs(registry_path):
        if s.name == feat:
            if not s.forward_pass_streaks:
                return 0
            return max(int(v) for v in s.forward_pass_streaks.values())
    return 0


__all__ = [
    "MAX_ACTIVE_AUTO",
    "STAGE1_FAIL_REJECT",
    "STAGE2_FAIL_REJECT",
    "STAGE2_NEED_MORE_REJECT",
    "FORWARD_PASS_PROMOTE",
    "prune_active_to_cap",
    "apply_stage1_lifecycle",
    "apply_stage2_lifecycle",
    "forward_streak",
    "max_forward_streak",
]
