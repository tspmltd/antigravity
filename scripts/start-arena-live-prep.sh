#!/usr/bin/env bash
# Arena LIVE-prep allowlist starter — CSR-573
# Pins SpreadCapture + MicroSpread only. Default DRY_RUN=1. Never flips .env.
set -euo pipefail

AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
DRY_RUN="${DRY_RUN:-1}"
ALLOW="$AG/configs/live_prep_arena_allowlist_csr573.txt"
CAPS="$AG/configs/live_prep_caps_csr573.json"
GO_MARK="$AG/data/GO_MICRO_ARENA.flag"

mkdir -p "$AG/logs" "$AG/data"

cat > "$ALLOW" <<'EOF'
strat_cbcd5aed
strat_4d3f2c9f
EOF

echo "Arena LIVE-prep allowlist written: $ALLOW"
echo "  - strat_cbcd5aed SpreadCaptureMM"
echo "  - strat_4d3f2c9f MicroSpreadMM"
echo "Caps: $CAPS"
echo "Current shared arena dryrun may keep other IDs for research — LIVE prep process must use allowlist only."

if [[ "$DRY_RUN" != "0" ]]; then
  echo "DRY_RUN=1 — no real orders. Scorecard: live_prep_scorecard_csr573.py"
  exit 0
fi

if [[ ! -f "$GO_MARK" ]]; then
  echo "REFUSE: $GO_MARK missing." >&2
  exit 2
fi
if [[ "${CONFIRM_GO_MICRO:-}" != "ARENA" ]]; then
  echo "REFUSE: set CONFIRM_GO_MICRO=ARENA after checklist green." >&2
  exit 2
fi
if [[ "${ENABLE_REAL_TRADING:-false}" != "true" ]]; then
  echo "REFUSE: ENABLE_REAL_TRADING is not true (do not set it from this script)." >&2
  exit 2
fi

echo "REFUSE_RUNTIME: arena micro LIVE binary path not wired yet (CSR-573 prep week)." >&2
exit 3
