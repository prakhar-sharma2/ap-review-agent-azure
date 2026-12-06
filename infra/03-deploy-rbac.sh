#!/usr/bin/env bash
# Step 03 - assign RBAC roles, then wait for propagation and smoke-test keyless data-plane access
# Usage (Cloud Shell, in the folder with 03-rbac.bicep):  bash 03-deploy-rbac.sh
set -euo pipefail
source ~/apreview.env

az deployment group create -g "$RG" -n rbac -f 03-rbac.bicep \
  -p aiName="$AI_NAME" projectName="$PROJECT_NAME" storageName="$STORAGE_NAME" searchName="$SEARCH_NAME" \
     userObjectId="$USER_OID" searchPrincipalId="$SEARCH_PRINCIPAL_ID" aiPrincipalId="$AI_PRINCIPAL_ID" \
  --query "properties.provisioningState" -o tsv

echo "== Role assignments in ${RG} ================================="
az role assignment list -g "$RG" \
  --query "[].{principal:principalName, type:principalType, role:roleDefinitionName, scope:scope}" -o table \
  | sed "s#/subscriptions/${SUB_ID}/resourceGroups/${RG}/providers/##"

# RBAC can take a few minutes to propagate; poll each data plane with Entra tokens (no keys).
check() {  # name, command
  local name="$1"; shift
  for i in $(seq 1 20); do
    if "$@" >/dev/null 2>&1; then echo "OK    $name"; return 0; fi
    sleep 15
  done
  echo "FAIL  $name (retry in a few minutes: RBAC propagation can take up to 10 min)"
}

echo "== Keyless data-plane smoke tests (may take a few minutes) ===="
check "Blob   : list containers" \
  az storage container list --account-name "$STORAGE_NAME" --auth-mode login
check "Search : list indexes" \
  az rest --method get --url "${SEARCH_ENDPOINT}/indexes?api-version=2024-07-01" --resource "https://search.azure.com"
check "Models : chat completion (gpt-4.1-mini)" \
  az rest --method post --resource "https://cognitiveservices.azure.com" \
    --url "${OPENAI_ENDPOINT}openai/deployments/${AGENT_DEPLOYMENT}/chat/completions?api-version=2024-10-21" \
    --headers "Content-Type=application/json" \
    --body '{"messages":[{"role":"user","content":"Reply with OK"}],"max_tokens":5}'
check "CU     : get prebuilt-invoice analyzer" \
  az rest --method get --resource "https://cognitiveservices.azure.com" \
    --url "${AI_ENDPOINT}contentunderstanding/analyzers/prebuilt-invoice?api-version=2025-11-01"
