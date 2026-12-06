// Step 03 - RBAC role assignments (keyless access everywhere)
//
// Principal               Scope        Role                              Why
// ----------------------  -----------  --------------------------------  ------------------------------------------------
// You (developer)         Storage      Storage Blob Data Contributor     upload raw files, write extracted JSON
// You                     AI Search    Search Service Contributor        create index / data source / skillset / indexer
// You                     AI Search    Search Index Data Contributor     query + push documents
// You                     Foundry      Cognitive Services User           call Content Understanding + model deployments
// You                     Foundry      Azure AI User                     use the Foundry project (evaluations, tracing)
// Search managed identity Storage      Storage Blob Data Reader          indexer reads the 'extracted' container
// Search managed identity Foundry      Cognitive Services OpenAI User    embedding skill + query-time vectorizer
// Foundry managed identity Storage     Storage Blob Data Reader          optional: CU reads inputs by blob URL
targetScope = 'resourceGroup'

param aiName string
param projectName string
param storageName string
param searchName string
param userObjectId string
param searchPrincipalId string
param aiPrincipalId string

var roles = {
  storageBlobDataContributor: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  storageBlobDataReader: '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
  searchServiceContributor: '7ca78c08-252a-4471-8644-bb5ff32d4ba0'
  searchIndexDataContributor: '8ebe5a00-799e-43f5-93ac-243d3dce84a7'
  cognitiveServicesUser: 'a97b65f3-24c7-4388-baec-2e87135dc908'
  cognitiveServicesOpenAIUser: '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
  azureAIUser: '53ca6127-db72-4b80-b1b0-d745d6d5456d'
}

resource ai 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = { name: aiName }
resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' existing = {
  parent: ai
  name: projectName
}
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = { name: storageName }
resource search 'Microsoft.Search/searchServices@2023-11-01' existing = { name: searchName }

func roleId(id string) string => subscriptionResourceId('Microsoft.Authorization/roleDefinitions', id)

// ---- developer (you) -------------------------------------------------------------
resource userBlob 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: storage
  name: guid(storage.id, userObjectId, roles.storageBlobDataContributor)
  properties: { principalId: userObjectId, principalType: 'User', roleDefinitionId: roleId(roles.storageBlobDataContributor) }
}

resource userSearchSvc 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: search
  name: guid(search.id, userObjectId, roles.searchServiceContributor)
  properties: { principalId: userObjectId, principalType: 'User', roleDefinitionId: roleId(roles.searchServiceContributor) }
}

resource userSearchData 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: search
  name: guid(search.id, userObjectId, roles.searchIndexDataContributor)
  properties: { principalId: userObjectId, principalType: 'User', roleDefinitionId: roleId(roles.searchIndexDataContributor) }
}

resource userCog 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: ai
  name: guid(ai.id, userObjectId, roles.cognitiveServicesUser)
  properties: { principalId: userObjectId, principalType: 'User', roleDefinitionId: roleId(roles.cognitiveServicesUser) }
}

resource userAiUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: project
  name: guid(project.id, userObjectId, roles.azureAIUser)
  properties: { principalId: userObjectId, principalType: 'User', roleDefinitionId: roleId(roles.azureAIUser) }
}

// ---- Azure AI Search managed identity --------------------------------------------
resource searchBlob 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: storage
  name: guid(storage.id, searchPrincipalId, roles.storageBlobDataReader)
  properties: { principalId: searchPrincipalId, principalType: 'ServicePrincipal', roleDefinitionId: roleId(roles.storageBlobDataReader) }
}

resource searchOpenAI 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: ai
  name: guid(ai.id, searchPrincipalId, roles.cognitiveServicesOpenAIUser)
  properties: { principalId: searchPrincipalId, principalType: 'ServicePrincipal', roleDefinitionId: roleId(roles.cognitiveServicesOpenAIUser) }
}

// ---- Foundry resource managed identity -------------------------------------------
resource aiBlob 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: storage
  name: guid(storage.id, aiPrincipalId, roles.storageBlobDataReader)
  properties: { principalId: aiPrincipalId, principalType: 'ServicePrincipal', roleDefinitionId: roleId(roles.storageBlobDataReader) }
}
