targetScope = 'resourceGroup'

@description('Object ID of the verified fde-enterprise-research instance identity, never the project identity.')
@minLength(36)
@maxLength(36)
param agentPrincipalId string

@description('Existing workspace-backed Enterprise Application Insights component in this resource group.')
@minLength(1)
param monitorName string

var suffix = uniqueString(resourceGroup().id, 'azure-fde-enterprise')
var publisherRole = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '3913510d-42f4-4e42-8a64-420c390055eb')

resource account 'Microsoft.CognitiveServices/accounts@2026-11-01' existing = {
  name: 'ai-fdek-${suffix}'
}
resource project 'Microsoft.CognitiveServices/accounts/projects@2026-11-01' existing = {
  parent: account
  name: 'fde-enterprise'
}
resource reader 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: 'id-fde-read-${suffix}'
}
resource monitor 'Microsoft.Insights/components@2020-02-02' existing = {
  name: monitorName
}

var agent = agentPrincipalId != '00000000-0000-0000-0000-000000000000' && agentPrincipalId !~ project.identity.principalId && agentPrincipalId !~ reader.properties.principalId ? agentPrincipalId : fail('Expected an independent agent identity.')

module insights './modules/research-monitor.bicep' = {
  name: 'fde-research-monitor-${suffix}'
  params: { monitorName: monitorName }
}

resource publishAgent 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(monitor.id, agentPrincipalId, 'publish-enterprise-research')
  scope: monitor
  properties: {
    principalId: agent
    principalType: 'ServicePrincipal'
    roleDefinitionId: publisherRole
  }
}

resource publishProject 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(monitor.id, project.id, 'publish-enterprise-project')
  scope: monitor
  properties: {
    principalId: project.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: publisherRole
  }
}

resource invoke 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(project.id, reader.id, 'invoke-enterprise-research')
  scope: project
  properties: {
    principalId: reader.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'eed3b665-ab3a-47b6-8f48-c9382fb1dad6')
  }
}

resource infer 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(account.id, agentPrincipalId, 'infer-enterprise-research')
  scope: account
  properties: {
    principalId: agent
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd')
  }
}