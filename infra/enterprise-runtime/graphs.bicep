targetScope = 'resourceGroup'

@description('Suffix of the enterprise installation in this resource group.')
param suffix string = uniqueString(resourceGroup().id, 'azure-fde-enterprise')

var blobWriter = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
var blobReader = '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'

resource search 'Microsoft.Search/searchServices@2025-05-01' existing = {
  name: 'srch-fde-${suffix}'
}

resource worker 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: 'id-fde-ingest-${suffix}'
}

resource storage 'Microsoft.Storage/storageAccounts@2025-06-01' existing = {
  name: 'stfdelib${suffix}'
}

resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2025-06-01' existing = {
  parent: storage
  name: 'default'
}

resource graphs 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-06-01' = {
  parent: blobs
  name: 'graphs'
  properties: { publicAccess: 'None' }
}

resource workerWrite 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(graphs.id, worker.id, blobWriter)
  scope: graphs
  properties: {
    principalId: worker.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobWriter)
  }
}

@description('Search reads only the extracted passage text in this container, never originals.')
resource searchRead 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(graphs.id, search.id, blobReader)
  scope: graphs
  properties: {
    principalId: search.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobReader)
  }
}
