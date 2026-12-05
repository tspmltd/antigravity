#!/usr/bin/env bash
# Push Feeder mirror to 2017 MacBook (Local-1).
# Requires: SSH reachability + rsync on both sides.
#
#   MAC_HOST=user@macbook.local \
#   MAC_MIRROR_DIR=~/agy/feeder_mirror \
#     ./scripts/ops/market_mirror_push.sh
#
# Or pull FROM Mac (often easier behind NAT):
#   rsync -avz azureuser@AZURE:/home/azureuser/antigravity/data/feeder_mirror/ ~/agy/feeder_mirror/
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SRC="${FEEDER_MIRROR_DIR:-$DIR/data/feeder_mirror}"
MAC_HOST="${MAC_HOST:-}"
MAC_MIRROR_DIR="${MAC_MIRROR_DIR:-~/agy/feeder_mirror}"

# refresh local export first
"$DIR/venv/bin/python3" -m scripts.ops.market_mirror_export --once >/dev/null

if [[ -z "$MAC_HOST" ]]; then
  echo "mirror ready at: $SRC"
  echo "On Mac, pull with:"
  echo "  mkdir -p $MAC_MIRROR_DIR"
  echo "  rsync -avz --delete azureuser@<AZURE_HOST>:$SRC/ $MAC_MIRROR_DIR/"
  echo "Then:"
  echo "  export AGENT_MARKET_ROOT=$MAC_MIRROR_DIR"
  echo "  python3 -m scripts.ops.local_agent_market_smoke"
  exit 0
fi

rsync -avz --delete "$SRC/" "${MAC_HOST}:${MAC_MIRROR_DIR}/"
echo "pushed $SRC -> ${MAC_HOST}:${MAC_MIRROR_DIR}"
