"""Deploy FDE resources with Bicep and publish the separately staged Foundry and web packages."""

import argparse
import json
import os
import re
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import httpx

from package import ROOT, build, stage_agent


AGENT = 'fde-background-pilot'
PILOT = ROOT / 'pilot'


def command(*args, cwd=ROOT):
    environment = dict(os.environ, AZURE_DEV_USER_AGENT='microsoft_foundry_skill')
    result = subprocess.run(args, cwd=cwd, env=environment, capture_output=True, text=True)
    if result.returncode:
        codes = re.findall(r'(?i)\b(?:code|status)\W{1,6}([a-z0-9_.-]{3,70})', result.stderr)
        raise RuntimeError(f'{" ".join(args[:3])} failed ({result.returncode}): {", ".join(codes[:5])}. '
                           'Inspect the deployment status before retrying.')
    return result.stdout.strip()


def az(subscription, *args):
    data = command('az', *args, '--subscription', subscription, '--only-show-errors', '--output', 'json')
    return json.loads(data) if data else None


def azd(*args):
    return command('azd', *args, '--no-prompt', cwd=PILOT)


def configure(subscription, config):
    account = az(subscription, 'account', 'show', '--query', '{id:id,tenant:tenantId,state:state}')
    if account['state'] != 'Enabled' or account['id'].lower() != subscription.lower():
        raise ValueError('The selected subscription is not enabled.')
    group, name, project = config['group'], config['account'], config['project']
    project_id = (f'/subscriptions/{subscription}/resourceGroups/{group}/providers/'
                  f'Microsoft.CognitiveServices/accounts/{name}/projects/{project}')
    project_url = f'https://{name}.services.ai.azure.com/api/projects/{project}'
    values = dict(AZURE_SUBSCRIPTION_ID=subscription, AZURE_TENANT_ID=account['tenant'],
                  AZURE_LOCATION=config['location'], AZURE_RESOURCE_GROUP=group,
                  AZURE_AI_ACCOUNT_NAME=name, AZURE_AI_PROJECT_NAME=project,
                  AZURE_AI_PROJECT_ID=project_id, AZURE_AI_PROJECT_ENDPOINT=project_url,
                  FOUNDRY_PROJECT_ENDPOINT=project_url,
                  AZURE_AI_MODEL_DEPLOYMENT_NAME=config['model'], FDE_JOB_ACCOUNT=config['storage'],
                  FDE_VAULT=config['vault'], AZURE_APPLICATION_INSIGHTS_RESOURCE_ID=(
                      f'/subscriptions/{subscription}/resourceGroups/{group}/providers/Microsoft.Insights/components/{config["monitor"]}'))
    env = 'fde-' + config['storage']
    stage_agent()
    azd('auth', 'login', '--check-status')
    existing = json.loads(azd('env', 'list', '--output', 'json'))
    if not any(item.get('Name', item.get('name')) == env for item in existing):
        azd('env', 'new', env, '--subscription', subscription, '--location', config['location'])
    current = json.loads(azd('env', 'get-values', '-e', env, '--output', 'json'))
    for key in ('AZURE_SUBSCRIPTION_ID', 'AZURE_TENANT_ID', 'AZURE_AI_PROJECT_ID', 'AZURE_AI_PROJECT_ENDPOINT',
                'FOUNDRY_PROJECT_ENDPOINT'):
        if current.get(key) and current[key].lower() != values[key].lower():
            raise ValueError(f'Existing pilot {key} belongs to another target.')
    for key, value in values.items():
        if current.get(key) != value:
            azd('env', 'set', key, value, '-e', env)
    saved = json.loads(azd('env', 'get-values', '-e', env, '--output', 'json'))
    if any(saved.get(key) != value for key, value in values.items()):
        raise RuntimeError('The azd environment does not match the intended release.')
    resolved = json.loads(azd('ai', 'project', 'show', '-e', env, '--output', 'json'))
    if project_url not in resolved.values():
        raise RuntimeError('Foundry resolved an unexpected project endpoint.')
    print(f'Checked pilot environment {env}: {name}/{project}, {config["model"]}.')
    return env


def foundation(subscription, group):
    record = az(subscription, 'deployment', 'group', 'show', '-g', group, '-n', 'fde-foundation',
                '--query', '{state:properties.provisioningState,config:properties.outputs.config.value}')
    if record['state'] != 'Succeeded' or not record['config']:
        raise RuntimeError('Expected a successful fde-foundation deployment.')
    return record['config']


def active_agent(subscription, config, env):
    project = f'https://{config["account"]}.services.ai.azure.com/api/projects/{config["project"]}'
    record = az(subscription, 'rest', '--method', 'get', '--resource', 'https://ai.azure.com',
                '--url', f'{project}/agents/{AGENT}?api-version=v1', '--query',
                '{name:name,version:versions.latest.version,status:versions.latest.status,'
                'kind:versions.latest.definition.kind,principal:instance_identity.principal_id,'
                'protocols:agent_endpoint.protocols,auth:agent_endpoint.authorization_schemes[].type,'
                'settings:versions.latest.definition.environment_variables.{account:FDE_PILOT_ACCOUNT,'
                'model:FDE_PILOT_DEPLOYMENT,vault:FDE_VAULT,storage:FDE_JOB_ACCOUNT,'
                'layout:FDE_PDF_ANALYZER,turns:FDE_TRACE_PUBLIC_TURNS,'
                'metadata:FDE_TRACE_METADATA,capture:OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT}}')
    expected = {key: config[key] for key in ('account', 'model', 'vault', 'storage')}
    if (record['name'] != AGENT or record['kind'] != 'hosted' or record['status'] not in ('active', 'deployed')
            or record['auth'] != ['Entra'] or record['protocols'] != ['invocations']
            or record['settings'] != dict(expected, metadata='1', capture='false', layout='prebuilt-layout', turns='1')):
        raise RuntimeError('Expected the active Entra-only hosted FDE version with matching deployment settings.')
    principal = str(UUID(record['principal']))
    version = str(int(record['version']))
    saved = json.loads(azd('env', 'get-values', '-e', env, '--output', 'json'))
    for field, value in [('NAME', AGENT), ('VERSION', version)]:
        key = f'AGENT_{AGENT.upper().replace("-", "_")}_{field}'
        if not saved.get(key):
            azd('env', 'set', key, value, '-e', env)
        elif saved[key] != value:
            raise RuntimeError('Agent binding differs from the active Foundry record. Check the selected environment.')
    found = json.loads(azd('ai', 'agent', 'show', AGENT, '-e', env, '--output', 'json'))
    if found['name'] != AGENT or str(found['version']) != version or found['status'] != record['status']:
        raise RuntimeError('The active agent differs from the version resolved by azd.')
    print(f'Foundry confirmed {AGENT}:{version}, Entra-only Invocations.')
    return principal


def deploy_template(subscription, group, name, template, parameters, *, apply):
    inputs = [f'{key}={json.dumps(value, separators=(",", ":")) if not isinstance(value, str) else value}'
              for key, value in parameters.items()]
    options = ['-g', group, '-n', name, '--template-file', str(ROOT / 'infra' / template), '--parameters', *inputs]
    az(subscription, 'deployment', 'group', 'validate', *options, '--query', 'properties.provisioningState')
    preview = az(subscription, 'deployment', 'group', 'what-if', *options, '--result-format', 'ResourceIdOnly',
                 '--no-pretty-print')
    changes = preview.get('changes') or preview.get('properties', {}).get('changes', [])
    if not changes or preview.get('error'):
        raise RuntimeError(f'No usable ARM preview for {name}.')
    counts = Counter(change['changeType'] for change in changes)
    print(f'{name} preview: {dict(counts)}', flush=True)
    if counts['Delete']:
        raise RuntimeError('Unexpected deletion in the ARM preview.')
    if apply:
        result = az(subscription, 'deployment', 'group', 'create', *options, '--mode', 'Incremental',
                    '--query', '{state:properties.provisioningState,outputs:properties.outputs}')
        if result['state'] != 'Succeeded':
            raise RuntimeError(f'Check the state of {name} before retrying.')
        return {key: item['value'] for key, item in result['outputs'].items()}
    return changes


def gateway(subscription, group, config, principal, *, activate, apply):
    parameters = dict(config=config, agentPrincipalId=principal, activate=activate)
    return deploy_template(subscription, group, 'fde-gateway' if activate else 'fde-permissions',
                           'gateway.bicep', parameters, apply=apply)


def verify_roles(subscription, group, config, principal):
    web = az(subscription, 'identity', 'show', '-g', group, '-n', config['identity'], '--query', 'principalId')
    local = f'/subscriptions/{subscription}/resourceGroups/{group}/providers'
    remote = f'/subscriptions/{subscription}/resourceGroups/{config["group"]}/providers'
    jobs = f'{local}/Microsoft.Storage/storageAccounts/{config["storage"]}/blobServices/default/containers/jobs'
    secrets = f'{local}/Microsoft.KeyVault/vaults/{config["vault"]}/secrets'
    account = f'{remote}/Microsoft.CognitiveServices/accounts/{config["account"]}'
    monitor = f'{remote}/Microsoft.Insights/components/{config["monitor"]}'
    grants = {
        web: [(jobs, 'Storage Blob Data Contributor'), (f'{account}/projects/{config["project"]}', 'Foundry Agent Consumer')],
        principal: [(jobs, 'Storage Blob Data Reader'), (secrets + '/agent-monitor', 'Key Vault Secrets User'),
                    (account, 'Cognitive Services Content Understanding Reader'),
                    (account, 'Cognitive Services OpenAI User'), (monitor, 'Monitoring Metrics Publisher')],
    }
    if config['webMonitor']:
        grants[web].extend((secrets + '/' + key, 'Key Vault Secrets User') for key in ('web-monitor', 'web-instrumentation'))
    for identity, required in grants.items():
        roles = az(subscription, 'role', 'assignment', 'list', '--assignee-object-id', identity, '--all',
                   '--query', '[].[scope,roleDefinitionName]')
        live = {(scope.lower(), role) for scope, role in roles}
        missing = [role for scope, role in required if (scope.lower(), role) not in live]
        if missing:
            raise RuntimeError(f'Role assignments not yet visible: {missing}. Recheck before switching traffic.')
        print(f'Confirmed {len(required)} scoped grants for the {"web app" if identity == web else "agent"}.')


def verify_network(subscription, group, config):
    vault = az(subscription, 'keyvault', 'show', '-g', group, '-n', config['vault'], '--query',
               'properties.{network:publicNetworkAccess,rule:networkAcls.defaultAction,rbac:enableRbacAuthorization}')
    storage = az(subscription, 'storage', 'account', 'show', '-g', group, '-n', config['storage'], '--query',
                 '{network:publicNetworkAccess,rule:networkRuleSet.defaultAction,anonymous:allowBlobPublicAccess,keys:allowSharedKeyAccess}')
    for name, resource in [('Key Vault', vault), ('Storage', storage)]:
        if resource['network'] != 'Enabled' or resource['rule'] not in (None, 'Allow'):
            raise RuntimeError(f'{name} public endpoint restricted. Check the effective network settings and Azure Policy.')
    if not vault['rbac'] or storage['anonymous'] is not False or storage['keys'] is not False:
        raise RuntimeError('Expected Entra-only storage and vault RBAC.')
    print('Confirmed public network endpoints with authenticated data access.')


def verify_site(subscription, group, config):
    site = az(subscription, 'webapp', 'show', '-g', group, '-n', config['site'], '--query',
              '{id:id,host:defaultHostName,https:httpsOnly,network:publicNetworkAccess}')
    if not site['https'] or site['network'] != 'Enabled' or not site['host'].endswith('.azurewebsites.net'):
        raise RuntimeError('Expected a public HTTPS App Service host.')
    if config['webMonitor']:
        references = az(subscription, 'rest', '--method', 'get', '--url',
                        f'https://management.azure.com{site["id"]}/config/configreferences/appsettings?api-version=2024-04-01',
                        '--query', 'value[].properties.{secret:secretName,status:status,vault:vaultName}')
        resolved = {entry['secret'] for entry in references if entry['status'] == 'Resolved' and entry['vault'] == config['vault']}
        if not {'web-monitor', 'web-instrumentation'} <= resolved:
            raise RuntimeError('Web Key Vault references are not resolved. Check network access and role propagation.')
    url = 'https://' + site['host']
    try:
        with httpx.Client(base_url=url, timeout=90, follow_redirects=False) as client:
            for route in ('/', '/healthz', '/pilot.js'):
                client.get(route).raise_for_status()
            settings = client.get('/api/solo').raise_for_status().json()
    except (httpx.HTTPError, ValueError) as error:
        raise RuntimeError('Web app not ready. Check startup, then rerun with --verify before redeploying.') from error
    if settings.get('jobs') != '/api/solo/jobs' or settings.get('offline') is not False:
        raise RuntimeError('The app is not yet serving the Foundry job gateway. Recheck with --verify.')
    if settings.get('trace_notice') != 'public-turn-v1':
        raise RuntimeError('The public tracing notice is not active. Verify the gateway version before use.')
    expected = re.search(r"^VERSION = '([0-9.]+)'$", (ROOT / 'fde/version.py').read_text(encoding='utf-8'), re.M)[1]
    if settings.get('version') != expected:
        raise RuntimeError(f'The site serves version {settings.get("version")}, expected {expected}.')
    print(f'Hosted gateway ready: {url} (version {expected})')


def upload(subscription, group, site, archive):
    print('Publishing the checked App Service ZIP.', flush=True)
    previous = az(subscription, 'webapp', 'log', 'deployment', 'list', '-g', group, '-n', site, '--query', '[0].id')
    az(subscription, 'webapp', 'deploy', '-g', group, '-n', site, '--type', 'zip', '--src-path', str(archive),
       '--timeout', '1200000', '--track-status', 'true', '--query', 'status')
    latest = az(subscription, 'webapp', 'log', 'deployment', 'list', '-g', group, '-n', site,
                '--query', '[0].{id:id,active:active,complete:complete,status:status}')
    if not latest or latest['id'] == previous or not latest['active'] or not latest['complete'] or latest['status'] != 4:
        raise RuntimeError('App Service has not confirmed the release. Check OneDeploy before resubmitting.')


def release(args):
    subscription, group = str(UUID(args.subscription)), args.group
    location = az(subscription, 'group', 'show', '-n', group, '--query', 'location')
    if args.resume or args.verify:
        config = foundation(subscription, group)
    else:
        previous = az(subscription, 'deployment', 'group', 'list', '-g', group, '--query',
                      "[?name=='fde-foundation'].properties.provisioningState | [0]")
        if previous == 'Succeeded' and foundation(subscription, group)['existingSite']:
            raise RuntimeError('This group uses an existing project. Use --resume to preserve its resources.')
        parameters = dict(location=args.location or location, model=args.model, dailyTurns=args.daily_turns,
                          modelCapacity=args.capacity, preserveRuntimeTags=previous == 'Succeeded')
        if args.publisher_id:
            parameters['publisherId'] = str(UUID(args.publisher_id))
        if not args.apply:
            deploy_template(subscription, group, 'fde-foundation', 'azuredeploy.bicep', parameters, apply=False)
            return
        azd('auth', 'login', '--check-status')
        stage_agent()
        config = deploy_template(subscription, group, 'fde-foundation', 'azuredeploy.bicep', parameters, apply=True)['config']
    verify_network(subscription, group, config)
    env = configure(subscription, config)
    if not args.resume and not args.verify:
        azd('package', AGENT, '-e', env)
        stage_agent(check=True)
        print(f'Publishing {AGENT} with Foundry remote build.', flush=True)
        azd('deploy', AGENT, '-e', env)
    principal = active_agent(subscription, config, env)
    if args.verify:
        verify_roles(subscription, group, config, principal)
        verify_site(subscription, group, config)
        return
    if not args.apply:
        gateway(subscription, group, config, principal, activate=True, apply=False)
        return
    with TemporaryDirectory() as directory:
        archive = Path(directory) / 'fde.zip'
        build(archive)
        gateway(subscription, group, config, principal, activate=False, apply=True)
        verify_roles(subscription, group, config, principal)
        if config['existingSite']:
            upload(subscription, group, config['site'], archive)
        gateway(subscription, group, config, principal, activate=True, apply=True)
        if not config['existingSite']:
            upload(subscription, group, config['site'], archive)
        verify_site(subscription, group, config)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--subscription', required=True, help='Subscription ID')
    parser.add_argument('--group', required=True, help='Dedicated resource group for this installation')
    parser.add_argument('--location', help='Defaults to the resource group location')
    parser.add_argument('--model', choices=['gpt-5.4-mini', 'gpt-6.3-astra'], default='gpt-5.4-mini')
    parser.add_argument('--capacity', type=int, default=50)
    parser.add_argument('--daily-turns', type=int, default=10)
    parser.add_argument('--publisher-id', help='Optional user object ID for project-scoped Foundry User')
    parser.add_argument('--resume', action='store_true', help='Reuse the successful foundation and active agent version')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true', help='Apply the preview and deploy the release')
    mode.add_argument('--verify', action='store_true', help='Check live configuration and HTTP readiness without Azure writes or model calls')
    release(parser.parse_args())