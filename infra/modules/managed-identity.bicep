param managedIdentityName string
param location string
param tags object

resource runtimeIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' = {
  name: managedIdentityName
  location: location
  tags: tags
}

output identityId string = runtimeIdentity.id
output clientId string = runtimeIdentity.properties.clientId
output principalId string = runtimeIdentity.properties.principalId