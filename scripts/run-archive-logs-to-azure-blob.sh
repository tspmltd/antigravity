#!/usr/bin/env bash
# Compress bot logs and upload to Azure Blob via VM Managed Identity.
set -euo pipefail
ROOT=/home/azureuser/antigravity
ENV_FILE="${AZURE_BLOB_ENV_FILE:-$ROOT/scripts/archive_logs_to_azure_blob.env}"
if [[ -f "$ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  set -a
  source "$ENV_FILE"
  set +a
fi
exec "$ROOT/scripts/archive_logs_to_azure_blob.py" "$@"
