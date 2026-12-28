targetScope = 'resourceGroup'

@description('Suffix of the Azure FDE installation in this resource group.')
param suffix string

resource storage 'Microsoft.Storage/storageAccounts@2025-06-01' existing = {
  name: 'stfdelib${suffix}'
}
resource tables 'Microsoft.Storage/storageAccounts/tableServices@2025-06-01' existing = {
  parent: storage
  name: 'default'
}
resource website 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: 'id-fde-config-${suffix}'
}

resource chats 'Microsoft.Storage/storageAccounts/tableServices/tables@2025-06-01' = {
  parent: tables
  name: 'FdeChats'
  properties: {}
}

var tableWriter = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'

@description('Only the website identity can read or change saved chats.')
resource access 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(chats.id, website.id, tableWriter)
  scope: chats
  properties: {
    principalId: website.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', tableWriter)
  }
}
