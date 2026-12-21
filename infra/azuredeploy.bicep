targetScope = 'resourceGroup'

@description('Choose a region with Hosted Agents, Global Standard model quota and App Service B1.')
param location string = resourceGroup().location

@description('Only for migrating a known FDE deployment. Leave empty for an independent installation.')
param reuse object = {}

@description('On a repeat foundation deployment, keep the existing vault and storage tags, including governance tags.')
param preserveRuntimeTags bool = false

@description('Optional object ID of the deploying user needing Foundry User on a new project.')
param publisherId string = ''

@description('OpenAI model to deploy in Microsoft Foundry. Access and Global Standard quota vary by subscription and region.')
@allowed([
  'gpt-5.4-mini'
  'gpt-6.3-astra'
])
param model string = 'gpt-5.4-mini'

@description('Global Standard model capacity units to allocate from your regional quota. Inference is billed by use.')
@minValue(1)
@maxValue(1000)
param modelCapacity int = 50

@description('Public HTTPS site without sign-in: anyone can consume these shared attempts per UTC day, including rejected questions. This is not a spending cap.')
@minValue(1)
@maxValue(100)
param dailyTurns int = 10

var versions = {
  'gpt-5.4-mini': '2026-03-17'
  'gpt-6.3-astra': '2026-12-11'
}
var suffix = uniqueString(resourceGroup().id, 'azure-fde')
var fresh = empty(reuse)
var siteName = fresh ? 'fde-${suffix}' : reuse.site
var planName = fresh ? 'asp-fde-${suffix}' : reuse.plan
var identityName = fresh ? 'id-fde-${suffix}' : reuse.identity
var accountName = fresh ? 'ai-fde-${suffix}' : reuse.account
var projectName = fresh ? 'azure-fde' : reuse.project
var foundryGroup = fresh ? resourceGroup().name : reuse.group
var monitorName = fresh ? 'ai-monitor-${suffix}' : reuse.monitor
var webMonitorName = fresh ? '' : reuse.webMonitor
var vaultName = fresh ? 'kv-fde-${suffix}' : reuse.vault
var storageName = 'stfde${suffix}'
var tags = { application: 'azure-fde' }

resource foundry 'Microsoft.CognitiveServices/accounts@2026-11-01' = if (fresh) {
  name: accountName
  kind: 'AIServices'
  location: location
  tags: tags
  sku: { name: 'S0' }
  identity: { type: 'SystemAssigned' }
  properties: {
    allowProjectManagement: true
    customSubDomainName: accountName
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2026-11-01' = if (fresh) {
  parent: foundry
  name: projectName
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: { displayName: 'Azure FDE' }
}

resource inference 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = if (fresh) {
  parent: foundry
  name: model
  sku: {
    name: 'GlobalStandard'
    capacity: modelCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: model
      version: versions[model]
    }
  }
  dependsOn: [project]
}

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = if (fresh) {
  name: 'logs-fde-${suffix}'
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
    publicNetworkAccessForIngestion: 'Enabled'
    publicNetworkAccessForQuery: 'Enabled'
    features: { enableLogAccessUsingOnlyResourcePermissions: true }
  }
}

resource monitor 'Microsoft.Insights/components@2020-02-02' = if (fresh) {
  name: monitorName
  location: location
  tags: tags
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logs!.id
    publicNetworkAccessForIngestion: 'Enabled'
    publicNetworkAccessForQuery: 'Enabled'
    DisableLocalAuth: true
  }
}

resource link 'Microsoft.CognitiveServices/accounts/projects/connections@2026-11-15-preview' = if (fresh) {
  name: monitorName
  parent: project
  properties: {
    category: 'AppInsights'
    authType: 'ProjectManagedIdentity'
    target: monitor!.id
    isSharedToAll: false
    metadata: { ApiType: 'Azure', ResourceId: monitor!.id }
  }
}

resource publisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (fresh && !empty(publisherId)) {
  name: guid(project!.id, publisherId, 'publish-agent')
  scope: project
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '53ca6127-db72-4b80-b1b0-d745d6d5456d')
    principalId: publisherId
    principalType: 'User'
  }
}

resource projectTelemetry 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (fresh) {
  name: guid(project!.id, monitor!.id, 'publish-telemetry')
  scope: monitor
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '3913510d-42f4-4e42-8a64-420c390055eb')
    principalId: project!.identity.principalId
    principalType: 'ServicePrincipal'
  }
}

module identity './modules/managed-identity.bicep' = if (fresh) {
  name: 'identity-${suffix}'
  params: {
    managedIdentityName: identityName
    location: location
    tags: tags
  }
}

resource existingIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = if (!fresh) {
  name: identityName
}

module plan './modules/app-service-plan.bicep' = if (fresh) {
  name: 'plan-${suffix}'
  params: {
    appServicePlanName: planName
    location: location
    tags: tags
  }
}

resource previousStorage 'Microsoft.Storage/storageAccounts@2025-06-01' existing = if (preserveRuntimeTags) {
  name: storageName
}

resource previousVault 'Microsoft.KeyVault/vaults@2025-05-01' existing = if (preserveRuntimeTags) {
  name: vaultName
}

module runtime './modules/runtime.bicep' = {
  name: 'fde-runtime-${suffix}'
  params: {
    location: location
    storageTags: preserveRuntimeTags ? union(tags, previousStorage!.tags ?? {}) : tags
    vaultTags: preserveRuntimeTags ? union(tags, previousVault!.tags ?? {}) : tags
    webPrincipalId: fresh ? identity!.outputs.principalId : existingIdentity!.properties.principalId
    monitorGroup: foundryGroup
    monitorName: monitorName
    webMonitorName: webMonitorName
    vaultName: vaultName
    storageName: storageName
  }
  dependsOn: [monitor]
}

@description('Nonsecret deployment context for the Hosted Agent release and gateway.bicep.')
output config object = {
  location: location
  site: siteName
  plan: planName
  identity: identityName
  group: foundryGroup
  account: accountName
  project: projectName
  monitor: monitorName
  webMonitor: webMonitorName
  vault: vaultName
  storage: storageName
  model: model
  dailyTurns: dailyTurns
  unlimited: fresh ? false : reuse.unlimited
  existingSite: !fresh
}