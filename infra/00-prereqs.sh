#!/usr/bin/env bash
# Step 00 - prerequisites (run in Azure Cloud Shell, bash)
# - fixes names/region and saves them to ~/apreview.env for later steps
# - registers resource providers, creates the resource group
# - reports model availability + quota in the region (decides step 02 model choices)
set -euo pipefail

LOCATION="eastus"
PREFIX="apreview"
RG="rg-${PREFIX}-poc"

SUB_ID=$(az account show --query id -o tsv)
SUB_NAME=$(az account show --query name -o tsv)
# Stable 5-char suffix: same subscription + RG always produces the same names (safe to re-run).
SUFFIX=$(echo -n "${SUB_ID}${RG}" | md5sum | cut -c1-5)
USER_OID=$(az ad signed-in-user show --query id -o tsv)
USER_UPN=$(az ad signed-in-user show --query userPrincipalName -o tsv)

cat > ~/apreview.env <<EOF
export LOCATION="${LOCATION}"
export PREFIX="${PREFIX}"
export RG="${RG}"
export SUB_ID="${SUB_ID}"
export SUFFIX="${SUFFIX}"
export USER_OID="${USER_OID}"
export AI_NAME="ais-${PREFIX}-${SUFFIX}"
export PROJECT_NAME="proj-${PREFIX}"
export STORAGE_NAME="st${PREFIX}${SUFFIX}"
export SEARCH_NAME="srch-${PREFIX}-${SUFFIX}"
EOF
source ~/apreview.env

echo "== Account ==================================================="
echo "Subscription : ${SUB_NAME} (${SUB_ID})"
echo "Signed in as : ${USER_UPN} (${USER_OID})"
echo "Region / RG  : ${LOCATION} / ${RG}"
echo "Names        : ${AI_NAME}, ${PROJECT_NAME}, ${STORAGE_NAME}, ${SEARCH_NAME}"

echo "== Bicep ====================================================="
az bicep version >/dev/null 2>&1 || az bicep install
az bicep version

echo "== Resource providers ========================================"
for ns in Microsoft.CognitiveServices Microsoft.Search Microsoft.Storage; do
  state=$(az provider show -n "$ns" --query registrationState -o tsv)
  if [ "$state" != "Registered" ]; then
    echo "Registering $ns ..."
    az provider register -n "$ns" --wait
  fi
  echo "$ns: $(az provider show -n "$ns" --query registrationState -o tsv)"
done

echo "== Resource group ============================================"
az group create -n "$RG" -l "$LOCATION" --tags project=ap-review-poc owner="$USER_UPN" -o table

echo "== Models available in ${LOCATION} (candidates) =============="
az cognitiveservices model list -l "$LOCATION" \
  --query "[?kind=='OpenAI' && contains(['gpt-5.2','gpt-5.1','gpt-5-mini','gpt-4.1','gpt-4.1-mini','gpt-4o','text-embedding-3-large'], model.name)].{model:model.name, version:model.version, skus:join(',', model.skus[].name)}" \
  -o table

echo "== Quota (TPM in thousands) for candidate deployments ========="
az cognitiveservices usage list -l "$LOCATION" \
  --query "[?contains(name.value,'gpt-5.2') || contains(name.value,'gpt-5-mini') || contains(name.value,'gpt-4.1') || contains(name.value,'text-embedding-3-large')].{quota:name.value, used:currentValue, limit:limit}" \
  -o table

echo "== AI Search name availability ==============================="
az rest --method post \
  --url "https://management.azure.com/subscriptions/${SUB_ID}/providers/Microsoft.Search/checkNameAvailability?api-version=2023-11-01" \
  --body "{\"name\":\"${SEARCH_NAME}\",\"type\":\"searchServices\"}" --query "{available:nameAvailable, reason:reason}" -o table

echo "== Storage name availability ================================="
az storage account check-name -n "$STORAGE_NAME" --query "{available:nameAvailable, reason:reason}" -o table

echo
echo "Done. Variables saved to ~/apreview.env (each later step sources it)."
echo "Please share the 'Models available' and 'Quota' tables."
