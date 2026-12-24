using './delivery.bicep'

param config = json(readEnvironmentVariable('FDE_K02_CONFIG'))