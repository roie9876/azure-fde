targetScope = 'resourceGroup'

param modelAccount string
param identityResourceId string
param principalId string

resource account 'Microsoft.CognitiveServices/accounts@2026-11-01' existing = {
  name: modelAccount
}

var openAiUserRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd')

resource modelAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(account.id, identityResourceId, openAiUserRoleId)
  scope: account
  properties: {
    roleDefinitionId: openAiUserRoleId
    principalId: principalId
    principalType: 'ServicePrincipal'
  }
}