#!/usr/bin/env bash
set -euo pipefail

echo "Stopping TF2BP_PEG2 Paper Trading Trial..."
systemctl --user stop tf2bp-peg2-paper.service || true

# バックアップでプロセス検索停止
for pid in $(pgrep -f 'antigravity.quant_pipeline.run_paper_tf2bp_peg2' || true); do
    echo "Stopping leftover paper pid=$pid"
    kill "$pid" 2>/dev/null || true
done

echo "✅ Stopped successfully."
