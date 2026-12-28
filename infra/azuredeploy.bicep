targetScope = 'resourceGroup'

metadata name = 'Azure FDE'
metadata description = 'Creates every Azure resource Azure FDE needs and installs the app. Sign-in is switched on afterwards with one command.'

@description('Azure region for all resources.')
@allowed([
  'swedencentral'
  'westeurope'
  'eastus'
  'eastus2'
  'southcentralus'
  'westus'
  'westus3'
  'australiaeast'
  'japaneast'
  'southeastasia'
])
param location string = 'swedencentral'

@description('Where AI models may process your text. DataZoneStandard stays inside the EU or US data zone of the chosen region where one exists. GlobalStandard can use any Azure region.')
@allowed(['DataZoneStandard', 'GlobalStandard'])
param modelProcessing string = 'DataZoneStandard'

@description('Model that writes the answers and designs. gpt-5.4-mini suits short questions only and is not recommended for design work.')
@allowed(['gpt-6.3-astra', 'gpt-6.1-sol', 'gpt-5.4', 'gpt-5.4-mini'])
param answerModel string = 'gpt-6.3-astra'

@description('Speed limit of the answer model, in thousands of tokens per minute. Ignored for gpt-5.4-mini, which uses chatCapacity. This is a ceiling, not a charge.')
@minValue(30)
@maxValue(1000)
param answerCapacity int = 300

@description('Speed limit of gpt-5.4-mini, which always reads documents and plans searches, in thousands of tokens per minute. This is a ceiling, not a charge.')
@minValue(30)
@maxValue(1000)
param chatCapacity int = 200

@description('Speed limit of the document indexing model, in thousands of tokens per minute.')
@minValue(10)
@maxValue(1000)
param embeddingCapacity int = 200

@description('Yes also records every question and answer in clear text in Application Insights, for anyone who can read that resource. Deleting a chat does not remove that copy. The site tells users before they ask.')
@allowed(['Yes', 'No'])
param recordConversations string = 'No'

@description('Days to keep each chat after its last answer. The administrator can read all saved chats, and users can delete their own. 0 turns saved chats off.')
@minValue(0)
@maxValue(3650)
param chatHistoryDays int = 90

@description('Private keeps document storage on a private network and works where company policy blocks public storage. Public costs less and adds the preview relationship graphs. Both require Microsoft sign-in.')
@allowed(['Private', 'Public'])
param storageNetwork string = 'Private'

@description('App Service size shared by the website and the document worker.')
@allowed(['B1', 'B2', 'B3', 'P0v3', 'P1v3'])
param appServiceSize string = 'B1'

var suffix = uniqueString(resourceGroup().id, 'azure-fde-enterprise')
var tags = { application: 'azure-fde-enterprise', installer: 'deploy-to-azure' }
var workspaceName = 'fde-workspace-${suffix}'
var workerName = 'fde-ingest-${suffix}'
var isPrivate = storageNetwork == 'Private'
var answerVersions = {
  'gpt-6.3-astra': '2026-12-11'
  'gpt-6.1-sol': '2026-09-29'
  'gpt-5.4': '2026-03-05'
}

func role(id string) string => subscriptionResourceId('Microsoft.Authorization/roleDefinitions', id)

module configuration './modules/managed-identity.bicep' = {
  name: 'fde-config-${suffix}'
  params: { managedIdentityName: 'id-fde-config-${suffix}', location: location, tags: tags }
}

module ingestion './modules/managed-identity.bicep' = {
  name: 'fde-ingest-${suffix}'
  params: { managedIdentityName: 'id-fde-ingest-${suffix}', location: location, tags: tags }
}

module retrieval './modules/managed-identity.bicep' = {
  name: 'fde-read-${suffix}'
  params: { managedIdentityName: 'id-fde-read-${suffix}', location: location, tags: tags }
}

resource vault 'Microsoft.KeyVault/vaults@2025-05-01' = {
  name: 'kv-fdek-${suffix}'
  location: location
  tags: tags
  properties: {
    tenantId: tenant().tenantId
    sku: { family: 'A', name: 'standard' }
    publicNetworkAccess: 'Enabled'
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 7
    accessPolicies: []
  }
}

module library './modules/knowledge-storage.bicep' = {
  name: 'fde-library-${suffix}'
  params: {
    name: 'stfdelib${suffix}'
    location: location
    tags: tags
    configurationPrincipal: configuration.outputs.principalId
    ingestionPrincipal: ingestion.outputs.principalId
    retrievalPrincipal: retrieval.outputs.principalId
    publicNetworkAccess: isPrivate ? 'Disabled' : 'Enabled'
  }
}

module network './modules/private-storage.bicep' = if (isPrivate) {
  name: 'fde-network-${suffix}'
  params: {
    suffix: suffix
    location: location
    tags: tags
    storageName: library.outputs.config.account
  }
}

module chats './modules/chat-history.bicep' = {
  name: 'fde-chats-${suffix}'
  params: { suffix: suffix }
  dependsOn: [library, configuration]
}

resource search 'Microsoft.Search/searchServices@2025-05-01' = {
  name: 'srch-fde-${suffix}'
  location: location
  tags: tags
  sku: { name: 'basic' }
  identity: { type: 'SystemAssigned' }
  properties: {
    disableLocalAuth: true
    publicNetworkAccess: 'enabled'
    semanticSearch: 'free'
    partitionCount: 1
    replicaCount: 1
  }
}

resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: 'ai-fdek-${suffix}'
  location: location
  tags: tags
  kind: 'AIServices'
  sku: { name: 'S0' }
  identity: { type: 'SystemAssigned' }
  properties: {
    customSubDomainName: 'ai-fdek-${suffix}'
    allowProjectManagement: true
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  parent: foundry
  name: 'fde-enterprise'
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: { displayName: 'Azure FDE' }
}

resource chat 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: 'gpt-5.4-mini'
  sku: { name: modelProcessing, capacity: chatCapacity }
  properties: {
    model: { format: 'OpenAI', name: 'gpt-5.4-mini', version: '2026-03-17' }
  }
  dependsOn: [project]
}

resource embedding 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: 'text-embedding-3-large'
  sku: { name: modelProcessing, capacity: embeddingCapacity }
  properties: {
    model: { format: 'OpenAI', name: 'text-embedding-3-large', version: '1' }
  }
  dependsOn: [chat]
}

resource answers 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = if (answerModel != 'gpt-5.4-mini') {
  parent: foundry
  // Azure checks names even when the condition is false, so this must differ from the chat deployment.
  name: answerModel == 'gpt-5.4-mini' ? 'not-used' : answerModel
  sku: { name: modelProcessing, capacity: answerCapacity }
  properties: {
    model: { format: 'OpenAI', name: answerModel, version: answerVersions[?answerModel] ?? '' }
  }
  dependsOn: [embedding]
}

module access './modules/knowledge-access.bicep' = {
  name: 'fde-access-${suffix}'
  params: {
    searchName: search.name
    foundryName: foundry.name
    searchPrincipal: search.identity.principalId
    configurationPrincipal: configuration.outputs.principalId
    ingestionPrincipal: ingestion.outputs.principalId
    retrievalPrincipal: retrieval.outputs.principalId
  }
  dependsOn: [answers]
}

module runtimeAccess './enterprise-runtime/modules/access.bicep' = {
  name: 'fde-runtime-access-${suffix}'
  params: {
    suffix: suffix
    reader: retrieval.outputs.principalId
    worker: ingestion.outputs.principalId
    delivery: ''
  }
  dependsOn: [library, answers]
}

module graphs './enterprise-runtime/graphs.bicep' = {
  name: 'fde-graphs-${suffix}'
  params: { suffix: suffix }
  dependsOn: [library, search, ingestion]
}

resource logs 'Microsoft.OperationalInsights/workspaces@2025-02-01' = {
  name: 'log-fdek-${suffix}'
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

resource monitor 'Microsoft.Insights/components@2020-02-02' = {
  name: 'appi-fdek-${suffix}'
  location: location
  tags: tags
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logs.id
  }
}

module insights './enterprise-runtime/modules/research-monitor.bicep' = {
  name: 'fde-research-monitor-${suffix}'
  params: { monitorName: monitor.name }
  dependsOn: [answers]
}

resource publishProject 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(monitor.id, project.id, 'publish-enterprise-project')
  scope: monitor
  properties: {
    principalId: project.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: role('3913510d-42f4-4e42-8a64-420c390055eb')
  }
}

resource invoke 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(project.id, 'id-fde-read-${suffix}', 'invoke-enterprise-research')
  scope: project
  properties: {
    principalId: retrieval.outputs.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: role('eed3b665-ab3a-47b6-8f48-c9382fb1dad6')
  }
}

@description('Lets the person who deploys finish setup: document reader defaults and the research agent.')
resource installer 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(foundry.id, deployer().objectId, 'finish-setup')
  scope: foundry
  properties: {
    principalId: deployer().objectId
    roleDefinitionId: role('53ca6127-db72-4b80-b1b0-d745d6d5456d')
  }
}

resource plan 'Microsoft.Web/serverfarms@2024-11-01' = {
  name: 'asp-fdek-${suffix}'
  location: location
  tags: tags
  kind: 'linux'
  sku: { name: appServiceSize, capacity: 1 }
  properties: { reserved: true }
}

var shared = {
  FDE_SETUP_PENDING: '1'
  FDE_ENABLE_KNOWLEDGE: '1'
  FDE_RUN_LIVE: '1'
  FDE_PILOT_LIVE: '0'
  FDE_AUTH_MODE: 'entra'
  FDE_INSTALLATION_SUFFIX: suffix
  FDE_ENTRA_TENANT_ID: tenant().tenantId
  FDE_MANAGED_IDENTITY: '1'
  FDE_LIBRARY_ACCOUNT: library.outputs.config.account
  FDE_LIBRARY_RESOURCE_ID: resourceId('Microsoft.Storage/storageAccounts', 'stfdelib${suffix}')
  FDE_ORIGINALS_CONTAINER: library.outputs.config.originals
  FDE_ANALYSIS_CONTAINER: library.outputs.config.analysis
  FDE_SOURCE_CATALOG: library.outputs.config.catalog
  FDE_INGESTION_QUEUE: library.outputs.config.queue
  FDE_FILE_SCAN_MODE: 'pilot'
  FDE_ENTITY_GRAPHS: isPrivate ? '0' : '1'
  FDE_IQ_SERVICE: search.name
  FDE_ACCOUNT: foundry.name
  FDE_DEPLOYMENT: chat.name
  FDE_ANALYSIS_DEPLOYMENT: chat.name
  FDE_EMBEDDING_DEPLOYMENT: embedding.name
  FDE_TRACE_PUBLIC_TURNS: '0'
  OTEL_SDK_DISABLED: 'true'
  OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT: 'false'
  APPLICATIONINSIGHTS_CONNECTION_STRING: monitor.properties.ConnectionString
  ApplicationInsightsAgent_EXTENSION_VERSION: '~3'
  SCM_DO_BUILD_DURING_DEPLOYMENT: 'true'
  ENABLE_ORYX_BUILD: 'true'
  ORYX_DISABLE_COMPRESSION: 'true'
}
var workspaceSettings = union(shared, {
  FDE_ENTERPRISE_ROLE: 'gateway'
  FDE_INTERACTIVE_DEPLOYMENT: answerModel
  FDE_TRACE_ENTERPRISE_TURNS: recordConversations == 'Yes' ? '1' : '0'
  FDE_CHAT_DAYS: chatHistoryDays > 0 ? string(chatHistoryDays) : ''
  FDE_IDENTITY_CLIENT_ID: retrieval.outputs.clientId
  FDE_CONFIG_CLIENT_ID: configuration.outputs.clientId
})
var workerSettings = union(shared, {
  FDE_ENTERPRISE_ROLE: 'worker'
  FDE_IDENTITY_CLIENT_ID: ingestion.outputs.clientId
  FDE_WORKSPACE_HOST: workspace.properties.defaultHostName
})
var siteTags = union(tags, { 'hidden-link: /app-insights-resource-id': monitor.id })
var siteDefaults = {
  linuxFxVersion: 'PYTHON|3.12'
  alwaysOn: true
  http20Enabled: true
  ftpsState: 'Disabled'
  minTlsVersion: '1.2'
  scmMinTlsVersion: '1.2'
  remoteDebuggingEnabled: false
}

resource workspace 'Microsoft.Web/sites@2024-11-01' = {
  name: workspaceName
  location: location
  tags: siteTags
  kind: 'app,linux'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', 'id-fde-config-${suffix}')}': {}
      '${resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', 'id-fde-read-${suffix}')}': {}
    }
  }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    clientAffinityEnabled: false
    virtualNetworkSubnetId: isPrivate ? network!.outputs.appsSubnet : null
    siteConfig: union(siteDefaults, {
      healthCheckPath: '/healthz'
      appSettings: map(items(workspaceSettings), setting => { name: setting.key, value: setting.value })
    })
  }
  dependsOn: [access, runtimeAccess, graphs, insights, chats]

  resource ftp 'basicPublishingCredentialsPolicies' = {
    name: 'ftp'
    properties: { allow: false }
  }
  resource scm 'basicPublishingCredentialsPolicies' = {
    name: 'scm'
    properties: { allow: false }
    dependsOn: [ftp]
  }
}

resource worker 'Microsoft.Web/sites@2024-11-01' = {
  name: workerName
  location: location
  tags: siteTags
  kind: 'app,linux'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', 'id-fde-ingest-${suffix}')}': {}
    }
  }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    clientAffinityEnabled: false
    virtualNetworkSubnetId: isPrivate ? network!.outputs.appsSubnet : null
    siteConfig: union(siteDefaults, {
      appSettings: map(items(workerSettings), setting => { name: setting.key, value: setting.value })
    })
  }

  resource ftp 'basicPublishingCredentialsPolicies' = {
    name: 'ftp'
    properties: { allow: false }
  }
  resource scm 'basicPublishingCredentialsPolicies' = {
    name: 'scm'
    properties: { allow: false }
    dependsOn: [ftp]
  }
}

resource workspaceLogs 'Microsoft.Web/sites/config@2024-11-01' = {
  parent: workspace
  name: 'logs'
  properties: { applicationLogs: { fileSystem: { level: 'Information' } } }
}

resource workerLogs 'Microsoft.Web/sites/config@2024-11-01' = {
  parent: worker
  name: 'logs'
  properties: { applicationLogs: { fileSystem: { level: 'Information' } } }
}

@description('Open this address after running the finish command.')
output website string = 'https://${workspace.properties.defaultHostName}'

@description('Paste this into Azure Cloud Shell to switch on sign-in.')
output finishCommand string = 'curl -fsSL https://raw.githubusercontent.com/roie9876/azure-fde/main/finish-setup.py -o finish-setup.py && python3 finish-setup.py'
