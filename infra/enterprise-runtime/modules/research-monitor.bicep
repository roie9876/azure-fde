targetScope = 'resourceGroup'

@description('Existing workspace-backed Application Insights component for the Enterprise project.')
@minLength(1)
param monitorName string

var suffix = uniqueString(resourceGroup().id, 'azure-fde-enterprise')

resource account 'Microsoft.CognitiveServices/accounts@2026-11-01' existing = {
  name: 'ai-fdek-${suffix}'
}
resource project 'Microsoft.CognitiveServices/accounts/projects@2026-11-01' existing = {
  parent: account
  name: 'fde-enterprise'
}
resource monitor 'Microsoft.Insights/components@2020-02-02' existing = {
  name: monitorName
}

resource insights 'Microsoft.CognitiveServices/accounts/projects/connections@2026-11-15-preview' = {
  parent: project
  name: monitorName
  properties: {
    category: 'AppInsights'
    authType: 'ProjectManagedIdentity'
    target: monitor.id
    isSharedToAll: false
    metadata: {
      ApiType: 'Azure'
      ResourceId: monitor.id
      ApplicationInsightsConnectionString: monitor.properties.ConnectionString
    }
  }
}