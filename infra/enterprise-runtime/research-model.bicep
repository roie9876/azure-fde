targetScope = 'resourceGroup'

@description('Data-zone capacity units for the public Enterprise research agent only.')
@minValue(1)
@maxValue(150)
param capacity int = 150

var suffix = uniqueString(resourceGroup().id, 'azure-fde-enterprise')

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: 'ai-fdek-${suffix}'
}

resource research 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: account
  name: 'gpt-6.3-astra'
  sku: { name: 'DataZoneStandard', capacity: capacity }
  properties: {
    model: { format: 'OpenAI', name: 'gpt-6.3-astra', version: '2026-12-11' }
  }
}