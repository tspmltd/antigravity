"""
CSR-540 — Discovery ↔ Evolution 共有実験スキーマ + provenance.

Unknown禁止・メトリクスキー固定・hash/retry_reason・novelty監査。
Stage 0–5 と experiment_type は研究ロック用定数（LIVE昇格は別ゲート）。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

# --- Stage hierarchy (lock; promotion only after Economic PASS + Human) ---
STAGE_IDEA = 0
STAGE_SANITY_BT = 1
STAGE_COST_AWARE_BT = 2
STAGE_OOS = 3
STAGE_MICRO_ADVERSE_CF = 4
STAGE_OBSERVATION = 5

EXPERIMENT_TYPES = (
    "FULL_STRATEGY",
    "FEATURE",
    "VETO",
    "EXIT",
    "EXECUTION",
)

RETRY_REASONS = (
    "NEW_DATA",
    "NEW_FEATURE",
    "NEW_REGIME",
    "NEW_EXIT",
    "NEW_COST_MODEL",
    "PARAM_REFINEMENT",
)

# Fixed metric keys shared by Discovery Discord + Evolution cycle report
METRIC_KEYS = (
    "strategy_id",
    "strategy_name",
    "theme",
    "cycle",
    "trades",
    "wins",
    "win_rate",
    "gross_pnl",
    "net_pnl",
    "pf",
    "sharpe",
    "mdd",
    "reject_reason",
)

DEFAULT_LEDGER = Path("logs/discovery_experiment_ledger.jsonl")


def _sha16(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()[:16]


def code_hash(code: str) -> str:
    return _sha16((code or "").strip())


def parameter_hash(params: Optional[Dict[str, Any]]) -> str:
    if not params:
        return _sha16("{}")
    return _sha16(json.dumps(params, sort_keys=True, default=str))


def dataset_hash(df_fingerprint: Any) -> str:
    """Stable short hash from OHLC frame or precomputed fingerprint string."""
    if df_fingerprint is None:
        return _sha16("empty")
    if isinstance(df_fingerprint, str):
        return _sha16(df_fingerprint)
    try:
        n = len(df_fingerprint)
        if n == 0:
            return _sha16("empty")
        close = df_fingerprint["close"] if "close" in df_fingerprint.columns else None
        if close is None:
            return _sha16(f"n={n}")
        c0 = float(close.iloc[0])
        c1 = float(close.iloc[-1])
        cm = float(close.mean())
        return _sha16(f"n={n}|c0={c0:.8f}|c1={c1:.8f}|cm={cm:.8f}")
    except Exception:
        return _sha16(str(type(df_fingerprint)))


def signal_hash(signals: Sequence[Any]) -> str:
    if signals is None:
        return _sha16("none")
    try:
        # Keep cheap: length + first/last 32 ints
        seq = [int(x) for x in list(signals)[:32]]
        tail = [int(x) for x in list(signals)[-32:]] if len(list(signals)) > 32 else []
        return _sha16(json.dumps({"n": len(list(signals)), "h": seq, "t": tail}))
    except Exception:
        return _sha16(str(signals)[:200])


def trade_sequence_hash(trades: Optional[Sequence[Dict[str, Any]]]) -> str:
    if not trades:
        return _sha16("no_trades")
    rows = []
    for t in trades:
        rows.append(
            {
                "et": str(t.get("entry_time", "")),
                "xt": str(t.get("exit_time", "")),
                "side": t.get("side", t.get("direction", "")),
                "ep": round(float(t.get("entry_price", 0) or 0), 2),
                "xp": round(float(t.get("exit_price", 0) or 0), 2),
                "pnl": round(float(t.get("pnl", 0) or 0), 4),
            }
        )
    return _sha16(json.dumps(rows, sort_keys=True, default=str))


def extract_metrics(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Normalize engine metrics → Evolution/Discovery shared fields."""
    m = raw or {}
    trades = int(m.get("total_trades", m.get("trades", 0)) or 0)
    wins = int(m.get("winning_trades", m.get("wins", 0)) or 0)
    # Prefer win_rate_pct (engine); never treat missing as 0 silently in callers
    if "win_rate_pct" in m:
        win_rate = float(m["win_rate_pct"])
    elif "win_rate" in m:
        wr = float(m["win_rate"])
        win_rate = wr * 100.0 if wr <= 1.0 else wr
    else:
        win_rate = 0.0
    net = float(m.get("total_pnl_jpy", m.get("net_pnl", m.get("total_pnl", 0.0))) or 0.0)
    gross = float(m.get("gross_pnl", net) or net)
    return {
        "trades": trades,
        "wins": wins,
        "win_rate": round(win_rate, 2),
        "gross_pnl": round(gross, 1),
        "net_pnl": round(net, 1),
        "pf": round(float(m.get("profit_factor", m.get("pf", 0.0)) or 0.0), 2),
        "sharpe": round(float(m.get("sharpe_ratio", m.get("sharpe", 0.0)) or 0.0), 2),
        "mdd": round(float(m.get("max_drawdown_pct", m.get("mdd", 0.0)) or 0.0), 2),
    }


def build_experiment_record(
    *,
    strategy_id: str,
    strategy_name: str,
    theme: str,
    cycle: Optional[int],
    final_status: str,
    metrics_raw: Optional[Dict[str, Any]],
    reject_reasons: Optional[List[str]] = None,
    code: str = "",
    parameters: Optional[Dict[str, Any]] = None,
    dataset_fp: Any = None,
    trades: Optional[Sequence[Dict[str, Any]]] = None,
    signals: Optional[Sequence[Any]] = None,
    experiment_type: str = "FULL_STRATEGY",
    stage: int = STAGE_SANITY_BT,
    retry_reason: Optional[str] = None,
    commission_rate: float = 0.0,
    slippage_rate: float = 0.0,
    timeframe: str = "1m",
    symbol: str = "FX_BTC_JPY",
) -> Dict[str, Any]:
    name = (strategy_name or "").strip() or strategy_id or "UNNAMED"
    if name.upper() == "UNKNOWN":
        name = strategy_id or "UNNAMED"
    metrics = extract_metrics(metrics_raw)
    ch = code_hash(code)
    ph = parameter_hash(parameters)
    dh = dataset_hash(dataset_fp)
    th = trade_sequence_hash(trades)
    sh = signal_hash(signals) if signals is not None else _sha16("no_signal")
    reasons = list(reject_reasons or [])
    if final_status not in ("APPROVED", "PASS") and not reasons:
        reasons = ["CRITERIA_FAIL"]
    return {
        "schema_version": "csr540_v1",
        "ts_unix": int(time.time()),
        "strategy_id": strategy_id,
        "strategy_name": name,
        "theme": theme or "",
        "cycle": cycle,
        "final_status": final_status,
        "experiment_type": experiment_type if experiment_type in EXPERIMENT_TYPES else "FULL_STRATEGY",
        "stage": int(stage),
        "retry_reason": retry_reason,
        "commission_rate": float(commission_rate),
        "slippage_rate": float(slippage_rate),
        "timeframe": timeframe,
        "symbol": symbol,
        "code_hash": ch,
        "parameter_hash": ph,
        "dataset_hash": dh,
        "trade_sequence_hash": th,
        "signal_hash": sh,
        # Full provenance identity (includes dataset)
        "fingerprint": _sha16(f"{ch}|{ph}|{dh}"),
        # Novelty identity: same code+params without retry_reason → skip budget
        # (NEW_DATA / NEW_COST_MODEL / … explicitly re-opens exploration)
        "strategy_fingerprint": _sha16(f"{ch}|{ph}"),
        "reject_reason": reasons,
        **metrics,
    }


def format_evolution_line(rec: Dict[str, Any]) -> str:
    status = rec.get("final_status", "UNKNOWN")
    badge = "✅ 合格 (採用)" if status in ("APPROVED", "PASS") else "🛡️ 不合格 (安全ブロック)"
    name = rec.get("strategy_name") or rec.get("strategy_id") or "UNNAMED"
    sr = float(rec.get("sharpe", 0.0) or 0.0)
    wr = float(rec.get("win_rate", 0.0) or 0.0)
    pnl = float(rec.get("net_pnl", 0.0) or 0.0)
    trades = int(rec.get("trades", 0) or 0)
    pf = float(rec.get("pf", 0.0) or 0.0)
    return (
        f"• **{name}**: {badge} | trades=`{trades}` | SR: `{sr:.2f}` | "
        f"PF: `{pf:.2f}` | 勝率: `{wr:.1f}%` | 損益: `{pnl:+,.0f}円`"
    )


class ExperimentLedger:
    """Append-only JSONL for Research Librarian / novelty audits."""

    def __init__(self, path: Optional[os.PathLike] = None):
        self.path = Path(path) if path else DEFAULT_LEDGER
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, record: Dict[str, Any]) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def recent(self, limit: int = 500) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()
        out: List[Dict[str, Any]] = []
        for line in lines[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def find_duplicate_trade_streams(self, trade_hash: str, within: int = 200) -> List[Dict[str, Any]]:
        if not trade_hash or trade_hash == _sha16("no_trades"):
            return []
        hits = []
        for r in self.recent(within):
            if r.get("trade_sequence_hash") == trade_hash:
                hits.append(r)
        return hits

    def should_skip_novelty(
        self,
        strategy_fingerprint: str,
        retry_reason: Optional[str],
        within: int = 300,
        dataset_hash_now: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Same code+params:
        - explicit retry_reason → allow
        - dataset_hash changed → allow as NEW_DATA (re-validation OK, must be logged)
        - else → skip budget
        """
        if retry_reason and retry_reason in RETRY_REASONS:
            return {"skip": False, "reason": "retry_allowed", "auto_retry_reason": retry_reason, "prior": None}
        for r in reversed(self.recent(within)):
            prior_fp = r.get("strategy_fingerprint") or r.get("fingerprint")
            if prior_fp != strategy_fingerprint:
                continue
            prior = {
                "strategy_id": r.get("strategy_id"),
                "strategy_name": r.get("strategy_name"),
                "cycle": r.get("cycle"),
                "final_status": r.get("final_status"),
                "sharpe": r.get("sharpe"),
                "dataset_hash": r.get("dataset_hash"),
                "retry_needed": "NEW_DATA|NEW_FEATURE|NEW_REGIME|NEW_EXIT|NEW_COST_MODEL|PARAM_REFINEMENT",
            }
            if dataset_hash_now and r.get("dataset_hash") and r.get("dataset_hash") != dataset_hash_now:
                return {
                    "skip": False,
                    "reason": "auto_NEW_DATA",
                    "auto_retry_reason": "NEW_DATA",
                    "prior": prior,
                }
            return {
                "skip": True,
                "reason": "NOVELTY_BLOCK_SAME_STRATEGY",
                "auto_retry_reason": None,
                "prior": prior,
            }
        return {"skip": False, "reason": "new_strategy_fingerprint", "auto_retry_reason": None, "prior": None}
