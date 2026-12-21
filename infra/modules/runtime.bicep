param location string
param storageTags object
param vaultTags object
param vaultName string
param storageName string
param webPrincipalId string
param monitorGroup string
param monitorName string
param webMonitorName string = ''

resource storage 'Microsoft.Storage/storageAccounts@2025-06-01' = {
  name: storageName
  location: location
  tags: storageTags
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    publicNetworkAccess: 'Enabled'
    networkAcls: { defaultAction: 'Allow', bypass: 'None' }
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    allowCrossTenantReplication: false
    defaultToOAuthAuthentication: true
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    accessTier: 'Hot'
  }
}

resource service 'Microsoft.Storage/storageAccounts/blobServices@2025-06-01' = {
  parent: storage
  name: 'default'
  properties: {
    deleteRetentionPolicy: { enabled: false }
    containerDeleteRetentionPolicy: { enabled: false }
    isVersioningEnabled: false
  }
}

resource jobs 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-06-01' = {
  parent: service
  name: 'jobs'
  properties: { publicAccess: 'None' }
}

resource expiry 'Microsoft.Storage/storageAccounts/managementPolicies@2025-06-01' = {
  parent: storage
  name: 'default'
  properties: {
    policy: {
      rules: [
        {
          enabled: true
          name: 'remove-abandoned-jobs'
          type: 'Lifecycle'
          definition: {
            filters: {
              blobTypes: ['blockBlob']
              prefixMatch: ['jobs/']
            }
            actions: {
              baseBlob: { delete: { daysAfterModificationGreaterThan: 1 } }
            }
          }
        }
      ]
    }
  }
}

resource writer 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(jobs.id, webPrincipalId, 'write-jobs')
  scope: jobs
  properties: {
    principalId: webPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
  }
}

resource vault 'Microsoft.KeyVault/vaults@2025-05-01' = {
  name: vaultName
  location: location
  tags: vaultTags
  properties: {
    tenantId: subscription().tenantId
    sku: { family: 'A', name: 'standard' }
    publicNetworkAccess: 'Enabled'
    networkAcls: { defaultAction: 'Allow', bypass: 'None' }
    enableRbacAuthorization: true
    enableSoftDelete: true
    enablePurgeProtection: true
    softDeleteRetentionInDays: 7
    accessPolicies: []
  }
}

resource monitor 'Microsoft.Insights/components@2020-02-02' existing = {
  scope: resourceGroup(monitorGroup)
  name: monitorName
}

resource agentSecret 'Microsoft.KeyVault/vaults/secrets@2025-05-01' = {
  parent: vault
  name: 'agent-monitor'
  properties: { value: monitor.properties.ConnectionString }
}

resource siteMonitor 'Microsoft.Insights/components@2020-02-02' existing = if (!empty(webMonitorName)) {
  name: webMonitorName
}

var webSecrets = empty(webMonitorName) ? [] : ['web-monitor', 'web-instrumentation']
resource siteSecrets 'Microsoft.KeyVault/vaults/secrets@2025-05-01' = [for secretName in webSecrets: {
  parent: vault
  name: secretName
  properties: {
    value: secretName == 'web-monitor' ? siteMonitor!.properties.ConnectionString : siteMonitor!.properties.InstrumentationKey
  }
}]

resource webReads 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for (secretName, index) in webSecrets: {
  name: guid(vault.id, secretName, webPrincipalId)
  scope: siteSecrets[index]
  properties: {
    principalId: webPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
  }
}]