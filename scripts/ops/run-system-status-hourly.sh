#!/usr/bin/env bash
# Hourly system status (CPU/MEM/DISK/PIDs Feeder+Alpha) → Discord ALERT.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
PY="${PY:-$ROOT/venv/bin/python3}"
LOG="${LOG:-$ROOT/logs/ops/system-status-hourly.log}"
mkdir -p "$ROOT/logs/ops"
# shellcheck disable=SC1091
if [[ -f "$ROOT/.env" ]]; then set -a; # shellcheck disable=SC1090
	source "$ROOT/.env"; set +a; fi
# Prefer canonical ALERT webhook from Alpha discord.env if present
if [[ -f /home/azureuser/gapcore-platform-alpha/scripts/ops/discord.env ]]; then
	# shellcheck disable=SC1091
	set -a
	# shellcheck disable=SC1090
	source /home/azureuser/gapcore-platform-alpha/scripts/ops/discord.env
	set +a
fi
export WIRE=NO LIVE=OFF AUTO_APPLY_LIVE=False
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] sys-hourly START" | tee -a "$LOG"
nice -n 19 ionice -c3 "$PY" -u "$ROOT/scripts/research/system_status_hourly_digest.py" \
	"$@" >>"$LOG" 2>&1
ec=$?
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] sys-hourly END exit=$ec" | tee -a "$LOG"
exit "$ec"
