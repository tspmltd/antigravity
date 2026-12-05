#!/usr/bin/env bash
# Start TF2BP_PEG2 Paper Trading Trial Only.
# Never touches LIVE. Never starts live execution. Never touches watchdog.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

mkdir -p "$DIR/logs" "$DIR/data" "$DIR/data/mm_research"

echo "========================================================"
echo " Starting TF2BP_PEG2 Paper Trading Deployment"
echo "  Strategy: TF2BP Baseline + PEG2-B (CANCEL_AND_WAIT)"
echo "  Mode: PAPER_TRADING_ONLY (Virtual execution)"
echo "========================================================"

systemctl --user daemon-reload
systemctl --user restart tf2bp-peg2-paper.service

sleep 2
systemctl --user status tf2bp-peg2-paper.service --no-pager

echo ""
echo "✅ Deployed and active via systemd (tf2bp-peg2-paper.service)"
echo "  Logs: $DIR/logs/paper_tf2bp_peg2.log"
echo "  State: $DIR/data/paper_tf2bp_peg2_state.json"
echo "  Audit: $DIR/data/mm_research/paper_audit_peg2.jsonl"
