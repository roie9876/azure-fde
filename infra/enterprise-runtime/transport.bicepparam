using './transport.bicep'

param config = json(readEnvironmentVariable('FDE_K02_CONFIG'))