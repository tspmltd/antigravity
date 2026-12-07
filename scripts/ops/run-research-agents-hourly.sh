#!/usr/bin/env bash
# Hourly R&D agent status → DISCORD RESEARCH (157893…). WIRE=NO.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
PY="${PY:-$ROOT/venv/bin/python3}"
LOG="${LOG:-$ROOT/logs/ops/research-agents-hourly.log}"
mkdir -p "$ROOT/logs/ops"
# shellcheck disable=SC1091
if [[ -f "$ROOT/.env" ]]; then set -a; # shellcheck disable=SC1090
	source "$ROOT/.env"; set +a; fi
export WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] rd-hourly START" | tee -a "$LOG"
nice -n 19 ionice -c3 "$PY" -u "$ROOT/scripts/research/research_agents_hourly_digest.py" \
	"$@" >>"$LOG" 2>&1
ec=$?
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] rd-hourly END exit=$ec" | tee -a "$LOG"
exit "$ec"
