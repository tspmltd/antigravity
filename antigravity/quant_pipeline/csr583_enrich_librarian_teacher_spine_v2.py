#!/usr/bin/env python3
"""CSR-583c — Librarian teacher spine v2 enrichment.

On top of v1 spine:
  - inventory_age_sec from mm_fill_log open→asof clock
  - FakeBO veto_value_bp join (VALID CF only; REDUNDANT excluded from economic)
  - STATE scorecard: P(early_unwind_better | hold_ladder × spread_bucket × regime)
  - Factor IC EER proxy (loss_separation / |IC|)

WIRE=NO · ENFORCE=0 · AUTO_APPLY=OFF · no new agents.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "mm_research" / "daily"
JST = timezone(timedelta(hours=9))
RUN_ID = "run_20261005_1549"
BOUNDARY_MS = int(datetime(2026, 10, 5, 15, 49, tzinfo=JST).timestamp() * 1000)
V1_JSONL = ROOT / "data" / "mm_research" / "librarian_teacher_spine_2026-10-05.jsonl"
VETO_JSONL = ROOT / "data" / "mm_research" / "micro_veto_audit.jsonl"


def _spread_bucket(sp: Optional[float]) -> str:
    if sp is None:
        return "NA"
    if sp < 1.0:
        return "S0_lt1"
    if sp < 2.0:
        return "S1_1to2"
    if sp < 4.0:
        return "S2_2to4"
    return "S3_ge4"


def _load_inventory_age_index(date: str = "2026-10-05") -> List[Tuple[int, float, Optional[float]]]:
    """Return sorted (ts_ms, inventory_proxy, age_sec) from mm_fill_log."""
    import duckdb

    con = duckdb.connect()
    g = str(ROOT / f"data/parquet/mm_fill_log/date={date}/*.parquet")
    rows = con.execute(
        f"""
        SELECT CAST(ts * 1000 AS BIGINT) AS ts_ms, event, inventory_btc, side
        FROM read_parquet('{g}')
        ORDER BY ts_ms
        """
    ).fetchall()
    open_ts: Optional[int] = None
    out: List[Tuple[int, float, Optional[float]]] = []
    for ts_ms, event, inv, side in rows:
        inv_f = float(inv or 0.0)
        ev = str(event or "")
        if ev == "open_or_add" and abs(inv_f) > 1e-12:
            if open_ts is None:
                open_ts = int(ts_ms)
        if ev == "close" or abs(inv_f) < 1e-12:
            open_ts = None
        age = (int(ts_ms) - open_ts) / 1000.0 if open_ts is not None else None
        out.append((int(ts_ms), inv_f, age))
    return out


def _asof_age(idx: List[Tuple[int, float, Optional[float]]], ts_ms: int) -> Tuple[Optional[float], Optional[float]]:
    if not idx:
        return None, None
    lo, hi = 0, len(idx) - 1
    if ts_ms < idx[0][0]:
        return idx[0][1], idx[0][2]
    if ts_ms >= idx[-1][0]:
        return idx[-1][1], idx[-1][2]
    while lo <= hi:
        mid = (lo + hi) // 2
        if idx[mid][0] <= ts_ms:
            lo = mid + 1
        else:
            hi = mid - 1
    return idx[hi][1], idx[hi][2]


def _load_fakebo_vetoes() -> List[Dict[str, Any]]:
    """VALID FakeBO veto rows since boundary with veto_value_bp."""
    rows: List[Dict[str, Any]] = []
    if not VETO_JSONL.exists():
        return rows
    # stream file; keep only boundary+ VALID with value
    with VETO_JSONL.open(encoding="utf-8") as f:
        # jump near end — most recent day denser; also scan full is heavy (250MB)
        # Full scan filtered by timestamp is OK if we only keep matching
        for line in f:
            if not line.strip():
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = int(r.get("timestamp_ms") or 0)
            if ts < BOUNDARY_MS:
                continue
            if str(r.get("cf_status")) != "VALID":
                continue
            if str(r.get("veto_reason")) != "FAKE_BREAKOUT":
                continue
            cand = str(r.get("candidate_action") or "").lower()
            dec = str(r.get("decision_action") or "").lower()
            if cand not in ("buy", "sell"):
                continue
            # Economic FakeBO sample: VALID CF + buy/sell candidate.
            # REDUNDANT = no economic content (value~0 and saved=missed=0) — exclude from benefit.
            val = r.get("net_veto_value_bp_30s")
            if val is None:
                continue
            saved = float(r.get("saved_bp_30s") or 0.0)
            missed = float(r.get("missed_profit_bp_30s") or 0.0)
            redundant = abs(float(val)) < 1e-9 and abs(saved) < 1e-9 and abs(missed) < 1e-9
            rows.append(
                {
                    "ts_ms": ts,
                    "candidate_action": cand,
                    "decision_action": dec,
                    "veto_effective": True,
                    "redundant": redundant,
                    "veto_value_bp": float(val),
                    "saved_bp_30s": saved,
                    "missed_profit_bp_30s": missed,
                }
            )
    return rows


def _ladder_from_age_inv(age: Optional[float], inv: Optional[float]) -> str:
    """Research candidate labels only — not fixed unwind rules."""
    ainv = abs(float(inv)) if inv is not None else 0.0
    age_s = float(age) if age is not None else 0.0
    if ainv < 0.0015 and age_s < 30:
        return "L0_candidate"
    if ainv < 0.003 and age_s < 90:
        return "L1_candidate"
    if age_s < 180:
        return "L2_candidate"
    if age_s < 600:
        return "L3_candidate"
    return "L4_candidate"


def build() -> Dict[str, Any]:
    if not V1_JSONL.exists():
        raise FileNotFoundError(V1_JSONL)

    inv_idx = _load_inventory_age_index()
    vetoes = _load_fakebo_vetoes()
    vetoes_sorted = sorted(vetoes, key=lambda r: r["ts_ms"])
    # index for asof join ±2s window
    veto_by_bucket: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for v in vetoes_sorted:
        veto_by_bucket[v["ts_ms"] // 1000].append(v)

    enriched: List[Dict[str, Any]] = []
    state_stats: Dict[str, Dict[str, float]] = defaultdict(lambda: {"n": 0, "early": 0, "pnl_sum": 0.0})
    matched_veto = 0
    economic_veto_vals: List[float] = []
    redundant_skipped = 0

    with V1_JSONL.open(encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            ts = int(r["ts_ms"])
            inv_p, age = _asof_age(inv_idx, ts)
            if inv_p is not None:
                r["inventory_proxy"] = inv_p
            r["inventory_age_sec"] = round(age, 3) if age is not None else None
            r["hold_ladder"] = _ladder_from_age_inv(age, r.get("inventory_proxy"))

            # FakeBO asof within 2s
            r["veto_value_bp"] = None
            r["veto_effective"] = False
            r["veto_redundant"] = None
            bucket = ts // 1000
            hit = None
            for b in (bucket - 2, bucket - 1, bucket, bucket + 1, bucket + 2):
                for v in veto_by_bucket.get(b, []):
                    if abs(v["ts_ms"] - ts) <= 2000 and v["candidate_action"] == r["decision"]:
                        hit = v
                        break
                if hit:
                    break
            if hit:
                matched_veto += 1
                r["veto_redundant"] = hit["redundant"]
                r["veto_effective"] = bool(hit["veto_effective"])
                if hit["redundant"]:
                    redundant_skipped += 1
                    # do NOT include in economic benefit
                    r["veto_value_bp"] = None
                    r["veto_value_status"] = "REDUNDANT_EXCLUDED"
                else:
                    r["veto_value_bp"] = hit["veto_value_bp"]
                    r["veto_value_status"] = "VALID"
                    economic_veto_vals.append(hit["veto_value_bp"])

            sb = _spread_bucket(r.get("spread_bp"))
            state = f"{r.get('hold_ladder')}|{sb}|{r.get('regime') or 'NA'}"
            st = state_stats[state]
            st["n"] += 1
            st["pnl_sum"] += float(r.get("realized_pnl_bp") or 0.0)
            if r.get("early_unwind_better"):
                st["early"] += 1
            r["state_key"] = state
            enriched.append(r)

    # scorecard
    scorecard = []
    for state, st in state_stats.items():
        n = int(st["n"])
        if n < 30:
            continue
        scorecard.append(
            {
                "state": state,
                "n": n,
                "p_early_unwind_better": round(st["early"] / n, 4),
                "mean_realized_bp": round(st["pnl_sum"] / n, 4),
            }
        )
    scorecard.sort(key=lambda x: (-x["p_early_unwind_better"], -x["n"]))

    # Factor IC EER proxy on enriched
    def _ic(xs: List[float], ys: List[float]) -> Optional[float]:
        n = len(xs)
        if n < 30:
            return None
        mx, my = sum(xs) / n, sum(ys) / n
        num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
        dy = math.sqrt(sum((y - my) ** 2 for y in ys))
        if dx <= 0 or dy <= 0:
            return None
        return num / (dx * dy)

    half = len(enriched) // 2
    oos = enriched[half:]
    y, s_only, s_x = [], [], []
    for r in oos:
        if r.get("spread_bp") is None or r.get("inventory_proxy") is None:
            continue
        y.append(float(r["realized_pnl_bp"]))
        s_only.append(float(r["spread_bp"]))
        age = float(r["inventory_age_sec"] or 0.0)
        s_x.append(float(r["spread_bp"]) * abs(float(r["inventory_proxy"])) * (1.0 + age / 60.0))

    ic0 = _ic(s_only, y)
    ic1 = _ic(s_x, y)

    def loss_sep(factor: List[float], pnl: List[float]) -> Optional[float]:
        if len(factor) < 30:
            return None
        paired = sorted(zip(factor, pnl), key=lambda z: z[0])
        k = max(1, len(paired) // 3)
        low = sum(p for _, p in paired[:k]) / k
        high = sum(p for _, p in paired[-k:]) / k
        return high - low

    ls0 = loss_sep(s_only, y)
    ls1 = loss_sep(s_x, y)

    def eer(ic: Optional[float], ls: Optional[float]) -> Optional[float]:
        if ic is None or ls is None:
            return None
        return abs(ls) / (abs(ic) + 1e-6)

    # write v2 jsonl + parquet
    out_jsonl = ROOT / "data" / "mm_research" / "librarian_teacher_spine_v2_2026-10-05.jsonl"
    with out_jsonl.open("w", encoding="utf-8") as f:
        for r in enriched:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    import duckdb

    con = duckdb.connect()
    day_dir = ROOT / "data" / "parquet" / "librarian_teacher_spine" / "date=2026-10-05"
    day_dir.mkdir(parents=True, exist_ok=True)
    pq = day_dir / "part_csr583_v2.parquet"
    con.execute("CREATE OR REPLACE TABLE t AS SELECT * FROM read_json_auto(?)", [str(out_jsonl)])
    con.execute(f"COPY t TO '{pq}' (FORMAT PARQUET)")

    # top states where early unwind helps most / least
    top = scorecard[:8]
    bottom = sorted(scorecard, key=lambda x: (x["p_early_unwind_better"], -x["n"]))[:5]

    summary = {
        "csr": "583c",
        "event": "librarian_teacher_spine_v2",
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "run_id": RUN_ID,
        "governance": {"WIRE": "NO", "ENFORCE": 0, "AUTO_APPLY": "OFF", "LIVE": "OFF"},
        "n_rows": len(enriched),
        "inventory_age_coverage": round(
            sum(1 for r in enriched if r.get("inventory_age_sec") is not None) / max(len(enriched), 1), 4
        ),
        "fakebo": {
            "veto_rows_valid_since_boundary": len(vetoes),
            "matched_to_teacher": matched_veto,
            "redundant_excluded_from_economic": redundant_skipped,
            "economic_veto_n": len(economic_veto_vals),
            "economic_veto_value_sum_bp": round(sum(economic_veto_vals), 3) if economic_veto_vals else None,
            "economic_veto_value_mean_bp": round(sum(economic_veto_vals) / len(economic_veto_vals), 4)
            if economic_veto_vals
            else None,
            "note": "REDUNDANT = zero economic content (value=saved=missed=0); excluded from benefit",
        },
        "state_scorecard": {
            "n_states_ge30": len(scorecard),
            "top_early_unwind_states": top,
            "lowest_early_unwind_states": bottom,
            "objective": "P(EARLY_UNWIND_BETTER | state) — not fixed seconds",
        },
        "factor_ic_oos": {
            "spread_only": {
                "pearson_ic": round(ic0, 4) if ic0 is not None else None,
                "loss_separation_bp": round(ls0, 4) if ls0 is not None else None,
                "eer_proxy": round(eer(ic0, ls0), 4) if eer(ic0, ls0) is not None else None,
            },
            "spread_x_inventory_age": {
                "pearson_ic": round(ic1, 4) if ic1 is not None else None,
                "loss_separation_bp": round(ls1, 4) if ls1 is not None else None,
                "eer_proxy": round(eer(ic1, ls1), 4) if eer(ic1, ls1) is not None else None,
            },
            "n_oos": len(y),
        },
        "execution_log_fix": {
            "bug": "theory_spread_bp referenced before assignment → silent drop",
            "status": "FIXED in run_dryrun_umm_tf2bp_24h.py (future writes include run_id/execution_id/candidate_id)",
        },
        "artifacts": {
            "jsonl": str(out_jsonl.relative_to(ROOT)),
            "parquet": str(pq.relative_to(ROOT)),
        },
        "core": (
            "Teacher v2: inventory_age + FakeBO veto_value (non-redundant) + "
            "state scorecard for early-unwind probability."
        ),
    }
    return summary


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    summary = build()
    path = OUT / "2026-10-05_csr583c_librarian_teacher_spine_v2.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    (ROOT / "data" / "LIBRARIAN_TEACHER_SPINE_V2_LATEST.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
