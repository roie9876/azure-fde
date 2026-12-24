targetScope = 'resourceGroup'

param searchName string
param foundryName string
param searchPrincipal string
param configurationPrincipal string
param ingestionPrincipal string
param retrievalPrincipal string

resource search 'Microsoft.Search/searchServices@2025-05-01' existing = {
  name: searchName
}

resource foundry 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: foundryName
}

var searchServiceContributor = '7ca78c08-252a-4471-8644-bb5ff32d4ba0'
var searchIndexDataContributor = '8ebe5a00-799e-43f5-93ac-243d3dce84a7'
var searchIndexDataReader = '1407120a-92aa-4202-b7e9-c0e197c71c8f'
var openAIUser = '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
var contentUnderstandingReader = '379c52cb-64de-498c-8b5b-c6170d6c49d4'

var searchAccess = [
  { principal: configurationPrincipal, role: searchServiceContributor }
  { principal: ingestionPrincipal, role: searchIndexDataContributor }
  { principal: retrievalPrincipal, role: searchIndexDataReader }
]
resource searchGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for grant in searchAccess: {
  name: guid(search.id, grant.principal, grant.role)
  scope: search
  properties: {
    principalId: grant.principal
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
  }
}]

var modelAccess = [
  { principal: searchPrincipal, role: openAIUser }
  { principal: ingestionPrincipal, role: openAIUser }
  { principal: ingestionPrincipal, role: contentUnderstandingReader }
]
resource modelGrants 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for grant in modelAccess: {
  name: guid(foundry.id, grant.principal, grant.role)
  scope: foundry
  properties: {
    principalId: grant.principal
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', grant.role)
  }
}]