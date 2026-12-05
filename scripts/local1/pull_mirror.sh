#!/usr/bin/env bash
# Local-1 Mac: pull Feeder mirror from Azure, then smoke.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck disable=SC1091
[[ -f "$ROOT/scripts/local1/env.local1" ]] && source "$ROOT/scripts/local1/env.local1"

AZURE_HOST="${AZURE_HOST:?set AZURE_HOST=azureuser@host}"
AZURE_MIRROR="${AZURE_MIRROR:-/home/azureuser/antigravity/data/feeder_mirror}"
AGENT_MARKET_ROOT="${AGENT_MARKET_ROOT:-$HOME/agy/feeder_mirror}"

mkdir -p "$AGENT_MARKET_ROOT"
rsync -avz --delete "${AZURE_HOST}:${AZURE_MIRROR}/" "${AGENT_MARKET_ROOT}/"
export AGENT_MARKET_ROOT
echo "AGENT_MARKET_ROOT=$AGENT_MARKET_ROOT"
cd "$ROOT"
python3 -m scripts.ops.local_agent_market_smoke
