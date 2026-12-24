targetScope = 'resourceGroup'

@description('Use the nonsecret config output of the foundation deployment in this group.')
param config object

@description('Object ID of this specific Hosted Agent identity, not the project or blueprint.')
@minLength(36)
@maxLength(36)
param agentPrincipalId string

@description('Switch the web app only after the new agent and its permissions are ready.')
param activate bool = false

var publicPrincipal = !contains(config, 'enableKnowledge') || config.?enableKnowledge == false
  ? agentPrincipalId
  : fail('The public gateway cannot bind an enterprise foundation.')

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: config.identity
}

resource storage 'Microsoft.Storage/storageAccounts@2025-06-01' existing = {
  name: config.storage
}

resource jobs 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-06-01' existing = {
  name: '${storage.name}/default/jobs'
}

resource vault 'Microsoft.KeyVault/vaults@2025-05-01' existing = {
  name: config.vault
}

resource destination 'Microsoft.KeyVault/vaults/secrets@2025-05-01' existing = {
  parent: vault
  name: 'agent-monitor'
}

resource readJobs 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(jobs.id, publicPrincipal, 'read-jobs')
  scope: jobs
  properties: {
    principalId: publicPrincipal
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1')
  }
}

resource readMonitor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(destination.id, publicPrincipal, 'read-monitor')
  scope: destination
  properties: {
    principalId: publicPrincipal
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
  }
}

module grants './modules/role-assignments.bicep' = {
  name: 'fde-grants-${uniqueString(resourceGroup().id)}'
  scope: resourceGroup(config.group)
  params: {
    modelAccount: config.account
    projectName: config.project
    monitorName: config.monitor
    agentPrincipalId: publicPrincipal
    webPrincipalId: identity.properties.principalId
  }
}

resource previous 'Microsoft.Web/sites@2026-08-01' existing = if (config.existingSite) {
  name: config.site
}

var endpoint = 'https://${config.account}.services.ai.azure.com/api/projects/${config.project}/agents/fde-background-pilot/endpoint/protocols/invocations?api-version=v1'

module web './modules/app-service.bicep' = if (activate) {
  name: 'fde-web-${uniqueString(resourceGroup().id)}'
  params: {
    appServiceName: config.site
    appServicePlanId: resourceId('Microsoft.Web/serverfarms', config.plan)
    identityId: identity.id
    identityClientId: identity.properties.clientId
    hostedEndpoint: endpoint
    location: config.location
    tags: config.existingSite ? previous!.tags : { application: 'azure-fde' }
    vaultName: config.vault
    preserveSiteMonitoring: !empty(config.webMonitor)
    jobAccount: config.storage
    dailyTurns: config.dailyTurns
    unlimitedDailyTurns: config.unlimited
  }
  dependsOn: [grants, readJobs, readMonitor]
}

output appUrl string = activate ? 'https://${web!.outputs.defaultHostName}' : ''