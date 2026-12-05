#!/usr/bin/env bash
# =========================================================================
# Self-Improving MLOps Pipeline Cycle Orchestrator
# Executes:
#   1. Feature Lake Parquet Generation (Raw Ticks + Executions)
#   2. LightGBM Classifier Training & Feature Importance (Gain & Split)
#   3. Model Distillation into Fast Production LUT Rules
#   4. Live/Dryrun Ledger Feedback & Tail Attribution
#   5. Discord Webhook Report Delivery
# =========================================================================

set -euo pipefail

ROOT_DIR="/home/azureuser/antigravity"
PYTHON="${ROOT_DIR}/venv/bin/python3"
DATE_TARGET="${1:-2026-11-11}"

LOG_DIR="${ROOT_DIR}/logs/mlops"
mkdir -p "${LOG_DIR}"
LOG_FILE="${LOG_DIR}/mlops_cycle_${DATE_TARGET}.log"

echo "=================================================================" | tee -a "${LOG_FILE}"
echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] STARTING SELF-IMPROVING MLOps CYCLE (date=${DATE_TARGET})" | tee -a "${LOG_FILE}"
echo "=================================================================" | tee -a "${LOG_FILE}"

export PYTHONPATH="${ROOT_DIR}"

# Step 1: Feature Lake Builder
echo "--> [Step 1/5] Building Feature Lake Parquet for ${DATE_TARGET}..." | tee -a "${LOG_FILE}"
"${PYTHON}" -u "${ROOT_DIR}/scripts/ml_pipeline/build_feature_lake.py" \
    --date "${DATE_TARGET}" \
    --out-dir "${ROOT_DIR}/data/ml_spine/feature_lake" \
    >> "${LOG_FILE}" 2>&1

# Step 2: Model Training & Feature Importance
echo "--> [Step 2/5] Training LightGBM Model & Extracting Feature Rankings..." | tee -a "${LOG_FILE}"
"${PYTHON}" -u "${ROOT_DIR}/scripts/ml_pipeline/train_self_improving_model.py" \
    --parquet "${ROOT_DIR}/data/ml_spine/feature_lake/features_date=${DATE_TARGET}.parquet" \
    --out-dir "${ROOT_DIR}/data/ml_spine/models" \
    >> "${LOG_FILE}" 2>&1

# Step 3: Model Distillation to Fast LUT Rules
echo "--> [Step 3/5] Distilling Decision Forest into Ultra-fast Production LUT..." | tee -a "${LOG_FILE}"
"${PYTHON}" -u "${ROOT_DIR}/scripts/ml_pipeline/distill_model_to_rules.py" \
    --model "${ROOT_DIR}/data/ml_spine/models/lgb_adverse_detector.txt" \
    --out "${ROOT_DIR}/data/ml_spine/models/distilled_rules_lut.json" \
    >> "${LOG_FILE}" 2>&1

# Step 4: Ledger Feedback Analysis
echo "--> [Step 4/5] Evaluating Real-time Ledger Feedback & Tail Interventions..." | tee -a "${LOG_FILE}"
"${PYTHON}" -u "${ROOT_DIR}/scripts/ml_pipeline/feedback_ledger_evaluator.py" \
    --ledger "${ROOT_DIR}/data/mm_research/unified_dryrun/unified_ledger.jsonl" \
    --out "${ROOT_DIR}/data/ml_spine/models/ledger_feedback_summary.json" \
    >> "${LOG_FILE}" 2>&1

# Step 5: Deliver Discord Report
echo "--> [Step 5/5] Sending MLOps Discovery Summary to Discord..." | tee -a "${LOG_FILE}"
"${PYTHON}" -u "${ROOT_DIR}/scripts/ml_pipeline/notify_mlops_discord.py" \
    >> "${LOG_FILE}" 2>&1

echo "=================================================================" | tee -a "${LOG_FILE}"
echo "[$(date '+%Y-%m-%d %H:%M:%S %Z')] MLOps SELF-IMPROVEMENT CYCLE COMPLETED SUCCESSFULLY!" | tee -a "${LOG_FILE}"
echo "=================================================================" | tee -a "${LOG_FILE}"
