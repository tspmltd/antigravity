#!/usr/bin/env bash
# Feeder/antigravity PEG-only research cycle → RESEARCH Discord; PASS → PROMOTE.
# WIRE=NO LIVE=OFF. Does not stop feeder/RT100/Alpha.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
PY="${PY:-$ROOT/venv/bin/python3}"
LOG="${LOG:-$ROOT/logs/ops/agy-peg-research.log}"
LOCK="${LOCK:-$ROOT/logs/ops/agy-peg-research.lock}"
OUT="${AGY_PEG_OUT:-$ROOT/data/research/peg_research_agent}"
mkdir -p "$ROOT/logs/ops" "$OUT"
# shellcheck disable=SC1091
if [[ -f "$ROOT/.env" ]]; then set -a; # shellcheck disable=SC1090
	source "$ROOT/.env"; set +a; fi
export WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY=OFF AUTO_APPLY_LIVE=False
export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
exec 9>"$LOCK"
if ! flock -n 9; then
	echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] SKIP locked" | tee -a "$LOG"
	exit 0
fi
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] peg-research START" | tee -a "$LOG"
set +e
nice -n 19 ionice -c3 "$PY" -u "$ROOT/scripts/research/agy_peg_research_agent.py" \
	--out-dir "$OUT" >>"$LOG" 2>&1
ec=$?
set -e
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] peg-research END exit=$ec" | tee -a "$LOG"
exit "$ec"
