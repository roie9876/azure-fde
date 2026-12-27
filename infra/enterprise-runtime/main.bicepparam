using './main.bicep'

param turnTraceMonitorName = ''
param interactiveDeployment = 'gpt-5.4-mini'
param entityGraphs = false

param config = json(readEnvironmentVariable('FDE_K02_CONFIG'))
param apiId = readEnvironmentVariable('FDE_ENTRA_API_ID')
param browserId = readEnvironmentVariable('FDE_ENTRA_CLIENT_ID')
param identityBindings = json(readEnvironmentVariable('FDE_WORKSPACE_IDENTITIES', '{}'))
param fileScanMode = readEnvironmentVariable('FDE_FILE_SCAN_MODE', 'defender')