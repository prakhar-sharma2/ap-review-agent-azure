// Step 02 - model deployments on the Foundry resource (deployed sequentially to avoid update conflicts)
//   gpt-5-mini             GlobalStandard  CU analyzers, CU agentic mode (~400K TPM), evaluation judge
//   gpt-4.1-mini           GlobalStandard  agent tool-calling loop, delivery/receipt photo understanding
//   text-embedding-3-large Standard        AI Search vectors, CU embeddings
// Versions are pinned (NoAutoUpgrade) so evaluation results stay reproducible.
targetScope = 'resourceGroup'

param aiName string
param reasoningCapacityK int = 500
param agentCapacityK int = 200
param embeddingCapacityK int = 300

resource ai 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: aiName
}

resource reasoning 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: ai
  name: 'gpt-5-mini'
  sku: { name: 'GlobalStandard', capacity: reasoningCapacityK }
  properties: {
    model: { format: 'OpenAI', name: 'gpt-5-mini', version: '2025-08-07' }
    versionUpgradeOption: 'NoAutoUpgrade'
    raiPolicyName: 'Microsoft.DefaultV2'
  }
}

resource agent 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: ai
  name: 'gpt-4.1-mini'
  sku: { name: 'GlobalStandard', capacity: agentCapacityK }
  properties: {
    model: { format: 'OpenAI', name: 'gpt-4.1-mini', version: '2025-04-14' }
    versionUpgradeOption: 'NoAutoUpgrade'
    raiPolicyName: 'Microsoft.DefaultV2'
  }
  dependsOn: [ reasoning ]
}

resource embedding 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: ai
  name: 'text-embedding-3-large'
  sku: { name: 'Standard', capacity: embeddingCapacityK }
  properties: {
    model: { format: 'OpenAI', name: 'text-embedding-3-large', version: '1' }
    versionUpgradeOption: 'NoAutoUpgrade'
    raiPolicyName: 'Microsoft.DefaultV2'
  }
  dependsOn: [ agent ]
}

output reasoningDeployment string = reasoning.name
output agentDeployment string = agent.name
output embeddingDeployment string = embedding.name
