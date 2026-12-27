targetScope = 'resourceGroup'

@description('Dedicated enterprise installation. Select a region supporting Search, Content Understanding and both model deployments.')
@minLength(2)
param location string

@minLength(36)
@maxLength(36)
param tenantId string

@description('Bootstrap application administrator, not an Azure role assignment.')
@minLength(36)
@maxLength(36)
param initialAdminId string

@allowed(['User', 'Group'])
param initialAdminType string

@description('Explicit processing boundary for planning and generative analysis. Check model availability and customer policy before deployment.')
@allowed(['DataZoneStandard', 'GlobalStandard'])
param chatSku string

@minValue(1)
@maxValue(1000)
param chatCapacity int = 200

@minValue(1)
@maxValue(1000)
param embeddingCapacity int = 10

var validTenant = toLower(tenantId) == toLower(tenant().tenantId)
var validAdmin = toLower(initialAdminId) != toLower(tenantId) && initialAdminId != '00000000-0000-0000-0000-000000000000'
var suffix = validTenant && validAdmin ? uniqueString(resourceGroup().id, 'azure-fde-enterprise') : fail('Check the enterprise tenant and initial administrator.')
var tags = { application: 'azure-fde-enterprise' }
var ingestionName = 'id-fde-ingest-${suffix}'
var ingestionId = resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', ingestionName)

module configuration './modules/managed-identity.bicep' = {
  name: 'fde-config-${suffix}'
  params: { managedIdentityName: 'id-fde-config-${suffix}', location: location, tags: tags }
}

module ingestion './modules/managed-identity.bicep' = {
  name: 'fde-ingest-${suffix}'
  params: { managedIdentityName: ingestionName, location: location, tags: tags }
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
    enablePurgeProtection: true
    softDeleteRetentionInDays: 90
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
  }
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
  properties: { displayName: 'FDE Enterprise' }
}

resource chat 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: 'gpt-5.4-mini'
  sku: { name: chatSku, capacity: chatCapacity }
  properties: {
    model: { format: 'OpenAI', name: 'gpt-5.4-mini', version: '2026-03-17' }
  }
  dependsOn: [project]
}

resource embedding 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: 'text-embedding-3-large'
  sku: { name: 'Standard', capacity: embeddingCapacity }
  properties: {
    model: { format: 'OpenAI', name: 'text-embedding-3-large', version: '1' }
  }
  dependsOn: [chat]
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
  dependsOn: [embedding]
}

resource plan 'Microsoft.Web/serverfarms@2024-11-01' = {
  name: 'asp-fdek-${suffix}'
  location: location
  tags: tags
  kind: 'linux'
  sku: { name: 'B1', tier: 'Basic', capacity: 1 }
  properties: { reserved: true }
}

resource worker 'Microsoft.Web/sites@2024-11-01' = {
  name: 'fde-ingest-${suffix}'
  location: location
  tags: tags
  kind: 'app,linux'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${ingestionId}': {}
    }
  }
  properties: {
    serverFarmId: plan.id
    enabled: false
    httpsOnly: true
    publicNetworkAccess: 'Enabled'
    siteConfig: {
      linuxFxVersion: 'PYTHON|3.12'
      ftpsState: 'Disabled'
      minTlsVersion: '1.2'
      scmMinTlsVersion: '1.2'
      ipSecurityRestrictionsDefaultAction: 'Deny'
      scmIpSecurityRestrictionsDefaultAction: 'Deny'
      remoteDebuggingEnabled: false
      httpLoggingEnabled: false
      detailedErrorLoggingEnabled: false
      requestTracingEnabled: false
      appSettings: [
        { name: 'WEBJOBS_STOPPED', value: '1' }
        { name: 'FDE_RUN_LIVE', value: '0' }
        { name: 'FDE_ENABLE_KNOWLEDGE', value: '1' }
        { name: 'FDE_AUTH_MODE', value: 'entra' }
        { name: 'FDE_ENTRA_TENANT_ID', value: tenantId }
        { name: 'FDE_INITIAL_ADMIN_ID', value: initialAdminId }
        { name: 'FDE_INITIAL_ADMIN_TYPE', value: initialAdminType }
        { name: 'FDE_TRACE_PUBLIC_TURNS', value: '0' }
        { name: 'OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT', value: 'false' }
        { name: 'FDE_MANAGED_IDENTITY', value: '1' }
        { name: 'FDE_IDENTITY_CLIENT_ID', value: ingestion.outputs.clientId }
        { name: 'FDE_LIBRARY_ACCOUNT', value: library.outputs.config.account }
        { name: 'FDE_ORIGINALS_CONTAINER', value: library.outputs.config.originals }
        { name: 'FDE_ANALYSIS_CONTAINER', value: library.outputs.config.analysis }
        { name: 'FDE_SOURCE_CATALOG', value: library.outputs.config.catalog }
        { name: 'FDE_INGESTION_QUEUE', value: library.outputs.config.queue }
        { name: 'FDE_ACCOUNT', value: foundry.name }
        { name: 'FDE_IQ_SERVICE', value: search.name }
        { name: 'FDE_ANALYSIS_DEPLOYMENT', value: chat.name }
        { name: 'FDE_EMBEDDING_DEPLOYMENT', value: embedding.name }
      ]
    }
  }
  dependsOn: [access]
}

resource ftpAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: worker
  name: 'ftp'
  properties: { allow: false }
}

resource scmAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: worker
  name: 'scm'
  properties: { allow: false }
  dependsOn: [ftpAuth]
}

@description('Nonsecret installation handoff. Verify analyzer defaults through the Content Understanding data plane before enabling ingestion.')
output config object = {
  enableKnowledge: true
  location: location
  tenantId: tenantId
  initialAdminId: initialAdminId
  initialAdminType: initialAdminType
  identities: {
    configuration: configuration.outputs.identityId
    ingestion: ingestion.outputs.identityId
    retrieval: retrieval.outputs.identityId
  }
  vault: vault.name
  library: library.outputs.config
  worker: worker.name
  plan: plan.id
  search: search.name
  account: foundry.name
  project: project.name
  chatSku: chatSku
  planner: chat.name
  embedding: embedding.name
  requiredAnalyzerDefaults: {
    modelDeployments: {
      'prebuilt-analyzer-completion-mini': chat.name
      'prebuilt-analyzer-embedding': embedding.name
    }
  }
}