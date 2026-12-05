#!/usr/bin/env bash
# Install the WOBIMM LIVE user unit. Does NOT start LIVE.
# Crash recovery is Restart=on-failure. Operator STOP/GO-missing exits 0.
set -euo pipefail
AG="${ANTIGRAVITY_ROOT:-/home/azureuser/antigravity}"
UNIT_SRC="$AG/scripts/systemd/agy-wobimm-live.service"
UNIT_DST="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/agy-wobimm-live.service"

mkdir -p "$(dirname "$UNIT_DST")"
cp "$UNIT_SRC" "$UNIT_DST"
systemctl --user daemon-reload
systemctl --user enable agy-wobimm-live.service
echo "installed $UNIT_DST (enabled, not started)"
echo "LIVE start requires data/wobimm-live.env with CONFIRM_GO=WOBIMM_LIVE and ENABLE_REAL_TRADING=true"
echo "then: systemctl --user start agy-wobimm-live.service"
