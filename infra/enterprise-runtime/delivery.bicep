targetScope = 'resourceGroup'

@description('Original K02 config for an existing installation with a verified scan queue and dedicated topic.')
param config object

var expected = uniqueString(resourceGroup().id, 'azure-fde-enterprise')
var checks = [
  config.enableKnowledge == true
  toLower(config.tenantId) == toLower(tenant().tenantId)
  toLower(config.plan) == toLower(resourceId('Microsoft.Web/serverfarms', 'asp-fdek-${expected}'))
  config.worker == 'fde-ingest-${expected}'
  config.library.account == 'stfdelib${expected}'
  config.library.queue == 'ingestion'
]
var suffix = contains(checks, false) ? fail('Expected the original K02 installation in this resource group.') : expected

resource storage 'Microsoft.Storage/storageAccounts@2025-06-01' existing = {
  name: 'stfdelib${suffix}'
}
resource scans 'Microsoft.EventGrid/topics@2025-02-15' existing = {
  name: 'fde-scans-${suffix}'
}

resource route 'Microsoft.EventGrid/topics/eventSubscriptions@2025-02-15' = {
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
          queueName: 'scan-results'
          queueMessageTimeToLiveInSeconds: 604800
        }
      }
    }
    retryPolicy: { maxDeliveryAttempts: 30, eventTimeToLiveInMinutes: 1440 }
  }
}