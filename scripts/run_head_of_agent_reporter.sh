#!/usr/bin/env bash
# Head of Agent Scheduled Discord Reporter (18:00 JST Daily / Sunday Weekly)
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

mkdir -p "$DIR/logs" "$DIR/data/mm_research/head_of_agent"

LOG_FILE="$DIR/logs/head_of_agent.log"
ARGS=("$@")
if [[ ${#ARGS[@]} -eq 0 ]]; then
  ARGS=("--auto")
fi

echo "==========================================================" >> "$LOG_FILE"
echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] Starting Head of Agent Reporter (${ARGS[*]})..." >> "$LOG_FILE"

"$DIR/venv/bin/python3" -u -m antigravity.quant_pipeline.head_of_agent "${ARGS[@]}" >> "$LOG_FILE" 2>&1

echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] Head of Agent Reporter completed." >> "$LOG_FILE"
