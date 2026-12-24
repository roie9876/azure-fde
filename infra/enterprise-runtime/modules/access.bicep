targetScope = 'resourceGroup'

@description('Suffix of the K02 installation in this resource group.')
param suffix string

@description('K02 retrieval managed identity principal ID.')
param reader string

@description('K02 ingestion managed identity principal ID.')
param worker string

@description('Principal ID of the dedicated Event Grid topic, or empty for the synthetic pilot.')
param delivery string

var principals = [reader, worker, delivery]
var installation = suffix == uniqueString(resourceGroup().id, 'azure-fde-enterprise') && length(union(principals, [])) == 3
  ? suffix : fail('Expected three distinct service principals for the K02 installation.')

resource retrievalIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: 'id-fde-read-${installation}'
}
resource ingestionIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: 'id-fde-ingest-${installation}'
}
resource topic 'Microsoft.EventGrid/topics@2025-02-15' existing = {
  name: 'fde-scans-${installation}'
}

var identitiesMatch = reader == retrievalIdentity.properties.principalId && worker == ingestionIdentity.properties.principalId && (empty(delivery) ? true : delivery == topic.identity.principalId)
var verifiedPrincipalType = identitiesMatch ? 'ServicePrincipal' : fail('Workspace identities changed. Refresh the Azure metadata and preview again.')

resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: 'ai-fdek-${installation}'
}
resource storage 'Microsoft.Storage/storageAccounts@2025-06-01' existing = {
  name: 'stfdelib${installation}'
}
resource analysis 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-06-01' existing = {
  name: '${storage.name}/default/analysis'
}
resource catalog 'Microsoft.Storage/storageAccounts/tableServices/tables@2025-06-01' existing = {
  name: '${storage.name}/default/FdeSources'
}
resource receipts 'Microsoft.Storage/storageAccounts/queueServices/queues@2025-06-01' existing = {
  name: '${storage.name}/default/scan-results'
}

var blobReader = '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
var openAIUser = '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
var tableWriter = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
var messageProcessor = '8a0f0c08-91a1-4084-bc3d-661d67233fed'
var messageSender = 'c6a89b2d-59bc-44d0-9896-0f6e12d7b80a'

resource analysisRead 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(analysis.id, reader, blobReader)
  scope: analysis
  properties: {
    principalType: verifiedPrincipalType
    principalId: reader
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobReader)
  }
}

resource answerModel 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(foundry.id, reader, openAIUser)
  scope: foundry
  properties: {
    principalType: verifiedPrincipalType
    principalId: reader
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', openAIUser)
  }
}

resource catalogWrite 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(catalog.id, worker, tableWriter)
  scope: catalog
  properties: {
    principalType: verifiedPrincipalType
    principalId: worker
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableWriter)
  }
}

var access = [
  { principal: worker, role: messageProcessor }
  { principal: delivery, role: messageSender }
]
resource receiptGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for grant in access: if (!empty(delivery)) {
  name: guid(receipts.id, grant.principal, grant.role)
  scope: receipts
  properties: {
    principalType: verifiedPrincipalType
    principalId: grant.principal
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
  }
}]