targetScope = 'resourceGroup'

@description('Original nonsecret K02 config output. Only the scan result queue and its empty topic are created.')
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

resource queues 'Microsoft.Storage/storageAccounts/queueServices@2025-06-01' existing = {
  parent: storage
  name: 'default'
}

resource receipts 'Microsoft.Storage/storageAccounts/queueServices/queues@2025-06-01' = {
  parent: queues
  name: 'scan-results'
  properties: {}
}

resource scans 'Microsoft.EventGrid/topics@2025-02-15' = {
  name: 'fde-scans-${suffix}'
  location: config.location
  tags: { application: 'azure-fde-enterprise' }
  identity: { type: 'SystemAssigned' }
  properties: {
    inputSchema: 'EventGridSchema'
    disableLocalAuth: true
    minimumTlsVersionAllowed: '1.2'
    publicNetworkAccess: 'Enabled'
  }
}

output scanTopicId string = scans.id
output scanQueueId string = receipts.id