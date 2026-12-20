targetScope = 'resourceGroup'

@description('Region for the new Foundry account, project and Linux web app. Choose a region with quota for the selected model and App Service B1.')
param location string = resourceGroup().location

@description('OpenAI model to deploy in Microsoft Foundry. Access and Global Standard quota vary by subscription and region.')
@allowed([
  'gpt-5.4-mini'
  'gpt-6.3-astra'
])
param model string = 'gpt-5.4-mini'

@description('Global Standard model capacity units to allocate from your regional quota. Inference is billed by use.')
@minValue(1)
@maxValue(1000)
param modelCapacity int = 50

@description('Public HTTPS site without sign-in: anyone can consume these shared attempts per UTC day, including rejected questions. This is not a spending cap.')
@minValue(1)
@maxValue(100)
param dailyTurns int = 10

var versions = {
  'gpt-5.4-mini': '2026-03-17'
  'gpt-6.3-astra': '2026-12-11'
}
var suffix = uniqueString(resourceGroup().id, 'azure-fde')
var siteName = 'fde-${suffix}'
var identityName = 'id-fde-${suffix}'
var tags = { application: 'azure-fde' }
var packageUri = 'https://raw.githubusercontent.com/roie9876/azure-fde/main/infra/fde.zip'

resource foundry 'Microsoft.CognitiveServices/accounts@2026-11-01' = {
  name: 'ai-fde-${suffix}'
  kind: 'AIServices'
  location: location
  tags: tags
  sku: { name: 'S0' }
  identity: { type: 'SystemAssigned' }
  properties: {
    allowProjectManagement: true
    customSubDomainName: 'ai-fde-${suffix}'
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
  }
}

resource project 'Microsoft.CognitiveServices/accounts/projects@2026-11-01' = {
  parent: foundry
  name: 'azure-fde'
  location: location
  tags: tags
  identity: { type: 'SystemAssigned' }
  properties: { displayName: 'Azure FDE' }
}

resource inference 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = {
  parent: foundry
  name: model
  sku: {
    name: 'GlobalStandard'
    capacity: modelCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: model
      version: versions[model]
    }
  }
  dependsOn: [project]
}

module identity './modules/managed-identity.bicep' = {
  name: 'identity-${suffix}'
  params: {
    managedIdentityName: identityName
    location: location
    tags: tags
  }
}

module modelAccess './modules/role-assignments.bicep' = {
  name: 'inference-access-${suffix}'
  params: {
    modelAccount: foundry.name
    identityResourceId: resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', identityName)
    principalId: identity.outputs.principalId
  }
  dependsOn: [inference]
}

module plan './modules/app-service-plan.bicep' = {
  name: 'plan-${suffix}'
  params: {
    appServicePlanName: 'asp-fde-${suffix}'
    location: location
    tags: tags
  }
  dependsOn: [modelAccess]
}

module web './modules/app-service.bicep' = {
  name: 'web-${suffix}'
  params: {
    appServiceName: siteName
    location: location
    tags: tags
    appServicePlanId: plan.outputs.appServicePlanId
    identityId: identity.outputs.identityId
    identityClientId: identity.outputs.clientId
    modelAccount: foundry.name
    modelDeployment: inference.name
    dailyTurns: dailyTurns
  }
}

resource site 'Microsoft.Web/sites@2026-08-01' existing = {
  name: siteName
}

resource publish 'Microsoft.Web/sites/extensions@2022-09-01' = {
  name: 'onedeploy'
  parent: site
  properties: {
    type: 'zip'
    packageUri: packageUri
  }
  dependsOn: [web]
}

@description('Open the public FDE agent after the Python worker starts.')
output appUrl string = 'https://${web.outputs.defaultHostName}'
output foundryProjectId string = project.id
output modelDeployment string = inference.name