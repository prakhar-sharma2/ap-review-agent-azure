#!/usr/bin/env bash
# Step 02 - deploy the three model deployments
# Usage (Cloud Shell, in the folder with 02-models.bicep):  bash 02-deploy-models.sh
set -euo pipefail
source ~/apreview.env

az deployment group create -g "$RG" -n models -f 02-models.bicep -p aiName="$AI_NAME" \
  --query "properties.provisioningState" -o tsv

sed -i '/^export \(REASONING_DEPLOYMENT\|AGENT_DEPLOYMENT\|EMBEDDING_DEPLOYMENT\)=/d' ~/apreview.env
cat >> ~/apreview.env <<EOF
export REASONING_DEPLOYMENT="gpt-5-mini"
export AGENT_DEPLOYMENT="gpt-4.1-mini"
export EMBEDDING_DEPLOYMENT="text-embedding-3-large"
EOF

echo "== Model deployments ========================================="
az cognitiveservices account deployment list -g "$RG" -n "$AI_NAME" \
  --query "[].{deployment:name, model:properties.model.name, version:properties.model.version, sku:sku.name, capacityK:sku.capacity, state:properties.provisioningState}" -o table
