"""Deploy FDE resources with Bicep and publish the separately staged Foundry and web packages."""

import argparse
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import httpx

if __package__:
    from .package import ROOT, build, stage_agent
else:
    from package import ROOT, build, stage_agent


AGENT = 'fde-background-pilot'
PILOT = ROOT / 'pilot'
ENTERPRISE = ROOT / 'infra/enterprise.bicep'


def installation_profile(*, enable_knowledge=False, tenant_id=None, admin_id=None, admin_type=None):
    if type(enable_knowledge) is not bool:
        raise ValueError('enableKnowledge must be a boolean.')
    if not enable_knowledge:
        if any(value is not None for value in (tenant_id, admin_id, admin_type)):
            raise ValueError('Enterprise identity settings require --enable-knowledge.')
        return dict(enableKnowledge=False)
    if admin_type not in ('User', 'Group'):
        raise ValueError('Choose an initial enterprise admin type: User or Group.')
    try:
        tenant, admin = UUID(tenant_id or ''), UUID(admin_id or '')
    except ValueError:
        raise ValueError('Provide the Entra tenant ID and initial admin object ID as UUIDs.') from None
    if not tenant.int or not admin.int or tenant == admin:
        raise ValueError('Expected distinct, nonempty tenant and initial admin object IDs.')
    return dict(enableKnowledge=True, settings=dict(
        FDE_ENABLE_KNOWLEDGE='1', FDE_AUTH_MODE='entra', FDE_ENTRA_TENANT_ID=str(tenant),
        FDE_INITIAL_ADMIN_ID=str(admin), FDE_INITIAL_ADMIN_TYPE=admin_type, FDE_TRACE_PUBLIC_TURNS='0',
        OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT='false'))


def enterprise_parameters(profile, location, chat_sku):
    if profile.get('enableKnowledge') is not True:
        raise ValueError('The enterprise foundation requires --enable-knowledge.')
    if not location or not re.fullmatch(r'[a-z][a-z0-9]{1,62}', location):
        raise ValueError('Specify --location using an Azure region name, for example eastus2.')
    if chat_sku not in ('DataZoneStandard', 'GlobalStandard'):
        raise ValueError('Choose --chat-sku DataZoneStandard or GlobalStandard for model processing.')
    settings = profile['settings']
    return dict(location=location, chatSku=chat_sku, tenantId=settings['FDE_ENTRA_TENANT_ID'],
                initialAdminId=settings['FDE_INITIAL_ADMIN_ID'], initialAdminType=settings['FDE_INITIAL_ADMIN_TYPE'])


def bicep_cli():
    return shutil.which('bicep') or shutil.which(str(Path.home() / '.azure/bin/bicep'))


def compile_foundation():
    compiler = bicep_cli()
    if not compiler:
        raise ValueError('Offline foundation checks require the Bicep CLI on PATH or in ~/.azure/bin.')
    if not ENTERPRISE.is_file():
        raise ValueError('This distribution does not include the enterprise foundation.')
    result = subprocess.run([compiler, 'build', str(ENTERPRISE), '--no-restore', '--stdout'],
                            cwd=ROOT, stdout=subprocess.PIPE, text=True)
    if result.returncode:
        raise ValueError('Enterprise Bicep compilation failed.')
    return json.loads(result.stdout)


def check_foundation(profile, args):
    values = enterprise_parameters(profile, args.location, args.chat_sku)
    if args.model != 'gpt-5.4-mini' or args.publisher_id:
        raise ValueError('The enterprise foundation uses gpt-5.4-mini and does not grant a public publisher role.')
    values.update(chatCapacity=args.capacity, embeddingCapacity=args.embedding_capacity)
    template = compile_foundation()
    config = template['outputs']['config']['value']
    if config.get('enableKnowledge') is not True or template['parameters'].keys() != values.keys():
        raise ValueError('Enterprise template and installer inputs do not match.')
    for name, value in values.items():
        spec = template['parameters'][name]
        if ('allowedValues' in spec and value not in spec['allowedValues'] or
                spec['type'] == 'int' and not spec['minValue'] <= value <= spec['maxValue']):
            raise ValueError(f'Invalid enterprise template parameter: {name}.')
    return dict(mode='offline', template=ENTERPRISE.relative_to(ROOT).as_posix(),
                parameters={name: {'value': value} for name, value in values.items()},
                requiredAnalyzerDefaults=config['requiredAnalyzerDefaults'],
                pending=['tenant and policy', 'region and quota', 'cost and data residency', 'Azure validation and what-if',
                         'effective access and endpoints', 'Content Understanding model support and defaults'])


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


def require_public_foundation(config):
    if config.get('enableKnowledge', False) is not False:
        raise RuntimeError('The public installer cannot reuse an enterprise foundation.')


def foundation(subscription, group):
    record = az(subscription, 'deployment', 'group', 'show', '-g', group, '-n', 'fde-foundation',
                '--query', '{state:properties.provisioningState,config:properties.outputs.config.value}')
    if record['state'] != 'Succeeded' or not record['config']:
        raise RuntimeError('Expected a successful fde-foundation deployment.')
    require_public_foundation(record['config'])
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
    require_public_foundation(config)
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
    profile = installation_profile(enable_knowledge=args.enable_knowledge, tenant_id=args.tenant_id,
                                   admin_id=args.initial_admin_id, admin_type=args.initial_admin_type)
    if getattr(args, 'check_entra', None):
        if __package__:
            from .entra import check_registration
        else:
            from entra import check_registration
        print(json.dumps(check_registration(profile, args.workspace_host, args.check_entra), indent=2))
        return
    if getattr(args, 'check_foundation', False):
        print(json.dumps(check_foundation(profile, args), indent=2))
        return
    if args.check_profile:
        print(json.dumps(profile, indent=2))
        return
    if profile['enableKnowledge'] or os.getenv('FDE_ENABLE_KNOWLEDGE', '0') != '0':
        raise ValueError('Knowledge requires a separate enterprise installation. Use --check-profile or --check-foundation.')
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
    parser.add_argument('--subscription', help='Subscription ID')
    parser.add_argument('--group', help='Dedicated resource group for this installation')
    parser.add_argument('--enable-knowledge', action='store_true', help='Separate enterprise profile (offline check only)')
    parser.add_argument('--tenant-id', help='Enterprise Entra tenant ID')
    parser.add_argument('--initial-admin-id', help='Enterprise administrator user or group object ID')
    parser.add_argument('--initial-admin-type', choices=['User', 'Group'])
    parser.add_argument('--location', help='Defaults to the resource group location')
    parser.add_argument('--model', choices=['gpt-5.4-mini', 'gpt-6.3-astra'], default='gpt-5.4-mini')
    parser.add_argument('--capacity', type=int, default=50)
    parser.add_argument('--daily-turns', type=int, default=10)
    parser.add_argument('--publisher-id', help='Optional user object ID for project-scoped Foundry User')
    parser.add_argument('--resume', action='store_true', help='Reuse the successful foundation and active agent version')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check-profile', action='store_true', help='Check installation settings offline; do not contact Azure')
    if ENTERPRISE.is_file():
        parser.add_argument('--chat-sku', choices=['DataZoneStandard', 'GlobalStandard'], help='Enterprise chat processing boundary')
        parser.add_argument('--embedding-capacity', type=int, help='Enterprise embedding deployment capacity (default: 10)')
        mode.add_argument('--check-foundation', action='store_true', help='Compile and inspect the enterprise template offline')
        parser.add_argument('--workspace-host', help='Enterprise workspace DNS name')
        mode.add_argument('--check-entra', type=Path, metavar='SNAPSHOT', help='Check reusable Entra registrations offline')
    parser.set_defaults(check_foundation=False, chat_sku=None, embedding_capacity=None, check_entra=None, workspace_host=None)
    mode.add_argument('--apply', action='store_true', help='Apply the preview and deploy the release')
    mode.add_argument('--verify', action='store_true', help='Check live configuration and HTTP readiness without Azure writes or model calls')
    args = parser.parse_args()
    offline = args.check_profile or args.check_foundation or args.check_entra
    if offline and args.resume:
        parser.error('Offline checks cannot resume a deployment.')
    if args.workspace_host is not None and not args.check_entra:
        parser.error('--workspace-host requires --check-entra.')
    if not args.check_foundation and (args.chat_sku or args.embedding_capacity is not None):
        parser.error('--chat-sku and --embedding-capacity require --check-foundation.')
    if args.embedding_capacity is None:
        args.embedding_capacity = 10
    if not offline and not (args.subscription and args.group):
        parser.error('--subscription and --group are required unless checking offline.')
    try:
        release(args)
    except ValueError as error:
        parser.error(str(error))