#!/usr/bin/env bash
# CSR-574 sequential micro soak launcher.
# Default DRY_RUN. Real: ENABLE_REAL_TRADING=true CONFIRM_GO=MICRO574 DRY_RUN=0
set -euo pipefail
AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
cd "$AG"
DRY_RUN="${DRY_RUN:-1}"
PY="$AG/venv/bin/python3"
LOG="$AG/logs/micro_live_soak_csr574.log"
mkdir -p "$AG/logs" "$AG/data"

ARGS=( -u -m antigravity.quant_pipeline.run_micro_live_soak_csr574 )
if [[ "${SMOKE:-0}" == "1" ]]; then
  ARGS+=( --smoke )
fi
if [[ -n "${ONLY:-}" ]]; then
  ARGS+=( --only "$ONLY" )
fi

if [[ "$DRY_RUN" != "0" ]]; then
  export ENABLE_REAL_TRADING=false
  echo "DRY_RUN micro soak → $LOG"
  exec "$PY" "${ARGS[@]}" >>"$LOG" 2>&1
fi

if [[ "${ENABLE_REAL_TRADING:-false}" != "true" ]]; then
  echo "REFUSE: set ENABLE_REAL_TRADING=true in env for real soak" >&2
  exit 2
fi
if [[ "${CONFIRM_GO:-}" != "MICRO574" ]]; then
  echo "REFUSE: CONFIRM_GO=MICRO574 required" >&2
  exit 2
fi
echo "REAL micro soak → $LOG"
exec "$PY" "${ARGS[@]}" --real --confirm-go MICRO574 >>"$LOG" 2>&1
