#!/usr/bin/env bash
# Step 01 - deploy core resources (Foundry resource + project, Storage, AI Search, budget)
# Usage (Cloud Shell, in the folder with 01-core.bicep):  bash 01-deploy-core.sh
set -euo pipefail
source ~/apreview.env

BUDGET_EMAIL="${BUDGET_EMAIL:-$(az ad signed-in-user show --query mail -o tsv)}"
if [ -z "$BUDGET_EMAIL" ] || [ "$BUDGET_EMAIL" = "None" ]; then
  BUDGET_EMAIL=$(az ad signed-in-user show --query userPrincipalName -o tsv)
fi
echo "Budget alerts -> ${BUDGET_EMAIL}"

az deployment group create -g "$RG" -n core -f 01-core.bicep \
  -p aiName="$AI_NAME" projectName="$PROJECT_NAME" storageName="$STORAGE_NAME" \
     searchName="$SEARCH_NAME" budgetEmail="$BUDGET_EMAIL" \
  --query "properties.provisioningState" -o tsv

out() { az deployment group show -g "$RG" -n core --query "properties.outputs.$1.value" -o tsv; }

# Append outputs for later steps (idempotent: drop old values first)
sed -i '/^export \(AI_ENDPOINT\|OPENAI_ENDPOINT\|PROJECT_ENDPOINT\|SEARCH_ENDPOINT\|BLOB_ENDPOINT\|SEARCH_PRINCIPAL_ID\|AI_PRINCIPAL_ID\|PROJECT_PRINCIPAL_ID\|STORAGE_ID\)=/d' ~/apreview.env
cat >> ~/apreview.env <<EOF
export AI_ENDPOINT="$(out aiEndpoint)"
export OPENAI_ENDPOINT="$(out openAiEndpoint)"
export PROJECT_ENDPOINT="$(out projectEndpoint)"
export SEARCH_ENDPOINT="$(out searchEndpoint)"
export BLOB_ENDPOINT="$(out blobEndpoint)"
export SEARCH_PRINCIPAL_ID="$(out searchPrincipalId)"
export AI_PRINCIPAL_ID="$(out aiPrincipalId)"
export PROJECT_PRINCIPAL_ID="$(out projectPrincipalId)"
export STORAGE_ID="$(out storageId)"
EOF

echo "== Deployed resources ========================================"
az resource list -g "$RG" --query "[].{name:name, type:type}" -o table
echo "== Budget ===================================================="
az consumption budget list --resource-group "$RG" --query "[].{name:name, amount:amount, grain:timeGrain}" -o table 2>/dev/null || echo "(budget list not available in this CLI; check Portal > Cost Management > Budgets)"
echo
echo "Done. Outputs appended to ~/apreview.env"
grep -E 'ENDPOINT' ~/apreview.env
