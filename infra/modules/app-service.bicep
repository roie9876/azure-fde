param appServiceName string
param location string
param tags object
param appServicePlanId string
param identityId string
param identityClientId string
param modelAccount string
param modelDeployment string = 'gpt-6.3-astra'

@minValue(1)
@maxValue(100)
param dailyTurns int = 10
param unlimitedDailyTurns bool = false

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
    publicNetworkAccess: 'Enabled'
    httpsOnly: true
    clientAffinityEnabled: false
    siteConfig: {
      linuxFxVersion: 'PYTHON|3.12'
      alwaysOn: true
      http20Enabled: true
      remoteDebuggingEnabled: false
      healthCheckPath: '/healthz'
      minTlsVersion: '1.2'
      scmMinTlsVersion: '1.2'
      ftpsState: 'Disabled'
      httpLoggingEnabled: false
      detailedErrorLoggingEnabled: false
      requestTracingEnabled: false
      appCommandLine: 'python -m uvicorn research.app_service:create_app --factory --host 0.0.0.0 --port 8000 --workers 1 --no-access-log'
      appSettings: [
        { name: 'SCM_DO_BUILD_DURING_DEPLOYMENT', value: 'true' }
        { name: 'ENABLE_ORYX_BUILD', value: 'true' }
        { name: 'ORYX_DISABLE_COMPRESSION', value: 'true' }
        { name: 'WEBSITES_CONTAINER_START_TIME_LIMIT', value: '1800' }
        { name: 'WEBSITES_ENABLE_APP_SERVICE_STORAGE', value: 'true' }
        { name: 'FDE_AUTH_MODE', value: 'public' }
        { name: 'FDE_PUBLIC_DAILY_TURNS', value: string(dailyTurns) }
        { name: 'FDE_PUBLIC_UNLIMITED', value: unlimitedDailyTurns ? '1' : '0' }
        { name: 'FDE_ACCOUNT', value: modelAccount }
        { name: 'FDE_DEPLOYMENT', value: modelDeployment }
        { name: 'FDE_SCOPES', value: 'chat' }
        { name: 'FDE_MANAGED_IDENTITY', value: '1' }
        { name: 'FDE_IDENTITY_CLIENT_ID', value: identityClientId }
        { name: 'FDE_RUN_LIVE', value: '1' }
        { name: 'OTEL_SDK_DISABLED', value: 'true' }
      ]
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