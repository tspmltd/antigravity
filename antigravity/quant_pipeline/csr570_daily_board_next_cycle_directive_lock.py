#!/usr/bin/env python3
"""CSR-570 — 2026-10-02 daily board + Next Cycle Research Directive.

User lock (Discord logs primary; M365 no matching add-on):
  LIVE OFF · TF2BP CONTROL FROZEN · PEG_v3 REJECT · UMM Inventory/Hold P0
  Arena top MM FROZEN validate · Adverse PROMISING but integrity BLOCK
  Inventory CTRL promising (no fixed-10s) · FakeBO/SpreadGate → CF value

WIRE=NO · ENFORCE=0 · AUTO_APPLY=OFF · Economic PASS=NO · ENABLE_REAL_TRADING=false
"""
from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "mm_research" / "daily"
OPS = ROOT / "docs" / "ops"
JST = timezone(timedelta(hours=9))


def build() -> dict:
    return {
        "csr": 570,
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "title": "2026-10-02 daily board · Next Cycle: name causes not add alphas",
        "phase": "OBSERVE_RESEARCH",
        "data_source": {
            "primary": "user Discord daily logs 2026-10-02",
            "m365": "no matching add-on",
            "architecture": "Parquet micro/fusion/execution → DuckDB → LIVE only after proof",
        },
        "global_lock": {
            "LIVE": "OFF",
            "WIRE": "NO",
            "ENFORCE": 0,
            "AUTO_APPLY": "OFF",
            "ENABLE_REAL_TRADING": False,
            "Economic_PASS_auto": False,
            "approved_weights_auto": False,
            "frozen_param_auto_change": False,
        },
        "fleet_snapshot": {
            "dryrun_19_00": {"1h_bp": -37.41, "24h_bp": -57.69},
            "live_ready": False,
        },
        "research_board": {
            "TF2BP": {
                "verdict": "CONTROL",
                "status": "KEEP_FROZEN",
                "at_19_27": {"bp_24h": 84.87, "wr_pct": 48},
                "role": "PEG research CONTROL · no param change",
            },
            "PEG_v3": {
                "verdict": "REJECT",
                "promotion": "REJECT",
                "Economic_PASS": "NO",
                "param_tune": "STOP",
                "at_19_27": {
                    "peg_bp": -512.66,
                    "baseline_bp": 84.87,
                    "delta_bp": -597.53,
                },
                "paradox": "AE_1s/AE_3s often better vs Baseline while realized deeply worse",
                "next": "ablation only",
                "ablation_arms": [
                    "A TF2BP Baseline",
                    "B Maker Entry + Baseline Exit",
                    "C Maker Entry + AgingGuard only",
                    "D Maker Entry + BE3 only",
                    "E Maker Entry + AdaptiveRatio only",
                ],
                "p0_component": "AgingGuard (AgingExits many · BE3 few · FakeSkip 0)",
                "fake_liq_log_only": [
                    "eligible_count",
                    "trigger_count",
                    "would_skip_count",
                ],
            },
            "UMM": {
                "verdict": "P0",
                "at_19_27": {"bp_24h": -194.64, "wr_pct": 58},
                "pre_restart_worst": {
                    "bp": -806.99,
                    "trades": 4191,
                    "wr_pct": 56,
                },
                "adverse_worst_mae": "mostly UMM today",
                "ladder_structure": {
                    "19h": {"L0": 29.93, "L1": -2.01, "L2": -10.24, "L3": -12.73},
                    "18h": {"L0": 19.17, "L1": -31.64, "L2": -11.20, "L3": -8.18},
                },
                "story": "L0 ok → HOLD → L1/L2/L3 decay → tail/HARD_STOP",
                "forbid": "new UMM entry alpha this cycle",
                "analyze": [
                    "spread",
                    "inventory_age",
                    "inventory_proxy",
                    "ladder",
                    "side",
                    "regime",
                    "adverse_after_fill",
                ],
            },
            "Inventory_CTRL": {
                "verdict": "PROMISING",
                "examples": {
                    "19h": {"10s": 46.92, "20s": 40.36, "30s": 18.94},
                    "18h": {"10s": 76.70, "20s": 37.46, "30s": 17.90},
                },
                "forbid": "implement fixed 10s unwind rule",
                "next": (
                    "same eligible population CF @10/20/30/45/60/90s; "
                    "Ladder×Side×Regime OOS; no argmax adopt; ENFORCE=0"
                ),
            },
            "Arena": {
                "verdict": "VALIDATE_FROZEN",
                "at_19_18": {
                    "sum_bp": 65.79,
                    "SpreadCaptureMM": 77.70,
                    "MicroSpreadMM": 47.11,
                    "GridMM_1ac224": 25.61,
                    "InventorySkewMM": 20.02,
                },
                "note": "intraday peak ~+120 then giveback — no LIVE promote",
                "priority": [
                    "SpreadCaptureMM",
                    "MicroSpreadMM",
                    "GridMM strat_1ac224f3",
                    "InventorySkewMM",
                ],
                "mode": "FROZEN · DRY-RUN · NO AUTO TUNE",
            },
            "Adverse": {
                "verdict": "PROMISING",
                "integrity": "CSR-539 BLOCK",
                "at_19h_hi_signal": {
                    "low_adv": {"n": 11004, "wr": 68.2, "ev_bp": 0.45},
                    "high_adv": {"n": 9414, "wr": 23.0, "ev_bp": -1.57},
                    "r": -0.361,
                    "beta": -0.044,
                    "r2": 0.131,
                },
                "forbid": [
                    "Economic PASS",
                    "Council wire",
                    "Spread Gate wire",
                    "size adjust",
                    "LIVE",
                    "NULL→0",
                ],
                "audit_first": [
                    "score_source",
                    "score_version",
                    "missing",
                    "defaulted",
                    "capture provenance",
                    "run boundary",
                    "strategy source",
                ],
            },
            "FakeBO": {
                "verdict": "NEED_CF",
                "schema": "veto_effective True vs REDUNDANT both observed (good)",
                "kpi": "veto_value_bp on effective only",
                "cf_horizons": ["100ms", "1s", "3s", "10s", "30s", "strategy_exit"],
                "forbid": "judge by trigger count alone",
            },
            "Spread_Gate": {
                "verdict": "NEED_CF",
                "pass_rate_19h": 9.1,
                "pass_rate_24h": 8.3,
                "forbid": "loosen to hit 20–40% ideal band",
                "next": "rejected CF EV by toxic/spread/confidence/entry_halt",
            },
            "LIVE": {"verdict": "NO", "status": "OFF"},
            "CSR569_live_soak_design": {
                "status": "DESIGN_ONLY_REMAINS",
                "note": "GO2 not granted by this daily board",
            },
        },
        "next_cycle_directive": {
            "theme": "name causes for today's signals — do not add new strategy alphas",
            "P0": [
                "UMM inventory decay attribution (H0 entry vs H1 aging)",
                "Inventory CF 10..90s same eligible · no argmax · no ENFORCE",
                "PEG_v3 ablation A–E · Aging P0 · FakeLiq counts only",
                "CSR-539 Adverse integrity audit",
            ],
            "P1": [
                "FakeBO effective veto_value_bp CF",
                "Arena FROZEN validate order SpreadCapture→Micro→Grid→InvSkew",
            ],
            "P2": ["Spread Gate rejected-EV by reason"],
            "success_is": [
                "UMM loss attributed Entry/Hold/Exit",
                "PEG loss attributed Maker/Aging/BE3/Adaptive",
                "Adverse integrity proven",
                "FakeBO veto value in bp",
            ],
            "success_is_not": "today PnL went up",
            "ops_doc": "docs/ops/antigravity_research_directive_next_cycle_csr570.md",
        },
        "reporting_rules": [
            "final_action=HOLD never sole teacher",
            "teacher = candidate_action + decision_action + realized_pnl",
            "restart requires run_id + started_at + config_hash + strategy_version",
        ],
        "core": (
            "LIVE stays OFF. TF2BP CONTROL FROZEN. PEG_v3 REJECT→ablation. "
            "UMM P0=inventory/hold decay not new entry alpha. Arena MM FROZEN validate. "
            "Adverse promising but integrity-blocked. Next cycle names causes via DuckDB."
        ),
    }


def write_directive(lock: dict) -> Path:
    OPS.mkdir(parents=True, exist_ok=True)
    path = OPS / "antigravity_research_directive_next_cycle_csr570.md"
    path.write_text(
        """# Antigravity Research Directive / Next Cycle — CSR-570

**目的:** 新規アルファ追加ではなく、本日露出した
**UMM Inventory Decay / PEG Exit Friction / Adverse Integrity** の原因分解。

## GLOBAL LOCK

- WIRE=NO · LIVE=OFF · ENFORCE=0 · AUTO_APPLY=OFF
- FROZEN パラメータ自動変更禁止
- Economic PASS 自動発行禁止
- approved_weights 自動更新禁止
- `ENABLE_REAL_TRADING=false` 維持（CSR-569 DESIGN の GO2 なし）

## P0-1 UMM INVENTORY DECAY

新規 Entry Alpha 追加しない。

execution 単位で結合:
entry spread · side · inventory_age · inventory_proxy · hold_ladder · regime ·
adverse_at_entry · adverse_after_fill · MAE · HARD_STOP · realized_pnl

仮説:
- H0: 損失は Entry 品質のみ
- H1: Inventory Aging で EV 劣化→Tail/HS

L0/L1/L2/L3: N / EV / WinRate / MAE / HS率

## P0-2 INVENTORY COUNTERFACTUAL

同一 eligible で Actual vs 10/20/30/45/60/90s Would-Unwind。
**最大値採用禁止。** Regime×Side×Ladder · OOS 再現のみ次段階候補。ENFORCE 禁止。

## P0-3 PEG_v3 ABLATION

追加チューニング禁止。並列 SHADOW:

| Arm | Spec |
|-----|------|
| A | TF2BP Baseline |
| B | Maker Entry + Baseline Exit |
| C | Maker Entry + AgingGuard only |
| D | Maker Entry + BE3 only |
| E | Maker Entry + AdaptiveRatio only |

FakeLiquidity: eligible/trigger/would_skip のみ（経済評価は fire 後）。

主KPI: realized_bp · AE_1s · AE_3s · MAE · exit_reason · exit_age · CF_no_aging_bp

## P0-4 CSR-539 ADVERSE INTEGRITY

監査: score_source · score_version · missing · defaulted · run_id · strategy_id · capture provenance  
Integrity PASS 前: Council/Gate/Size/LIVE 使用禁止 · NULL→0 禁止

## P1 FAKE BREAKOUT VETO

`veto_effective=True` のみ主 CF。  
CF: 100ms/1s/3s/10s/30s/strategy_exit → **KPI=`veto_value_bp`**  
Trigger Count 単独判定禁止。

## P1 ARENA

優先: SpreadCaptureMM → MicroSpreadMM → GridMM 1ac224f3 → InventorySkewMM  
全 FROZEN · LIVE 昇格判定しない。

## P2 SPREAD GATE

通過率を目的関数にしない。reason 別 Rejected CF EV。緩和/強化は CF 後まで禁止。

## REPORTING

- final_action=HOLD 単独教師禁止
- teacher: candidate_action · decision_action · realized_pnl
- restart: run_id · started_at · config_hash · strategy_version

## SUCCESS（PnL増ではない）

1. UMM 損失を Entry/Hold/Exit に帰属
2. PEG 負けを Maker/Aging/BE3/Adaptive に帰属
3. Adverse integrity 証明
4. FakeBO veto 価値を bp 測定

満たすまで WIRE/ENFORCE/LIVE 禁止。
""",
        encoding="utf-8",
    )
    return path


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    lock = build()
    path = OUT / "2026-10-02_csr570_daily_board_next_cycle_directive_lock.json"
    path.write_text(json.dumps(lock, ensure_ascii=False, indent=2), encoding="utf-8")
    ops = write_directive(lock)
    print(json.dumps({
        "ok": True,
        "path": str(path),
        "ops": str(ops),
        "ENABLE_REAL_TRADING": False,
        "core": lock["core"],
    }, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
