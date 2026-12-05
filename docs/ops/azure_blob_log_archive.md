# Azure VM → ログ圧縮 → Blob 保存

## 目的

BOT / dryrun / feeder を Azure VM で動かしたログを、定期的に圧縮して **Azure Blob** に退避する。

## 前提（重要）

1. VM に **system-assigned Managed Identity** が有効
2. 対象ストレージに **データ面 RBAC** が付いていること  
   - アップロード: `Storage Blob Data Contributor`  
   - 参照のみ: `Storage Blob Data Reader`
3. Azure の `Contributor`（コントロール面）だけでは **足りない**  
   → 症状: `トークン取得成功` + HTTP 403  
   `This request is not authorized to perform this operation using this permission.`

この VM の MI object id（参考）: `996d0339-61ea-4b61-af8e-40332f31fe02`  
VM: `vm-gapcore-jpe-01`

### RBAC 付与例（ローカル Azure CLI / Cloud Shell）

```bash
# ストレージアカウントのリソースIDを取得してから:
az role assignment create \
  --assignee-object-id 996d0339-61ea-4b61-af8e-40332f31fe02 \
  --assignee-principal-type ServicePrincipal \
  --role "Storage Blob Data Contributor" \
  --scope /subscriptions/<SUB>/resourceGroups/<RG>/providers/Microsoft.Storage/storageAccounts/<ACCOUNT>
```

反映まで数分かかることがある。

## 使い方

```bash
cp scripts/archive_logs_to_azure_blob.env.example scripts/archive_logs_to_azure_blob.env
# edit AZURE_STORAGE_ACCOUNT / AZURE_BLOB_CONTAINER

# 1) ログを圧縮してアップロード
./scripts/run-archive-logs-to-azure-blob.sh

# 2) 既にある分割アーカイブをまとめてアップロード
./scripts/run-archive-logs-to-azure-blob.sh \
  --upload-dir /home/azureuser/gapcore-backups/local-download/archives

# 3) dry-run
./scripts/run-archive-logs-to-azure-blob.sh --dry-run --account <ACCOUNT>
```

成功時は `BLOB_URL=...` を出力する。ローカル削除は明示指定時のみ:

```bash
DELETE_LOCAL_AFTER_OK=1 ./scripts/run-archive-logs-to-azure-blob.sh
```

## 推奨運用

| 段階 | 内容 |
|------|------|
| 日常 | BOT/Feeder は従来どおり VM で稼働 |
| 日次/週次 | 本スクリプトで logs を zstd 圧縮 → Blob |
| 大容量 DATA | 既存 `gapcore-backups/local-download/archives` を `--upload-dir` で退避 |
| 削除 | Blob 検証後にだけローカル削除（既定は残す） |

## 依存

- venv: `/home/azureuser/gapcore-backups/azure-blob-venv`（`azure-identity` / `azure-storage-blob`）
- `tar` / `zstd`
