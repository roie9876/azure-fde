targetScope = 'resourceGroup'

@description('The nonsecret config output from the successful K02 installation in this resource group.')
param config object

@description('Application ID of the verified single-tenant FDE API. Not a service principal ID.')
@minLength(36)
@maxLength(36)
param apiId string

@description('Application ID of the verified PKCE browser registration.')
@minLength(36)
@maxLength(36)
param browserId string

@description('Reader and worker principal IDs, plus delivery for Defender. Leave empty for a fresh installation.')
param identityBindings object = {}

@description('Pilot accepts trusted synthetic inputs without requiring Defender result delivery.')
@allowed(['defender', 'pilot'])
param fileScanMode string = 'defender'

@description('Optional approved Application Insights component in this group. Setting it records public and private question and answer text for authorized trace readers.')
param turnTraceMonitorName string = ''

@description('Existing model deployment for interactive Enterprise chat, separate from ingestion and indexing.')
@allowed(['gpt-5.4-mini', 'gpt-6.3-astra'])
param interactiveDeployment string = 'gpt-5.4-mini'

@description('Build a preview entity graph for each published library. Deploy graphs.bicep first.')
param entityGraphs bool = false

resource turnMonitor 'Microsoft.Insights/components@2020-02-02' existing = if (!empty(turnTraceMonitorName)) {
  name: turnTraceMonitorName
}

var scanRequired = fileScanMode == 'defender'
var expected = uniqueString(resourceGroup().id, 'azure-fde-enterprise')
var accessName = 'fde-runtime-access-${expected}'
var completedAccess = identityBindings.?completedAccess ?? ''
var deferDelivery = identityBindings.?deferDelivery ?? false
var identifiers = [toLower(tenant().tenantId), toLower(config.initialAdminId), toLower(apiId), toLower(browserId)]
var checks = [
  config.enableKnowledge == true
  scanRequired || (empty(completedAccess) && !deferDelivery && !contains(identityBindings, 'delivery'))
  !scanRequired || empty(identityBindings) || !empty(identityBindings.?delivery ?? '')
  empty(completedAccess) || (completedAccess == accessName && contains(identityBindings, 'reader') && contains(identityBindings, 'worker') && contains(identityBindings, 'delivery'))
  !deferDelivery || completedAccess == accessName
  toLower(config.tenantId) == identifiers[0]
  contains(['User', 'Group'], config.initialAdminType)
  length(config.initialAdminId) == 36
  length(union(identifiers, identifiers)) == 4
  !contains(identifiers, '00000000-0000-0000-0000-000000000000')
  toLower(config.plan) == toLower(resourceId('Microsoft.Web/serverfarms', 'asp-fdek-${expected}'))
  config.worker == 'fde-ingest-${expected}'
  config.account == 'ai-fdek-${expected}'
  config.search == 'srch-fde-${expected}'
  config.library.account == 'stfdelib${expected}'
  config.library.originals == 'originals'
  config.library.analysis == 'analysis'
  config.library.catalog == 'FdeSources'
  config.library.queue == 'ingestion'
  config.project == 'fde-enterprise'
  config.planner == 'gpt-5.4-mini'
  config.embedding == 'text-embedding-3-large'
  toLower(config.identities.configuration) == toLower(resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', 'id-fde-config-${expected}'))
  toLower(config.identities.ingestion) == toLower(resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', 'id-fde-ingest-${expected}'))
  toLower(config.identities.retrieval) == toLower(resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', 'id-fde-read-${expected}'))
]
var suffix = contains(checks, false) ? fail('Check the K02 resource group, tenant, registrations and dedicated identities.') : expected
var tags = { application: 'azure-fde-enterprise' }
var gatewayName = 'fde-workspace-${suffix}'

resource plan 'Microsoft.Web/serverfarms@2024-11-01' existing = {
  name: 'asp-fdek-${suffix}'
}

resource configuration 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: 'id-fde-config-${suffix}'
}

resource reader 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: 'id-fde-read-${suffix}'
}

resource workerIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: 'id-fde-ingest-${suffix}'
}

resource storage 'Microsoft.Storage/storageAccounts@2025-06-01' existing = {
  name: 'stfdelib${suffix}'
}

resource queues 'Microsoft.Storage/storageAccounts/queueServices@2025-06-01' existing = {
  parent: storage
  name: 'default'
}

resource receipts 'Microsoft.Storage/storageAccounts/queueServices/queues@2025-06-01' existing = {
  parent: queues
  name: 'scan-results'
}

resource scans 'Microsoft.EventGrid/topics@2025-02-15' existing = {
  name: 'fde-scans-${suffix}'
}

var currentIdentities = {
  reader: reader.properties.principalId
  worker: workerIdentity.properties.principalId
  delivery: scanRequired ? scans.identity.principalId : ''
}
var bindings = empty(identityBindings) ? currentIdentities : identityBindings

module access './modules/access.bicep' = if (empty(completedAccess)) {
  name: accessName
  params: {
    suffix: suffix
    reader: bindings.reader
    worker: bindings.worker
    delivery: bindings.?delivery ?? ''
  }
}

resource delivery 'Microsoft.EventGrid/topics/eventSubscriptions@2025-02-15' = if (scanRequired && !deferDelivery) {
  parent: scans
  name: 'malware-results-${suffix}'
  properties: {
    eventDeliverySchema: 'EventGridSchema'
    filter: { includedEventTypes: ['Microsoft.Security.MalwareScanningResult'] }
    deliveryWithResourceIdentity: {
      identity: { type: 'SystemAssigned' }
      destination: {
        endpointType: 'StorageQueue'
        properties: {
          resourceId: storage.id
          queueName: receipts.name
          queueMessageTimeToLiveInSeconds: 604800
        }
      }
    }
    retryPolicy: { maxDeliveryAttempts: 30, eventTimeToLiveInMinutes: 1440 }
  }
  dependsOn: [access]
}

var shared = {
  FDE_ENABLE_KNOWLEDGE: '1'
  FDE_RUN_LIVE: '0'
  FDE_PILOT_LIVE: '0'
  FDE_AUTH_MODE: 'entra'
  FDE_INSTALLATION_SUFFIX: suffix
  FDE_ENTRA_TENANT_ID: identifiers[0]
  FDE_INITIAL_ADMIN_ID: identifiers[1]
  FDE_INITIAL_ADMIN_TYPE: config.initialAdminType
  FDE_ENTRA_API_ID: identifiers[2]
  FDE_ENTRA_CLIENT_ID: identifiers[3]
  FDE_MANAGED_IDENTITY: '1'
  FDE_LIBRARY_ACCOUNT: storage.name
  FDE_ORIGINALS_CONTAINER: config.library.originals
  FDE_ANALYSIS_CONTAINER: config.library.analysis
  FDE_SOURCE_CATALOG: config.library.catalog
  FDE_INGESTION_QUEUE: config.library.queue
  FDE_IQ_SERVICE: config.search
  FDE_ACCOUNT: config.account
  FDE_DEPLOYMENT: config.planner
  FDE_ANALYSIS_DEPLOYMENT: config.planner
  FDE_EMBEDDING_DEPLOYMENT: config.embedding
  FDE_TRACE_PUBLIC_TURNS: '0'
  OTEL_SDK_DISABLED: 'true'
  OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT: 'false'
  SCM_DO_BUILD_DURING_DEPLOYMENT: 'true'
  ENABLE_ORYX_BUILD: 'true'
  ORYX_DISABLE_COMPRESSION: 'true'
  WEBJOBS_STOPPED: '1'
}
var fileSettings = scanRequired ? { FDE_SCAN_TOPIC: scans.id } : {
  FDE_FILE_SCAN_MODE: 'pilot'
  FDE_LIBRARY_RESOURCE_ID: storage.id
}
var turnSettings = empty(turnTraceMonitorName) ? {} : {
  FDE_TRACE_ENTERPRISE_TURNS: '1'
  APPLICATIONINSIGHTS_CONNECTION_STRING: turnMonitor!.properties.ConnectionString
}
var graphSettings = entityGraphs ? { FDE_ENTITY_GRAPHS: '1' } : {}
var gatewaySettings = union(shared, fileSettings, turnSettings, graphSettings, {
  FDE_ENTERPRISE_ROLE: 'gateway'
  FDE_INTERACTIVE_DEPLOYMENT: interactiveDeployment
  FDE_IDENTITY_CLIENT_ID: reader.properties.clientId
  FDE_CONFIG_CLIENT_ID: configuration.properties.clientId
})

resource gateway 'Microsoft.Web/sites@2024-11-01' = {
  name: gatewayName
  kind: 'app,linux'
  location: config.location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${configuration.id}': {}
      '${reader.id}': {}
    }
  }
  properties: {
    enabled: false
    scmSiteAlsoStopped: true
    serverFarmId: plan.id
    publicNetworkAccess: 'Enabled'
    httpsOnly: true
    clientAffinityEnabled: false
    siteConfig: {
      linuxFxVersion: 'PYTHON|3.12'
      alwaysOn: true
      http20Enabled: true
      ftpsState: 'Disabled'
      minTlsVersion: '1.2'
      scmMinTlsVersion: '1.2'
      healthCheckPath: '/healthz'
      remoteDebuggingEnabled: false
      detailedErrorLoggingEnabled: false
      httpLoggingEnabled: false
      requestTracingEnabled: false
      ipSecurityRestrictionsDefaultAction: 'Deny'
      scmIpSecurityRestrictionsDefaultAction: 'Deny'
      scmIpSecurityRestrictionsUseMain: false
      appCommandLine: 'python -m uvicorn fde.azure_runtime:create_gateway --factory --host 0.0.0.0 --port 8000 --workers 1 --proxy-headers --no-access-log'
      appSettings: map(items(gatewaySettings), setting => { name: setting.key, value: setting.value })
    }
  }
  dependsOn: [access, delivery]
}

resource ftpAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: gateway
  name: 'ftp'
  properties: { allow: false }
}

resource scmAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: gateway
  name: 'scm'
  properties: { allow: false }
  dependsOn: [ftpAuth]
}

@description('Inactive worker handoff only. The existing K02 site and its settings are not updated by this template.')
output workerSettings object = union(shared, fileSettings, graphSettings, {
  FDE_ENTERPRISE_ROLE: 'worker'
  FDE_IDENTITY_CLIENT_ID: workerIdentity.properties.clientId
  FDE_WORKSPACE_HOST: gateway.properties.defaultHostName
})
@description('Review-only worker site configuration fields. Preserve the existing disabled site and its ingress restrictions.')
output workerSiteConfig object = {
  alwaysOn: true
  appCommandLine: 'python -m uvicorn fde.azure_runtime:create_worker --factory --host 0.0.0.0 --port 8000 --workers 1 --no-proxy-headers --no-access-log'
}
output gatewayId string = gateway.id
output workspaceHost string = gateway.properties.defaultHostName
output scanTopicId string = scanRequired ? scans.id : ''