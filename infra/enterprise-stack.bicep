targetScope = 'resourceGroup'

@description('Region approved for this new enterprise installation.')
param location string

@minLength(36)
@maxLength(36)
param initialAdminId string

@allowed(['User', 'Group'])
param initialAdminType string

@description('Single-tenant FDE API application (client) ID, not its object ID.')
@minLength(36)
@maxLength(36)
param apiId string

@description('Single-tenant FDE browser application (client) ID. No redirect URI is needed at creation.')
@minLength(36)
@maxLength(36)
param browserId string

@allowed(['DataZoneStandard', 'GlobalStandard'])
param chatSku string

@minValue(1)
@maxValue(1000)
param chatCapacity int = 200

@minValue(1)
@maxValue(1000)
param embeddingCapacity int = 10

@description('Select pilot only for trusted synthetic material. This does not change Defender for Storage protection.')
@allowed(['defender', 'pilot'])
param fileScanMode string = 'defender'

var identifiers = [toLower(tenant().tenantId), toLower(initialAdminId), toLower(apiId), toLower(browserId)]
var valid = length(union(identifiers, identifiers)) == 4 && !contains(identifiers, '00000000-0000-0000-0000-000000000000')

module foundation './enterprise.bicep' = {
  name: 'fde-enterprise-foundation'
  params: {
    location: location
    tenantId: tenant().tenantId
    initialAdminId: valid ? initialAdminId : fail('Expected distinct tenant, administrator and application IDs.')
    initialAdminType: initialAdminType
    chatSku: chatSku
    chatCapacity: chatCapacity
    embeddingCapacity: embeddingCapacity
  }
}

module transport './enterprise-runtime/transport.bicep' = if (fileScanMode == 'defender') {
  name: 'fde-enterprise-transport'
  params: { config: foundation.outputs.config }
}

module workspace './enterprise-runtime/main.bicep' = {
  name: 'fde-enterprise-workspace'
  params: {
    config: foundation.outputs.config
    apiId: apiId
    browserId: browserId
    fileScanMode: fileScanMode
  }
  dependsOn: [transport]
}

output config object = union(foundation.outputs.config, { registrationScope: toLower(resourceGroup().id) })
output gatewayId string = workspace.outputs.gatewayId
output workspaceHost string = workspace.outputs.workspaceHost
output workerSettings object = workspace.outputs.workerSettings
output workerSiteConfig object = workspace.outputs.workerSiteConfig
output scanTopicId string = workspace.outputs.scanTopicId