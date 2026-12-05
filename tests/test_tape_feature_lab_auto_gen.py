# -*- coding: utf-8 -*-
"""Unit tests for tape_feature_lab auto feature discovery (Phase A/B)."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from scripts.research.tape_feature_lab.auto_gen.causal_assert import (
    CausalLeakError,
    assert_causal_spec,
    assert_series_causal,
)
from scripts.research.tape_feature_lab.auto_gen.dedup import (
    TOMBSTONE_FEAT_NAMES,
    filter_new_specs,
    is_duplicate,
)
from scripts.research.tape_feature_lab.auto_gen.generator import (
    MAX_NEW_SPECS_PER_RUN,
    generate_specs,
    iter_candidate_specs,
)
from scripts.research.tape_feature_lab.auto_gen.grammar import (
    ComboSpec,
    Gate,
    SpecGrammarError,
    ensure_hash,
    materialize_spec,
    validate_spec,
)
from scripts.research.tape_feature_lab.auto_gen.lifecycle import (
    FORWARD_PASS_PROMOTE,
    MAX_ACTIVE_AUTO,
    apply_stage1_lifecycle,
    apply_stage2_lifecycle,
    prune_active_to_cap,
)
from scripts.research.tape_feature_lab.auto_gen.registry import (
    append_promotion,
    list_active_specs,
    load_promotions,
    load_specs,
    upsert_specs,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk
from scripts.research.tape_feature_lab.primitives import compute_primitives
from scripts.research.tape_feature_lab.stage1_ic import (
    _auto_is_floor_ok,
    evaluate_feature_horizon,
)


def _synth_chunk(n: int = 4000, seed: int = 0) -> TapeChunk:
    rng = np.random.default_rng(seed)
    mid0 = 100.0
    rets = rng.normal(0, 0.0002, size=n)
    mid = mid0 * np.exp(np.cumsum(rets))
    spread = np.full(n, 1.0)
    skew = rng.normal(0, 1.0, size=n)
    bb = mid - 0.5
    ba = mid + 0.5
    wall = (1_700_000_000_000 + np.arange(n) * 200).astype(np.int64)
    buy_q = rng.random(n) * 0.05
    sell_q = rng.random(n) * 0.05
    return TapeChunk(
        wall_ms=wall,
        mid=mid,
        bb=bb,
        ba=ba,
        bb_sz=rng.random(n) + 0.1,
        ba_sz=rng.random(n) + 0.1,
        spread_bp=spread,
        micro_skew_bp=skew,
        bid_depth5=rng.random(n) * 5 + 1,
        ask_depth5=rng.random(n) * 5 + 1,
        print_buy_qty=buy_q,
        print_sell_qty=sell_q,
        print_buy_n=(buy_q > 0.01).astype(np.float64),
        print_sell_n=(sell_q > 0.01).astype(np.float64),
        path="synth",
        n=n,
        whale_buy_qty=buy_q * 0.1,
        whale_sell_qty=sell_q * 0.1,
        whale_buy_n=np.zeros(n),
        whale_sell_n=np.zeros(n),
        print_notional=mid * (buy_q + sell_q),
    )


def _good_spec(name: str = "auto_flow_spread_probe") -> ComboSpec:
    return ensure_hash(
        ComboSpec(
            name=name,
            gates=[
                Gate(prim="flow_imb_10s", op="gt", thr=0.2),
                Gate(prim="spread_bp", op="gt", thr=0.5),
            ],
            direction="signed",
            cooldown_s=5.0,
        )
    )


def test_primitives_shapes():
    chunk = _synth_chunk(500)
    prims = compute_primitives(chunk)
    assert "flow_imb_10s" in prims and "bb_z" in prims and "hour_sin" in prims
    for k, v in prims.items():
        assert len(v) == chunk.n, k


def test_heterogeneous_required():
    bad = ComboSpec(
        name="auto_samefam",
        gates=[
            Gate(prim="flow_imb_10s", op="gt", thr=0.2),
            Gate(prim="flow_imb_60s", op="gt", thr=0.2),
        ],
    )
    with pytest.raises(SpecGrammarError):
        validate_spec(bad)


def test_clone_suffix_name_banned():
    bad = ComboSpec(
        name="auto_flow_spread_15bp",
        gates=[
            Gate(prim="flow_imb_10s", op="gt", thr=0.2),
            Gate(prim="spread_bp", op="gt", thr=0.5),
        ],
    )
    with pytest.raises(SpecGrammarError):
        validate_spec(bad)


def test_causal_pass_on_good_spec():
    chunk = _synth_chunk(3000)
    assert_causal_spec(_good_spec(), chunk)


def test_intentional_leak_series_fails():
    chunk = _synth_chunk(800)

    def leaky(c: TapeChunk) -> np.ndarray:
        # classic look-ahead: use mid[t+1]
        out = np.zeros(c.n)
        out[:-1] = np.sign(c.mid[1:] - c.mid[:-1])
        return out

    with pytest.raises(CausalLeakError):
        assert_series_causal(leaky, chunk, name="leak_probe")


def test_dedup_tombstone_seeds(tmp_path: Path):
    reg = tmp_path / "auto_specs.jsonl"
    backlog = tmp_path / "backlog.md"
    backlog.write_text(
        "# Research Backlog — Tape Feature Discovery Queue\n\n## Queue\n\n"
        "- id=`TF_x` | status=`fail` | feat=`some_failed_feat` | note=`x`\n",
        encoding="utf-8",
    )
    # name collision with retired
    spec = _good_spec(name="auto_overheat_stall_rev_15bp_x")
    # bare name in tombstone list via blocked names: overheat_stall_rev_15bp
    # Our name doesn't match exactly; check TOMBSTONE membership used in collect
    assert "overheat_stall_rev_15bp" in TOMBSTONE_FEAT_NAMES
    assert "vwap_dev_rev" in TOMBSTONE_FEAT_NAMES

    dup_name = ComboSpec(
        name="auto_some_failed_feat",
        gates=[
            Gate(prim="flow_imb_10s", op="gt", thr=0.2),
            Gate(prim="l1_skew", op="gt", thr=0.1),
        ],
        direction="long",
    )
    ensure_hash(dup_name)
    blocked = is_duplicate(
        dup_name,
        backlog_path=backlog,
        registry_path=reg,
        scorecard_dir=tmp_path,
    )
    # bare name some_failed_feat is in queue as fail
    assert blocked[0] is True


def test_budget_max_5(tmp_path: Path):
    reg = tmp_path / "auto_specs.jsonl"
    backlog = tmp_path / "backlog.md"
    backlog.write_text(
        "# Research Backlog — Tape Feature Discovery Queue\n\n## Queue\n\n",
        encoding="utf-8",
    )
    accepted, _skipped = generate_specs(
        max_new=99,
        backlog_path=backlog,
        registry_path=reg,
        scorecard_dir=tmp_path,
    )
    assert len(accepted) <= MAX_NEW_SPECS_PER_RUN
    assert MAX_NEW_SPECS_PER_RUN == 5


def test_gate_structure_diversity_in_budget(tmp_path: Path):
    from scripts.research.tape_feature_lab.auto_gen.grammar import gates_structure_hash

    reg = tmp_path / "auto_specs.jsonl"
    backlog = tmp_path / "backlog.md"
    backlog.write_text(
        "# Research Backlog — Tape Feature Discovery Queue\n\n## Queue\n\n",
        encoding="utf-8",
    )
    accepted, _ = generate_specs(
        max_new=10,
        backlog_path=backlog,
        registry_path=reg,
        scorecard_dir=tmp_path,
    )
    hashes = [gates_structure_hash(s) for s in accepted]
    assert len(hashes) == len(set(hashes)), "direction/cooldown clones must not fill budget"


def test_is_floor_auto():
    # N=10 fails floor
    assert _auto_is_floor_ok({"N": 10, "leave_top3_net_bp": 1.0, "PF": 2.0}) is False
    # PF<=1.1 fails
    assert _auto_is_floor_ok({"N": 25, "leave_top3_net_bp": 1.0, "PF": 1.05}) is False
    # L3<=0 fails
    assert _auto_is_floor_ok({"N": 25, "leave_top3_net_bp": 0.0, "PF": 1.5}) is False
    assert _auto_is_floor_ok({"N": 25, "leave_top3_net_bp": 1.0, "PF": 1.5}) is True


def test_evaluate_auto_is_floor_blocks_pass():
    n = 400
    wall = (1_700_000_000_000 + np.arange(n) * 200).astype(np.int64)
    mid = 100 + np.linspace(0, 1, n)
    # Feature perfectly predicts next return sign → strong but tiny IS N possible
    feat = np.ones(n)
    # Force tiny IS trades by mostly zeros
    feat[:] = 0.0
    feat[10] = 1.0
    feat[n // 2 + 10] = 1.0
    ev = evaluate_feature_horizon(feat, mid, wall, 10, origin="auto")
    # With N tiny, auto must not pass even if OOS luck
    if int((ev["IS"] or {}).get("N") or 0) < 20:
        assert ev["OOS_pass"] is False or ev.get("is_floor_ok") is False


def test_lifecycle_reject_stage1(tmp_path: Path, monkeypatch):
    reg = tmp_path / "auto_specs.jsonl"
    monkeypatch.setattr(
        "scripts.research.tape_feature_lab.auto_gen.lifecycle.DEFAULT_REGISTRY_PATH",
        reg,
    )
    spec = _good_spec("auto_life_s1")
    upsert_specs([spec], path=reg)
    report = {
        "results": [
            {"feature": "auto_life_s1", "any_oos_pass": False},
            {"feature": "auto_life_s1", "any_oos_pass": False},
            {"feature": "auto_life_s1", "any_oos_pass": False},
        ]
    }
    # apply three times
    for _ in range(3):
        apply_stage1_lifecycle(
            {"results": [{"feature": "auto_life_s1", "any_oos_pass": False}]},
            registry_path=reg,
        )
    loaded = {s.name: s for s in load_specs(reg)}
    assert loaded["auto_life_s1"].status == "rejected"


def test_streak_promote_on_second_pass(tmp_path: Path):
    reg = tmp_path / "auto_specs.jsonl"
    promo = tmp_path / "promotions_pending.json"
    spec = _good_spec("auto_life_s2")
    upsert_specs([spec], path=reg)

    def s2_row(passed: bool, n: int = 40) -> dict:
        return {
            "feature": "auto_life_s2",
            "profile": "maker_patient",
            "horizon_s": 900,
            "OOS_pass": passed,
            "OOS": {"N": n, "median_bp": 1.0, "leave_top3_net_bp": 1.0, "PF": 2.0},
        }

    r1 = apply_stage2_lifecycle(
        {"run_id": "r1", "results": [s2_row(True)]},
        registry_path=reg,
        promotions_path=promo,
        promote_n=FORWARD_PASS_PROMOTE,
    )
    assert r1["promoted"] == 0
    assert load_promotions(promo) == []

    r2 = apply_stage2_lifecycle(
        {"run_id": "r2", "results": [s2_row(True)]},
        registry_path=reg,
        promotions_path=promo,
        promote_n=FORWARD_PASS_PROMOTE,
    )
    assert r2["promoted"] == 1
    pending = load_promotions(promo)
    assert len(pending) == 1
    assert pending[0]["state"] == "CANDIDATE_PROMOTED_FOR_REVIEW"
    assert pending[0]["AUTO_APPLY_LIVE"] is False


def test_active_cap_prune(tmp_path: Path):
    reg = tmp_path / "auto_specs.jsonl"
    specs = []
    for i in range(30):
        s = ComboSpec(
            name=f"auto_cap_flow_spread_{i}",
            gates=[
                Gate(prim="flow_imb_10s", op="gt", thr=0.2),
                Gate(prim="spread_bp", op="gt", thr=0.5),
            ],
            direction="long",
            cooldown_s=5.0,
            stage1_fail_streak=i,  # higher i → prefer reject
            created_run_id=f"20260101_{i:06d}",
        )
        ensure_hash(s)
        # unique hash by tweaking thr slightly via different cooldown letter in name only
        # structural hash may collide — force unique thr quant bins via gate thr
        s.gates = [
            Gate(prim="flow_imb_10s", op="gt", thr=0.2 + i * 0.05),
            Gate(prim="spread_bp", op="gt", thr=0.5),
        ]
        # frozen Gate in list — ComboSpec gates replaced; re-hash
        s.spec_hash = ""
        ensure_hash(s)
        specs.append(s)
    upsert_specs(specs, path=reg)
    assert MAX_ACTIVE_AUTO == 10
    n = prune_active_to_cap(registry_path=reg, cap=MAX_ACTIVE_AUTO)
    assert n >= 6
    kept = list_active_specs(reg)
    assert len(kept) <= MAX_ACTIVE_AUTO
    # High fail streaks must be rejected first (kept should be the lowest fails).
    assert max(s.stage1_fail_streak for s in kept) <= 9


def test_filter_batch_hash_dedup(tmp_path: Path):
    backlog = tmp_path / "b.md"
    backlog.write_text(
        "# Research Backlog — Tape Feature Discovery Queue\n\n## Queue\n\n",
        encoding="utf-8",
    )
    a = _good_spec("auto_a")
    b = _good_spec("auto_b")  # same structure → same hash
    # force same gates
    b.gates = list(a.gates)
    b.spec_hash = ""
    ensure_hash(b)
    a.spec_hash = ""
    ensure_hash(a)
    assert a.spec_hash == b.spec_hash
    accepted, skipped = filter_new_specs(
        [a, b],
        backlog_path=backlog,
        registry_path=tmp_path / "reg.jsonl",
        scorecard_dir=tmp_path,
    )
    assert len(accepted) == 1
    assert len(skipped) == 1


def test_materialize_idle_zero():
    chunk = _synth_chunk(200)
    prims = compute_primitives(chunk)
    arr = materialize_spec(_good_spec(), prims, chunk.wall_ms)
    assert arr.shape == (chunk.n,)
    assert np.all(np.isfinite(arr))


def _s1_row(name: str, l3: float, *, origin: str = "hand") -> dict:
    return {
        "feature": name,
        "origin": origin,
        "any_oos_pass": True,
        "horizons": [
            {
                "horizon_s": 900,
                "OOS_pass": True,
                "OOS": {"leave_top3_net_bp": l3, "N": 40, "median_bp": 1.0, "PF": 2.0},
            }
        ],
    }


def test_stage2_auto_slot_reservation():
    from scripts.research.tape_feature_lab.stage2_strategy import (
        AUTO_RESERVED_SLOTS,
        select_stage1_passers,
    )

    report = {
        "results": [
            _s1_row("hand_a", 100.0),
            _s1_row("hand_b", 90.0),
            _s1_row("hand_c", 80.0),
            _s1_row("hand_d", 70.0),
            _s1_row("hand_e", 60.0),
            _s1_row("hand_f", 50.0),
            _s1_row("auto_x", 200.0, origin="auto"),
            _s1_row("auto_y", 150.0, origin="auto"),
            _s1_row("auto_z", 10.0, origin="auto"),
        ]
    }
    got = select_stage1_passers(report, max_hyps=6, auto_reserved=AUTO_RESERVED_SLOTS)
    assert len(got) == 6
    origins = [g["origin"] for g in got]
    assert origins.count("auto") == 2
    assert origins.count("hand") == 4
    auto_names = [g["feature"] for g in got if g["origin"] == "auto"]
    assert auto_names == ["auto_x", "auto_y"]  # higher L3 first among auto

    # No auto → hand fills all
    hand_only = {
        "results": [_s1_row(f"h{i}", float(100 - i)) for i in range(8)]
    }
    got2 = select_stage1_passers(hand_only, max_hyps=6)
    assert len(got2) == 6
    assert all(g["origin"] == "hand" for g in got2)


def test_audit_force_cross_and_promo_live(tmp_path: Path):
    from scripts.research.audit_agent_work import (
        check_force_cross_constant,
        check_tape_feature_lab_scorecards,
    )

    root = Path(__file__).resolve().parents[1]
    fc = check_force_cross_constant(root)
    assert fc == [], fc

    out = tmp_path / "data" / "mm_research" / "tape_feature_lab"
    out.mkdir(parents=True)
    # fresh scorecard so TTL ok
    (out / "stage1_scorecard_phasec.json").write_text(
        json.dumps(
            {
                "governance": {
                    "WIRE": "NO",
                    "ENFORCE": 0,
                    "LIVE": "OFF",
                    "AUTO_APPLY_LIVE": False,
                },
                "n_features": 10,
                "peak_rss_mb": 100.0,
                "results": [],
            }
        ),
        encoding="utf-8",
    )
    (out / "promotions_pending.json").write_text(
        json.dumps(
            {
                "governance": {
                    "WIRE": "NO",
                    "LIVE": "OFF",
                    "AUTO_APPLY_LIVE": False,
                },
                "pending": [],
            }
        ),
        encoding="utf-8",
    )
    # Point checker at tmp by using a fake root layout
    fake_root = tmp_path
    (fake_root / "scripts" / "research" / "tape_feature_lab").mkdir(parents=True)
    (fake_root / "scripts" / "research" / "tape_feature_lab" / "stage1_ic.py").write_text(
        "FORCE_CROSS_SLIP_BP = -1.5\n", encoding="utf-8"
    )
    (fake_root / "scripts" / "research" / "tape_feature_lab" / "stage2_strategy.py").write_text(
        "from x import FORCE_CROSS_SLIP_BP\n", encoding="utf-8"
    )
    v = check_tape_feature_lab_scorecards(fake_root)
    assert v == [], v
