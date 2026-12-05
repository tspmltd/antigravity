#!/usr/bin/env bash
set -euo pipefail
ROOT=/home/azureuser/antigravity
PY=/home/azureuser/gapcore-backups/azure-blob-venv/bin/python
ENV_FILE="${AZURE_BLOB_ENV_FILE:-$ROOT/scripts/archive_logs_to_azure_blob.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi
exec "$PY" "$ROOT/scripts/archive_logs_to_azure_blob.py" "$@"
