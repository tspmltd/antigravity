#!/usr/bin/env bash
# Hourly WATCH audit → Discord WATCH (157067…). WIRE=NO.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
PY="${PY:-$ROOT/venv/bin/python3}"
LOG="${LOG:-$ROOT/logs/ops/watch-audit-hourly.log}"
mkdir -p "$ROOT/logs/ops"
# shellcheck disable=SC1091
if [[ -f "$ROOT/.env" ]]; then set -a; # shellcheck disable=SC1090
	source "$ROOT/.env"; set +a; fi
export WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
export PYTHONPATH="/home/azureuser/gapcore-platform-alpha/python:${PYTHONPATH:-}"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] watch-hourly START" | tee -a "$LOG"
nice -n 19 ionice -c3 "$PY" -u "$ROOT/scripts/research/watch_audit_hourly_digest.py" \
	"$@" >>"$LOG" 2>&1
ec=$?
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] watch-hourly END exit=$ec" | tee -a "$LOG"
exit "$ec"
