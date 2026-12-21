targetScope = 'resourceGroup'

param modelAccount string
param projectName string
param monitorName string
param webPrincipalId string
param agentPrincipalId string

resource account 'Microsoft.CognitiveServices/accounts@2026-11-01' existing = {
  name: modelAccount
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2026-11-01' existing = {
  parent: account
  name: projectName
}

resource monitor 'Microsoft.Insights/components@2020-02-02' existing = {
  name: monitorName
}

resource invoke 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(project.id, webPrincipalId, 'invoke-fde')
  scope: project
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'eed3b665-ab3a-47b6-8f48-c9382fb1dad6')
    principalId: webPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource modelAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(account.id, agentPrincipalId, 'infer-fde')
  scope: account
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd')
    principalId: agentPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource analyzeDocuments 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(account.id, agentPrincipalId, 'analyze-fde-documents')
  scope: account
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '379c52cb-64de-498c-8b5b-c6170d6c49d4')
    principalId: agentPrincipalId
    principalType: 'ServicePrincipal'
  }
}

resource telemetry 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(monitor.id, agentPrincipalId, 'publish-fde')
  scope: monitor
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '3913510d-42f4-4e42-8a64-420c390055eb')
    principalId: agentPrincipalId
    principalType: 'ServicePrincipal'
  }
}