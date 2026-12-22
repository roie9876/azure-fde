param appServiceName string
param location string
param tags object
param appServicePlanId string
param identityId string
param identityClientId string
param hostedEndpoint string
param jobAccount string
param vaultName string
param preserveSiteMonitoring bool = false

@minValue(1)
@maxValue(100)
param dailyTurns int = 10
param unlimitedDailyTurns bool = false

@description('Full design reviews allowed per UTC day. These cost far more than a normal answer.')
@minValue(0)
@maxValue(100)
param dailyDesigns int = 5

var telemetry = preserveSiteMonitoring ? [
  { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: '@Microsoft.KeyVault(VaultName=${vaultName};SecretName=web-monitor)' }
  { name: 'APPINSIGHTS_INSTRUMENTATIONKEY', value: '@Microsoft.KeyVault(VaultName=${vaultName};SecretName=web-instrumentation)' }
] : []

resource plan 'Microsoft.Web/serverfarms@2026-08-01' existing = {
  name: last(split(appServicePlanId, '/'))
}

resource appService 'Microsoft.Web/sites@2026-08-01' = {
  name: appServiceName
  location: location
  tags: tags
  kind: 'app,linux'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identityId}': {}
    }
  }
  properties: {
    serverFarmId: appServicePlanId
    keyVaultReferenceIdentity: identityId
    publicNetworkAccess: 'Enabled'
    httpsOnly: true
    clientAffinityEnabled: false
    siteConfig: {
      linuxFxVersion: 'PYTHON|3.12'
      // Free and Shared plans reject Always On.
      alwaysOn: !contains(['Free', 'Shared'], plan.sku.tier)
      http20Enabled: true
      remoteDebuggingEnabled: false
      healthCheckPath: '/healthz'
      minTlsVersion: '1.2'
      scmMinTlsVersion: '1.2'
      ftpsState: 'Disabled'
      httpLoggingEnabled: false
      detailedErrorLoggingEnabled: false
      requestTracingEnabled: false
      appCommandLine: 'python -m uvicorn pilot.app:create_app --factory --host 0.0.0.0 --port 8000 --workers 1 --no-access-log'
      appSettings: concat([
        { name: 'SCM_DO_BUILD_DURING_DEPLOYMENT', value: 'true' }
        { name: 'ENABLE_ORYX_BUILD', value: 'true' }
        { name: 'ORYX_DISABLE_COMPRESSION', value: 'true' }
        { name: 'WEBSITES_CONTAINER_START_TIME_LIMIT', value: '1800' }
        { name: 'WEBSITES_ENABLE_APP_SERVICE_STORAGE', value: 'true' }
        { name: 'FDE_AUTH_MODE', value: 'public' }
        { name: 'FDE_PUBLIC_DAILY_TURNS', value: string(dailyTurns) }
        { name: 'FDE_PUBLIC_UNLIMITED', value: unlimitedDailyTurns ? '1' : '0' }
        { name: 'FDE_PUBLIC_DAILY_DESIGNS', value: string(dailyDesigns) }
        { name: 'FDE_HOSTED_ENDPOINT', value: hostedEndpoint }
        { name: 'FDE_JOB_ACCOUNT', value: jobAccount }
        { name: 'FDE_PILOT_ATTACHMENTS', value: '1' }
        { name: 'FDE_TRACE_PUBLIC_TURNS', value: '1' }
        { name: 'FDE_ATTACHMENTS', value: '1' }
        { name: 'FDE_SCOPES', value: 'chat' }
        { name: 'FDE_MANAGED_IDENTITY', value: '1' }
        { name: 'FDE_IDENTITY_CLIENT_ID', value: identityClientId }
        { name: 'FDE_RUN_LIVE', value: '1' }
        { name: 'OTEL_SDK_DISABLED', value: 'true' }
        { name: 'OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT', value: 'false' }
      ], telemetry)
    }
  }
}

resource scmAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: appService
  name: 'scm'
  properties: {
    allow: false
  }
  dependsOn: [ftpAuth]
}

resource ftpAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-04-01' = {
  parent: appService
  name: 'ftp'
  properties: {
    allow: false
  }
}

output appServiceId string = appService.id
output defaultHostName string = appService.properties.defaultHostName