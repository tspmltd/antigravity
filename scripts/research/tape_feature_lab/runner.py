#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI entry for tape_feature_lab (Stage1 / Stage2 / all).

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
--dry-run: never append experiment_ledger.jsonl.
Does NOT touch dryrun/feeder processes.
"""
from __future__ import annotations

import argparse
import json
import os
import resource
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.tape_feature_lab import (  # noqa: E402
    AUTO_APPLY_LIVE,
    ENFORCE,
    LIVE,
    WIRE,
)
from scripts.research.tape_feature_lab.loaders import DEFAULT_TAPE_ROOT  # noqa: E402
from scripts.research.tape_feature_lab.queue_io import DEFAULT_BACKLOG  # noqa: E402
from scripts.research.tape_feature_lab.stage1_ic import (  # noqa: E402
    DEFAULT_OUT_DIR,
    run_stage1,
)
from scripts.research.tape_feature_lab.stage2_strategy import (  # noqa: E402
    DEFAULT_LEDGER,
    MAX_STAGE2_HYPS,
    run_stage2,
)

assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False


def _peak_rss_mb() -> float:
    # Linux: ru_maxrss is kilobytes
    return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0


def _rewrite_scorecard(report: dict) -> Path:
    report["peak_rss_mb"] = _peak_rss_mb()
    path = Path(report["scorecard_path"])
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")
    os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")

    ap = argparse.ArgumentParser(description="Tape Feature Lab runner")
    ap.add_argument(
        "--stage",
        required=True,
        choices=["stage1", "stage2", "all"],
        help="stage1=IC; stage2=strict paper; all=Stage1→Stage2",
    )
    ap.add_argument("--hours", type=float, default=6.0, help="Lookback hours of tape")
    ap.add_argument("--tape-root", type=Path, default=DEFAULT_TAPE_ROOT)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--backlog", type=Path, default=DEFAULT_BACKLOG)
    ap.add_argument("--no-queue-update", action="store_true")
    ap.add_argument("--relaxed-schema", action="store_true", help="Skip bad rows instead of fail-loud")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Never append experiment_ledger.jsonl (Stage2)",
    )
    ap.add_argument(
        "--ledger",
        type=Path,
        default=DEFAULT_LEDGER,
        help="experiment_ledger.jsonl path (ignored under --dry-run)",
    )
    ap.add_argument(
        "--max-hyps",
        type=int,
        default=MAX_STAGE2_HYPS,
        help="Stage2 max hypotheses per run (default 6)",
    )
    ap.add_argument(
        "--stage1-scorecard",
        type=Path,
        default=None,
        help="Optional Stage1 scorecard JSON for --stage stage2",
    )
    ap.add_argument(
        "--discover",
        action="store_true",
        default=False,
        help="Run auto feature discover before Stage1 (Phase B; timer wiring = Phase C)",
    )
    ap.add_argument(
        "--max-new-specs",
        type=int,
        default=5,
        help="Max new auto specs per discover run (capped at 5)",
    )
    args = ap.parse_args(argv)

    write_ledger = (not args.dry_run) and (args.stage in ("stage2", "all"))
    print(
        f"[tape_feature_lab] stage={args.stage} hours={args.hours} "
        f"dry_run={bool(args.dry_run)} write_ledger={write_ledger} "
        f"discover={bool(args.discover)} max_new_specs={int(args.max_new_specs)} "
        f"WIRE={WIRE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )

    stage1_report = None
    try:
        if args.discover:
            from scripts.research.tape_feature_lab.auto_gen.generator import (
                MAX_NEW_SPECS_PER_RUN,
                run_discover,
            )

            max_new = max(0, min(int(args.max_new_specs), MAX_NEW_SPECS_PER_RUN))
            try:
                disc = run_discover(
                    max_new_specs=max_new,
                    tape_root=Path(args.tape_root),
                    backlog_path=Path(args.backlog),
                    strict=not args.relaxed_schema,
                )
                print(
                    f"[tape_feature_lab] DISCOVER DONE "
                    f"registered={disc.get('n_registered')} "
                    f"causal_pass={disc.get('n_causal_pass')} "
                    f"causal_fail={disc.get('n_causal_fail')} "
                    f"dedup_skip={disc.get('n_dedup_skipped')} "
                    f"skipped_rss={disc.get('skipped_rss')} "
                    f"error={disc.get('error')} "
                    f"new={disc.get('new_names')} "
                    f"peak_rss_mb={disc.get('peak_rss_mb')} "
                    f"elapsed_s={disc.get('elapsed_sec')}",
                    flush=True,
                )
            except Exception as disc_exc:
                print(
                    f"[tape_feature_lab] DISCOVER FAILED (continuing scoring): "
                    f"{type(disc_exc).__name__}: {disc_exc}",
                    flush=True,
                )

        if args.stage in ("stage1", "all"):
            stage1_report = run_stage1(
                hours=float(args.hours),
                tape_root=Path(args.tape_root),
                out_dir=Path(args.out_dir),
                backlog_path=None if args.no_queue_update else Path(args.backlog),
                update_queue=not args.no_queue_update,
                strict=not args.relaxed_schema,
            )
            path1 = _rewrite_scorecard(stage1_report)
            print(
                f"[tape_feature_lab] Stage1 DONE n_features={stage1_report['n_features']} "
                f"n_passed={stage1_report['n_passed']} "
                f"elapsed_s={stage1_report['elapsed_sec']:.1f} "
                f"peak_rss_mb={stage1_report['peak_rss_mb']:.1f} path={path1}",
                flush=True,
            )
            for r in stage1_report.get("results") or []:
                best = r.get("best_horizon") or {}
                o = best.get("OOS") or {}
                print(
                    f"  feat={r['feature']} pass={r['any_oos_pass']} "
                    f"h={best.get('horizon_s')} N={o.get('N')} med={o.get('median_bp')} "
                    f"L3={o.get('leave_top3_net_bp')} PF={o.get('PF')} "
                    f"maxDD={o.get('maxDD')} sum={o.get('sum_bp')}",
                    flush=True,
                )

        if args.stage == "stage2":
            if args.stage1_scorecard is None:
                print(
                    "[tape_feature_lab] ERROR: --stage stage2 requires --stage1-scorecard",
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            stage1_report = json.loads(
                Path(args.stage1_scorecard).read_text(encoding="utf-8")
            )

        if args.stage in ("stage2", "all"):
            if stage1_report is None:
                print(
                    "[tape_feature_lab] ERROR: missing Stage1 report for Stage2",
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            n_s1 = int(stage1_report.get("n_passed") or 0)
            if n_s1 <= 0 and not any(
                r.get("any_oos_pass") for r in (stage1_report.get("results") or [])
            ):
                print(
                    "[tape_feature_lab] Stage1 pass_stage1=0 → Stage2 SKIPPED "
                    "(explicit; no ledger write)",
                    flush=True,
                )
            stage2_report = run_stage2(
                stage1_report=stage1_report,
                hours=float(args.hours),
                tape_root=Path(args.tape_root),
                out_dir=Path(args.out_dir),
                backlog_path=None if args.no_queue_update else Path(args.backlog),
                update_queue=not args.no_queue_update,
                ledger_path=Path(args.ledger),
                write_ledger=bool(write_ledger),
                max_hyps=int(args.max_hyps),
                strict=not args.relaxed_schema,
                run_id=stage1_report.get("run_id"),
            )
            path2 = _rewrite_scorecard(stage2_report)
            print(
                f"[tape_feature_lab] Stage2 DONE skipped={stage2_report.get('skipped')} "
                f"n_candidates={stage2_report.get('n_candidates')} "
                f"n_passed={stage2_report.get('n_passed')} "
                f"elapsed_s={stage2_report.get('elapsed_sec', 0):.1f} "
                f"peak_rss_mb={stage2_report.get('peak_rss_mb', 0):.1f} "
                f"write_ledger={stage2_report.get('write_ledger')} path={path2}",
                flush=True,
            )
            for r in stage2_report.get("results") or []:
                o = r.get("OOS") or {}
                print(
                    f"  hyp={r.get('hypothesis_id')} profile={r.get('profile')} "
                    f"pass={r.get('OOS_pass')} h={r.get('horizon_s')} "
                    f"N={o.get('N')} WR={o.get('WR')} med={o.get('median_bp')} "
                    f"L3={o.get('leave_top3_net_bp')} PF={o.get('PF')} "
                    f"p={r.get('p_value')} maxDD={o.get('maxDD')} sum={o.get('sum_bp')} "
                    f"exits_oos={r.get('exit_kinds_oos')}",
                    flush=True,
                )
    except Exception as exc:
        print(f"[tape_feature_lab] FAIL-LOUD: {type(exc).__name__}: {exc}", file=sys.stderr)
        traceback.print_exc()
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
