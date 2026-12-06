// Step 01 - core resources for the AP review prototype (resource-group scope)
//   - Foundry resource (AIServices: hosts Content Understanding + model deployments) and a Foundry project
//   - Storage account with 'raw' and 'extracted' containers (Entra ID only, no shared keys)
//   - Azure AI Search (Basic, system-assigned identity, RBAC data-plane auth, free semantic ranker)
//   - Monthly cost budget with email alerts
targetScope = 'resourceGroup'

param location string = resourceGroup().location
param aiName string
param projectName string
param storageName string
param searchName string
param budgetEmail string
param budgetAmount int = 30
@description('First day of the current month; budgets must start on a month boundary.')
param budgetStartDate string = utcNow('yyyy-MM-01')
@description('Keep false for the prototype; keyless (Entra ID) auth is used by all code paths either way.')
param disableAiLocalAuth bool = false

var tags = { project: 'ap-review-poc' }

resource ai 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: aiName
  location: location
  tags: tags
  kind: 'AIServices'
  sku: { name: 'S0' }
  identity: { type: 'SystemAssigned' }
  properties: {
    customSubDomainName: aiName
    allowProjectManagement: true
    publicNetworkAccess: 'Enabled'
    disableLocalAuth: disableAiLocalAuth
  }
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: ai
  name: projectName
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: {
    displayName: 'AP review agent (POC)'
    description: 'Invoice / PO / receipt reconciliation prototype'
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageName
  location: location
  tags: tags
  kind: 'StorageV2'
  sku: { name: 'Standard_LRS' }
  properties: {
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    supportsHttpsTrafficOnly: true
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource rawContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'raw'
  properties: { publicAccess: 'None' }
}

resource extractedContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'extracted'
  properties: { publicAccess: 'None' }
}

resource search 'Microsoft.Search/searchServices@2023-11-01' = {
  name: searchName
  location: location
  tags: tags
  sku: { name: 'basic' }
  identity: { type: 'SystemAssigned' }
  properties: {
    replicaCount: 1
    partitionCount: 1
    hostingMode: 'default'
    publicNetworkAccess: 'enabled'
    semanticSearch: 'free'
    authOptions: {
      aadOrApiKey: { aadAuthFailureMode: 'http401WithBearerChallenge' }
    }
  }
}

resource budget 'Microsoft.Consumption/budgets@2023-05-01' = {
  name: 'budget-ap-review-poc'
  properties: {
    category: 'Cost'
    amount: budgetAmount
    timeGrain: 'Monthly'
    timePeriod: { startDate: budgetStartDate }
    notifications: {
      actual80: {
        enabled: true
        operator: 'GreaterThanOrEqualTo'
        threshold: 80
        thresholdType: 'Actual'
        contactEmails: [ budgetEmail ]
      }
      actual100: {
        enabled: true
        operator: 'GreaterThanOrEqualTo'
        threshold: 100
        thresholdType: 'Actual'
        contactEmails: [ budgetEmail ]
      }
      forecast100: {
        enabled: true
        operator: 'GreaterThanOrEqualTo'
        threshold: 100
        thresholdType: 'Forecasted'
        contactEmails: [ budgetEmail ]
      }
    }
  }
}

output aiEndpoint string = 'https://${aiName}.cognitiveservices.azure.com/'
output openAiEndpoint string = 'https://${aiName}.openai.azure.com/'
output projectEndpoint string = 'https://${aiName}.services.ai.azure.com/api/projects/${projectName}'
output searchEndpoint string = 'https://${searchName}.search.windows.net'
output blobEndpoint string = storage.properties.primaryEndpoints.blob
output searchPrincipalId string = search.identity.principalId
output aiPrincipalId string = ai.identity.principalId
output projectPrincipalId string = project.identity.principalId
output storageId string = storage.id
