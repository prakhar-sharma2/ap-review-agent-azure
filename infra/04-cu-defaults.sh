#!/usr/bin/env bash
# Step 04 - Content Understanding defaults + end-to-end smoke test + local .env block
#   1. Map CU model names/aliases to our deployments (resource-level defaults)
#   2. Print the prebuilt analyzers we rely on (recorded for the README)
#   3. Analyze a public sample invoice with prebuilt-invoice (async: submit + poll)
#   4. Check that the 2026-06-01-preview API (needed for agentic mode) answers on this resource
#   5. Print a .env block (no secrets) for the local Python service
# Usage (Cloud Shell):  bash 04-cu-defaults.sh
set -euo pipefail
source ~/apreview.env

GA_API="2025-11-01"
PREVIEW_API="2026-06-01-preview"
TOKEN=$(az account get-access-token --resource https://cognitiveservices.azure.com --query accessToken -o tsv)
CU="${AI_ENDPOINT}contentunderstanding"
H_AUTH="Authorization: Bearer ${TOKEN}"

echo "== 1. Set CU default model deployments ======================="
BODY=$(cat <<EOF
{
  "modelDeployments": {
    "${REASONING_DEPLOYMENT}": "${REASONING_DEPLOYMENT}",
    "${AGENT_DEPLOYMENT}": "${AGENT_DEPLOYMENT}",
    "${EMBEDDING_DEPLOYMENT}": "${EMBEDDING_DEPLOYMENT}",
    "prebuilt-analyzer-completion": "${REASONING_DEPLOYMENT}",
    "prebuilt-analyzer-completion-mini": "${AGENT_DEPLOYMENT}",
    "prebuilt-analyzer-embedding": "${EMBEDDING_DEPLOYMENT}"
  }
}
EOF
)
for CT in "application/merge-patch+json" "application/json"; do
  CODE=$(curl -sS -o /tmp/cu_defaults.json -w "%{http_code}" -X PATCH "${CU}/defaults?api-version=${GA_API}" \
           -H "$H_AUTH" -H "Content-Type: ${CT}" -d "$BODY")
  echo "  PATCH defaults (${CT}) -> HTTP ${CODE}"
  if [ "$CODE" = "200" ]; then break; fi
done
python3 -m json.tool /tmp/cu_defaults.json

echo "== 2. Prebuilt analyzers we use ==============================="
for a in prebuilt-invoice prebuilt-receipt prebuilt-layout prebuilt-document; do
  export A_ID="$a"
  export A_JSON=$(curl -sS "${CU}/analyzers/${a}?api-version=${GA_API}" -H "$H_AUTH")
  python3 - <<'PY'
import json, os
d = json.loads(os.environ["A_JSON"])
aid = os.environ["A_ID"]
want = os.environ["REASONING_DEPLOYMENT"]
if "error" in d:
    err = d["error"]
    print("  %-18s ERROR %s: %s" % (aid, err.get("code"), str(err.get("message"))[:100]))
else:
    completion = d.get("supportedModels", {}).get("completion", [])
    print("  %-18s base=%s status=%s modified=%s %s_supported=%s"
          % (aid, d.get("baseAnalyzerId"), d.get("status"), d.get("lastModifiedAt") or d.get("createdAt"),
             want, want in completion))
PY
done

echo "== 3. Smoke test: prebuilt-invoice on a public sample ========"
SAMPLE="https://github.com/Azure-Samples/azure-ai-content-understanding-python/raw/refs/heads/main/data/invoice.pdf"
OP=$(curl -sS -D - -o /dev/null -X POST "${CU}/analyzers/prebuilt-invoice:analyze?api-version=${GA_API}" \
      -H "$H_AUTH" -H "Content-Type: application/json" -d "{\"inputs\":[{\"url\":\"${SAMPLE}\"}]}" \
      | grep -i '^operation-location:' | awk '{print $2}' | tr -d '\r')
if [ -z "$OP" ]; then echo "  submit failed (no Operation-Location header)"; exit 1; fi
STATUS=""
for i in $(seq 1 60); do
  RES=$(curl -sS "$OP" -H "$H_AUTH")
  STATUS=$(printf '%s' "$RES" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status"))')
  if [ "$STATUS" = "Succeeded" ] || [ "$STATUS" = "Failed" ]; then break; fi
  sleep 3
done
export RES
python3 - <<'PY'
import json, os
d = json.loads(os.environ["RES"])
print("  status:", d.get("status"))
r = d.get("result") or {}
print("  analyzerId:", r.get("analyzerId"), "| apiVersion:", r.get("apiVersion"), "| createdAt:", r.get("createdAt"))
contents = r.get("contents") or [{}]
c = contents[0]
fields = c.get("fields") or {}
print("  fields returned:", ", ".join(sorted(fields))[:300])
for k in ("VendorName", "InvoiceId", "InvoiceDate", "TotalAmount", "AmountDue"):
    v = fields.get(k)
    if v:
        val = {kk: vv for kk, vv in v.items() if kk.startswith("value")}
        print("  %-12s = %s  confidence=%s  source=%s" % (k, json.dumps(val)[:80], v.get("confidence"), str(v.get("source"))[:40]))
print("  markdown chars:", len(c.get("markdown") or ""))
print("  usage:", json.dumps(d.get("usage") or r.get("usage") or {})[:300])
if d.get("status") == "Failed":
    print("  error:", json.dumps(d.get("error"))[:500])
PY

echo "== 4. Preview API (agentic mode) reachable ===================="
curl -sS -o /dev/null -w "  GET defaults @ ${PREVIEW_API} -> HTTP %{http_code}\n" \
  "${CU}/defaults?api-version=${PREVIEW_API}" -H "$H_AUTH"

echo "== 5. Local .env (copy into APReviewAgent/.env; contains no secrets) =="
cat <<EOF
AZURE_SUBSCRIPTION_ID=${SUB_ID}
AZURE_RESOURCE_GROUP=${RG}
AZURE_LOCATION=${LOCATION}
AZURE_AI_SERVICES_NAME=${AI_NAME}
AZURE_AI_ENDPOINT=${AI_ENDPOINT}
AZURE_OPENAI_ENDPOINT=${OPENAI_ENDPOINT}
AZURE_AI_PROJECT_NAME=${PROJECT_NAME}
AZURE_AI_PROJECT_ENDPOINT=${PROJECT_ENDPOINT}
AZURE_SEARCH_ENDPOINT=${SEARCH_ENDPOINT}
AZURE_SEARCH_SERVICE_NAME=${SEARCH_NAME}
AZURE_STORAGE_ACCOUNT=${STORAGE_NAME}
AZURE_STORAGE_BLOB_ENDPOINT=${BLOB_ENDPOINT}
AZURE_STORAGE_RESOURCE_ID=${STORAGE_ID}
REASONING_DEPLOYMENT=${REASONING_DEPLOYMENT}
AGENT_DEPLOYMENT=${AGENT_DEPLOYMENT}
EMBEDDING_DEPLOYMENT=${EMBEDDING_DEPLOYMENT}
CU_API_VERSION=${GA_API}
CU_PREVIEW_API_VERSION=${PREVIEW_API}
EOF
