targetScope = 'resourceGroup'

param name string
param location string
param tags object
param configurationPrincipal string
param ingestionPrincipal string
param retrievalPrincipal string

@allowed(['Enabled', 'Disabled'])
param publicNetworkAccess string = 'Enabled'

resource library 'Microsoft.Storage/storageAccounts@2025-06-01' = {
  name: name
  location: location
  tags: tags
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    publicNetworkAccess: publicNetworkAccess
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    allowCrossTenantReplication: false
  }
}

resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2025-06-01' = {
  parent: library
  name: 'default'
  properties: {
    deleteRetentionPolicy: { enabled: true, days: 7 }
    containerDeleteRetentionPolicy: { enabled: true, days: 7 }
    isVersioningEnabled: false
  }
}

resource originals 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-06-01' = {
  parent: blobs
  name: 'originals'
  properties: { publicAccess: 'None' }
}

resource analysis 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-06-01' = {
  parent: blobs
  name: 'analysis'
  properties: { publicAccess: 'None' }
}

resource tables 'Microsoft.Storage/storageAccounts/tableServices@2025-06-01' = {
  parent: library
  name: 'default'
  properties: {}
}

resource sources 'Microsoft.Storage/storageAccounts/tableServices/tables@2025-06-01' = {
  parent: tables
  name: 'FdeSources'
  properties: {}
}

resource queues 'Microsoft.Storage/storageAccounts/queueServices@2025-06-01' = {
  parent: library
  name: 'default'
  properties: {}
}

resource intake 'Microsoft.Storage/storageAccounts/queueServices/queues@2025-06-01' = {
  parent: queues
  name: 'ingestion'
  properties: {}
}

var blobWriter = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
var blobReader = '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
var tableWriter = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
var tableReader = '76199698-9eea-4c19-bc75-cec21354c6b6'
var messageSender = 'c6a89b2d-59bc-44d0-9896-0f6e12d7b80a'
var messageProcessor = '8a0f0c08-91a1-4084-bc3d-661d67233fed'

var originalAccess = [
  { principal: configurationPrincipal, role: blobWriter }
  { principal: ingestionPrincipal, role: blobReader }
]
resource originalGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for grant in originalAccess: {
  name: guid(originals.id, grant.principal, grant.role)
  scope: originals
  properties: {
    principalId: grant.principal
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
  }
}]

resource analysisGrant 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(analysis.id, ingestionPrincipal, blobWriter)
  scope: analysis
  properties: {
    principalId: ingestionPrincipal
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobWriter)
  }
}

var catalogAccess = [
  { principal: configurationPrincipal, role: tableWriter }
  { principal: ingestionPrincipal, role: tableReader }
  { principal: retrievalPrincipal, role: tableReader }
]
resource catalogGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for grant in catalogAccess: {
  name: guid(sources.id, grant.principal, grant.role)
  scope: sources
  properties: {
    principalId: grant.principal
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
  }
}]

var queueAccess = [
  { principal: configurationPrincipal, role: messageSender }
  { principal: ingestionPrincipal, role: messageProcessor }
]
resource queueGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for grant in queueAccess: {
  name: guid(intake.id, grant.principal, grant.role)
  scope: intake
  properties: {
    principalId: grant.principal
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
  }
}]

output config object = {
  account: library.name
  originals: originals.name
  analysis: analysis.name
  catalog: sources.name
  queue: intake.name
}
