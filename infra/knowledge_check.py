"""Check a local role or graph metadata, package a role, or read K02 metadata. Never send documents or deploy."""

import argparse
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path
from time import time
from uuid import UUID, uuid4
from zipfile import BadZipFile

import httpx
from azure.core.exceptions import AzureError
from azure.identity import AzureCliCredential
from packaging.requirements import Requirement

from fde.foundry_index import SEARCH_SCOPE, SEARCH_VERSION, service_capacity
from fde.ingestion import ANALYZER_ALIASES as ALIASES
from fde.ingestion import ANALYZER_VERSION, DOCUMENT_SEARCH, IMAGE_SEARCH, IngestionError, analyzer_models
from infra.entra import grant_readback, readback_json
from infra.package import ICONS, checked_zip, source


ARM = 'https://management.azure.com'
COGNITIVE = 'https://cognitiveservices.azure.com'
MODELS = {'completion': 'gpt-5.4-mini', 'embedding': 'text-embedding-3-large'}
STARTUP = {
    'gateway': 'python -m uvicorn fde.azure_runtime:create_gateway --factory --host 0.0.0.0 --port 8000 --workers 1 --proxy-headers --no-access-log',
    'worker': 'python -m uvicorn fde.azure_runtime:create_worker --factory --host 0.0.0.0 --port 8000 --workers 1 --no-proxy-headers --no-access-log',
}


def runtime_inputs(role):
    if role not in ('gateway', 'worker'):
        raise ValueError('Unknown enterprise role.')
    modules = '''azure_catalog azure_library azure_runtime azure_storage browser external foundry_index gateway
                 graph_checks graphs identity indexing ingestion library onboarding repo_graph runtime structured version'''.split()
    files = {f'fde/{name}.py' for name in modules}
    dependencies = set('''aiohttp azure-identity azure-storage-blob defusedxml fastapi httpx openai openpyxl
                          pydantic pyjwt pypdf uvicorn'''.split())
    if role == 'gateway':
        files.update({'fde/enterprise.html', 'fde/enterprise.py', 'fde/dialogue.py', 'fde/articles.py', 'fde/learn.py', 'fde/topics.py', 'fde/graph_reader.py', 'fde/model.py',
                      'fde/turn_trace.py', 'research/topology.py', 'research/topology.js', 'research/azure2.json',
                      'node_modules/elkjs/lib/elk.bundled.js', 'node_modules/elkjs/LICENSE.md',
                      'node_modules/marked/lib/marked.esm.js', 'node_modules/marked/LICENSE',
                      'node_modules/@azure/msal-browser/lib/msal-browser.min.js', 'node_modules/@azure/msal-browser/LICENSE'})
        for variant, names in ICONS.items():
            files.update(f'node_modules/@fluentui/svg-icons/icons/{name}_{variant}.svg' for name in names.split())
        lock = json.loads(source('package-lock.json').read_text(encoding='utf-8'))['packages']
        for name in ('@azure/msal-browser', '@fluentui/svg-icons', 'marked', 'elkjs'):
            folder = 'node_modules/'+name
            installed = json.loads(source(folder+'/package.json').read_text(encoding='utf-8'))
            if installed['version'] != lock[folder]['version']:
                raise ValueError('Browser assets do not match the lock file.')
        dependencies.update({'agent-framework-core', 'agent-framework-openai', 'mcp', 'httpx-sse', 'python-dotenv',
                     'azure-monitor-opentelemetry-exporter', 'opentelemetry-sdk'})
    else:
        dependencies.update({'azure-ai-contentunderstanding', 'graphifyy'})
    for name in files:
        source(name)
    selected = {}
    for manifest in ('requirements.txt', 'pilot/requirements.txt'):
        for line in source(manifest).read_text(encoding='utf-8').splitlines():
            if not line.strip() or line.lstrip().startswith('#'):
                continue
            requirement = Requirement(line)
            name = requirement.name.lower()
            if name not in dependencies or manifest == 'pilot/requirements.txt' and name not in (
                    'azure-ai-contentunderstanding', 'azure-monitor-opentelemetry-exporter', 'opentelemetry-sdk'):
                continue
            if requirement.url or name in selected:
                raise ValueError('Only one registry dependency per enterprise runtime package is permitted.')
            selected[name] = str(requirement)
    if selected.keys() != dependencies:
        raise ValueError('Incomplete enterprise runtime dependencies.')
    return dict(files=sorted(files), requirements=sorted(selected.values()))


def package_role(role, destination, *, check=False):
    if destination.suffix != '.zip' or destination.is_symlink() or destination.parent.resolve() != destination.absolute().parent:
        raise ValueError('Use a .zip path in an existing directory without links.')
    inputs = runtime_inputs(role)
    files = {'requirements.txt': ('\n'.join(inputs['requirements'])+'\n').encode()}
    files.update((name, source(name).read_bytes()) for name in inputs['files'])
    checked_zip(destination, files, check=check)


def graph_metadata(corpus, candidates, *, operator=None):
    from fde.graph_checks import PREVIEW_VERSION, approved_graphs, approved_handoffs, graph_container
    from fde.indexing import MAX_CHUNKS

    if (not isinstance(corpus, dict) or set(corpus) != {'binding', 'manifest', 'chunks', 'container'}
            or any(not isinstance(corpus[key], str) or not re.fullmatch('[a-f0-9]{64}', corpus[key])
                   for key in ('binding', 'manifest'))
            or type(corpus['chunks']) is not int or not 1 <= corpus['chunks'] <= MAX_CHUNKS
            or corpus['container'] != graph_container(corpus['binding'])):
        raise ValueError('Expected a complete FDE collection fingerprint without document content.')
    try:
        approvals = ['synthetic', 'uniform_unlabelled_text']
        if operator is None:
            approvals.extend(('preview_and_cost_approved', 'readers_verified', 'soft_delete_without_versioning'))
        else:
            operator = UUID(str(operator))
        if not isinstance(candidates, list) or any(not isinstance(entry, dict) or any(entry.get(key) is not True for key in approvals)
                                                   for entry in candidates):
            raise ValueError
        raw = json.dumps(candidates, allow_nan=False)
        registry = approved_graphs(raw) if operator is None else approved_handoffs(raw)
    except (TypeError, ValueError, RecursionError):
        raise ValueError('The candidate metadata does not match the selected FDE graph contract.') from None
    if not registry:
        raise ValueError('No candidate was supplied for the selected collection.')
    checked = time()
    for entry in registry.values():
        if (entry.binding != corpus['binding'] or entry.manifest != corpus['manifest'] or entry.expires_at <= checked):
            raise ValueError('Expired candidate or different source revision or text manifest.')
        if operator is not None:
            if entry.operator != operator:
                raise ValueError('The handoff is for a different operator.')
            continue
        try:
            finished = datetime.fromisoformat(entry.sync_end)
            if finished.tzinfo is None or finished.timestamp() > checked:
                raise ValueError
        except (ValueError, OverflowError, OSError):
            raise ValueError('Expected a completed graph synchronization with a time zone.') from None
    if len(registry) == 2:
        entity = registry[corpus['binding'], 'entity']
        topic = registry[corpus['binding'], 'topic']
        if (entity.base.name == topic.base.name or entity.graph.name in (topic.content.name, topic.topics.name)
                or entity.blob_source.name == topic.source.name
                or entity.blob_source.name == topic.blob_source.name and (
                    entity.blob_source != topic.blob_source or entity.sync_end != topic.sync_end)):
            raise ValueError('Entity and topic releases disagree about the shared source or reuse incompatible resources.')
    return dict(mode='local-metadata-only', contract=PREVIEW_VERSION, chunks=corpus['chunks'],
                candidates=['handoff'] if operator is not None else sorted(entry.mode for entry in registry.values()),
                live_verified=False, enabled=False)


def preview_additions(preview, group):
    if not isinstance(preview, dict) or 'changes' in preview and 'properties' in preview:
        raise ValueError('Expected a single ARM what-if result.')
    body = preview.get('properties', preview)
    changes = body.get('changes') if isinstance(body, dict) else None
    if (not isinstance(changes, list) or not changes or preview.get('error') or body.get('error')
            or preview.get('status', 'Succeeded') != 'Succeeded' or body.get('status', 'Succeeded') != 'Succeeded'
            or any(item.get(key) for item in (preview, body) for key in ('diagnostics', 'nextLink'))):
        raise ValueError('Expected a complete successful full-payload ARM what-if.')
    additions = {}
    seen = set()
    for change in changes:
        if isinstance(change, dict) and change.get('changeType') == 'Unsupported':
            raise ValueError('ARM returned an Unsupported change. Require a fully resolved preview before deployment.')
        resource = change.get('resourceId') if isinstance(change, dict) else None
        if (not isinstance(resource, str) or not resource.lower().startswith(group.lower()+'/')
                or resource.lower() in seen or change.get('unsupportedReason') or change.get('diagnostics')
                or change.get('error')):
            raise ValueError('Unresolved, duplicate or out-of-scope resource in ARM preview.')
        target = resource.lower()
        seen.add(target)
        if change.get('changeType') in ('Ignore', 'NoChange'):
            if change.get('delta'):
                raise ValueError('An unchanged resource has unexpected changes in the ARM preview.')
            continue
        after = change.get('after')
        if (change.get('changeType') != 'Create' or change.get('before') is not None or not isinstance(after, dict)
                or not isinstance(after.get('id', target), str) or after.get('id', target).lower() != target):
            raise ValueError('The preview includes an unresolved, duplicate or non-additive change. Stop for review.')
        additions[target] = after
    return additions


def scan_transport(topic, location):
    scan = topic.get('properties') or {}
    identity = topic.get('identity') or {}
    return (scan.get('disableLocalAuth') is True and identity.get('type') == 'SystemAssigned'
            and not identity.get('userAssignedIdentities') and topic.get('location') == location
            and scan.get('inputSchema') == 'EventGridSchema' and scan.get('minimumTlsVersionAllowed') == '1.2'
            and scan.get('publicNetworkAccess') == 'Enabled')


def empty_scan_queue(after, queue_id):
    if after == {'properties': {}}:
        return True
    if after.get('properties', {}) != {} or after.get('name') != 'scan-results':
        return False
    group = queue_id.lower().rsplit('/providers/', 1)[0].rsplit('/', 1)[-1]
    expected = dict(apiVersion='2025-06-01', id=queue_id.lower(), name='scan-results', resourceGroup=group,
                    type='microsoft.storage/storageaccounts/queueservices/queues')
    return (after.keys() - {'properties'} == expected.keys()
            and all(isinstance(after[key], str) and after[key].lower() == value for key, value in expected.items()))


def check_transport_preview(additions, topic, queue, location, *, names_available):
    topic, queue = topic.lower(), queue.lower()
    if (not names_available or additions.keys() != {topic, queue}
            or not scan_transport(additions[topic], location) or not empty_scan_queue(additions[queue], queue)):
        raise ValueError('The transport preview must add only the absent empty queue and keyless topic.')


def scan_delivery(route, storage):
    delivery = route.get('deliveryWithResourceIdentity') or {}
    identity = delivery.get('identity') or {}
    destination = delivery.get('destination') or {}
    target = destination.get('properties') or {}
    filters = route.get('filter') or {}
    retry = route.get('retryPolicy') or {}
    return (route.get('eventDeliverySchema') == 'EventGridSchema' and not route.get('destination')
            and not route.get('deadLetterDestination') and not route.get('deadLetterWithResourceIdentity')
            and not route.get('expirationTimeUtc') and identity.get('type') == 'SystemAssigned'
            and not identity.get('userAssignedIdentity') and destination.get('endpointType') == 'StorageQueue'
            and target.get('resourceId', '').lower() == storage.lower() and target.get('queueName') == 'scan-results'
            and target.get('queueMessageTimeToLiveInSeconds') == 604800 and not target.get('deliveryAttributeMappings')
            and retry.get('maxDeliveryAttempts') == 30 and retry.get('eventTimeToLiveInMinutes') == 1440
            and filters.get('includedEventTypes') == ['Microsoft.Security.MalwareScanningResult']
            and not any(filters.get(key) for key in ('subjectBeginsWith', 'subjectEndsWith', 'advancedFilters',
                                                       'enableAdvancedFilteringOnArrays', 'isSubjectCaseSensitive')))


def preview_checks(additions, root, config, suffix, required, clients, *, source_guard=None, live_grants=None,
                   defer_delivery=False, scan_required=True):
    group = root.lower()
    site = group+'/microsoft.web/sites/fde-workspace-'+suffix
    topic = group+'/microsoft.eventgrid/topics/fde-scans-'+suffix
    delivery = topic+'/eventsubscriptions/malware-results-'+suffix
    storage = group+'/microsoft.storage/storageaccounts/stfdelib'+suffix
    policies = {site+'/basicpublishingcredentialspolicies/'+name for name in ('ftp', 'scm')}
    expected = {site, *policies}
    if not scan_required and (live_grants is not None or defer_delivery):
        raise ValueError('A pilot preview cannot reuse a failed Defender deployment.')
    if scan_required and not defer_delivery:
        expected.add(delivery)
    elif defer_delivery and live_grants is None:
        raise ValueError('Deferring delivery requires verified live workspace grants.')
    new_grants = len(required) if live_grants is None else 0
    if not expected <= additions.keys() or len(additions) != len(expected)+new_grants:
        raise ValueError('The preview does not contain exactly the expected runtime resources and grants.')

    app = additions[site]
    settings = app['properties']
    web = settings.get('siteConfig')
    if not isinstance(web, dict):
        raise ValueError('ARM masked or omitted the web app siteConfig. The preview cannot verify the workspace settings.')
    identity = app.get('identity')
    if not isinstance(identity, dict) or not isinstance(identity.get('userAssignedIdentities'), dict):
        raise ValueError('ARM masked or omitted the web app identity. The preview cannot verify the assigned identities.')
    identities = {config['identities'][key].lower() for key in ('configuration', 'retrieval')}
    actual = {name.lower() for name in identity['userAssignedIdentities']}
    environment = web.get('appSettings') or []
    if not isinstance(environment, list):
        raise ValueError('Unresolved runtime app settings in ARM preview.')
    values = {item['name']:item['value'] for item in environment}
    bindings = dict(FDE_ENTRA_TENANT_ID=config['tenantId'], FDE_INITIAL_ADMIN_ID=config['initialAdminId'],
                    FDE_ENTRA_API_ID=clients['api'], FDE_ENTRA_CLIENT_ID=clients['browser'],
                    FDE_CONFIG_CLIENT_ID=clients['configuration'], FDE_IDENTITY_CLIENT_ID=clients['retrieval'])
    try:
        bindings = {key:str(UUID(value)) for key, value in bindings.items()}
    except (AttributeError, TypeError, ValueError):
        raise ValueError('Provide the verified API, SPA and managed identity client IDs for the preview.') from None
    if (len(set(bindings.values())) != len(bindings) or str(UUID(int=0)) in bindings.values()
            or config['initialAdminType'] not in ('User', 'Group')):
        raise ValueError('Expected distinct nonempty IDs and the nominated K02 administrator.')
    required_settings = dict(
        bindings, FDE_ENABLE_KNOWLEDGE='1', FDE_AUTH_MODE='entra', FDE_RUN_LIVE='0', FDE_PILOT_LIVE='0',
        FDE_ENTERPRISE_ROLE='gateway', FDE_MANAGED_IDENTITY='1', FDE_TRACE_PUBLIC_TURNS='0',
        OTEL_SDK_DISABLED='true', OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT='false',
        FDE_INSTALLATION_SUFFIX=suffix, FDE_INITIAL_ADMIN_TYPE=config['initialAdminType'],
        FDE_IQ_SERVICE='srch-fde-'+suffix, FDE_ACCOUNT='ai-fdek-'+suffix,
        FDE_LIBRARY_ACCOUNT='stfdelib'+suffix,
        FDE_ORIGINALS_CONTAINER='originals', FDE_ANALYSIS_CONTAINER='analysis', FDE_SOURCE_CATALOG='FdeSources',
        FDE_INGESTION_QUEUE='ingestion', FDE_DEPLOYMENT=MODELS['completion'], FDE_ANALYSIS_DEPLOYMENT=MODELS['completion'],
        FDE_EMBEDDING_DEPLOYMENT=MODELS['embedding'], SCM_DO_BUILD_DURING_DEPLOYMENT='true',
        ENABLE_ORYX_BUILD='true', ORYX_DISABLE_COMPRESSION='true', WEBJOBS_STOPPED='1'
    )
    if source_guard is not None:
        for setting, label in [('FDE_CONFIG_CLIENT_ID', 'config'), ('FDE_IDENTITY_CLIENT_ID', 'read')]:
            resource = f'{root}/Microsoft.ManagedIdentity/userAssignedIdentities/id-fde-{label}-{suffix}'
            required_settings[setting] = f"[reference('{resource}', '2024-11-30').clientId]"
        if (app.get('kind') != 'app,linux' or settings.get('publicNetworkAccess') != 'Enabled'
                or settings.get('clientAffinityEnabled') is not False or any(identity['userAssignedIdentities'].values())):
            raise ValueError('Unexpected workspace site declaration.')
    if scan_required:
        required_settings['FDE_SCAN_TOPIC'] = topic
        values['FDE_SCAN_TOPIC'] = values.get('FDE_SCAN_TOPIC', '').lower()
    else:
        required_settings.update(FDE_FILE_SCAN_MODE='pilot', FDE_LIBRARY_RESOURCE_ID=storage)
        values['FDE_LIBRARY_RESOURCE_ID'] = values.get('FDE_LIBRARY_RESOURCE_ID', '').lower()
    if len(values) != len(environment) or values != required_settings:
        raise ValueError('Unexpected application, source or telemetry settings in the preview.')
    if (settings.get('enabled') is not False or settings.get('httpsOnly') is not True or actual != identities
            or app.get('location') != config['location'] or settings.get('scmSiteAlsoStopped') is not True
            or web.get('linuxFxVersion') != 'PYTHON|3.12' or web.get('alwaysOn') is not True
            or web.get('appCommandLine') != STARTUP['gateway'] or web.get('healthCheckPath') != '/healthz'
            or web.get('scmIpSecurityRestrictionsUseMain') is not False
            or identity.get('type') != 'UserAssigned' or settings.get('serverFarmId', '').lower() != config['plan'].lower()
            or web.get('minTlsVersion') not in ('1.2','1.3') or web.get('scmMinTlsVersion') not in ('1.2','1.3')
            or any(web.get(name) is not False for name in ('remoteDebuggingEnabled','httpLoggingEnabled',
                                                            'requestTracingEnabled','detailedErrorLoggingEnabled'))
            or web.get('ipSecurityRestrictionsDefaultAction') != 'Deny' or web.get('scmIpSecurityRestrictionsDefaultAction') != 'Deny'
            or web.get('ipSecurityRestrictions') or web.get('scmIpSecurityRestrictions') or web.get('ftpsState') != 'Disabled'
            or any(additions[name]['properties'].get('allow') is not False for name in policies)):
        raise ValueError('The preview would open the workspace or change its identity or hosting boundary.')
    if scan_required and not defer_delivery and not scan_delivery(additions[delivery]['properties'], storage):
        raise ValueError('The preview changed the protected scan delivery route.')
    expected_roles = {(name.lower(), role, principal.lower()) for name, role, principal in required
                      if isinstance(principal, str) and re.fullmatch(r'[0-9a-fA-F-]{36}', principal) and UUID(principal).int}
    if len(expected_roles) != (5 if scan_required else 3) or len(required) != len(expected_roles):
        raise ValueError('The preview has an unresolved managed identity. Do not infer a role grant.')
    if live_grants is not None:
        if source_guard is None or live_grants != expected_roles:
            raise ValueError('The five live workspace grants must exactly match the approved roles, principals and scopes.')
        return dict(preview_additions_only=True, preview_grants_verified=True)
    role_root = group.split('/resourcegroups/')[0]+'/providers/microsoft.authorization/roledefinitions/'
    for target in additions.keys()-expected:
        scope, kind, name = target.rpartition('/providers/microsoft.authorization/roleassignments/')
        properties = additions[target]['properties']
        role = properties.get('roleDefinitionId', '').lower()
        assignment = (scope, role.removeprefix(role_root), properties.get('principalId','').lower())
        if (not kind or str(UUID(name)) != name or not role.startswith(role_root) or assignment not in expected_roles
            or properties.get('principalType') != (source_guard or 'ServicePrincipal')
            or properties.keys() != {'principalId', 'principalType', 'roleDefinitionId'}):
            raise ValueError('Unexpected role assignment, principal or scope in ARM preview.')
        expected_roles.remove(assignment)
    return dict(preview_additions_only=True, preview_grants_verified=not expected_roles)


def exclusive_sender(read, scope, principal, role, actions, definitions):
    inventory = read(ARM+scope+'/providers/Microsoft.Authorization/roleAssignments', '2022-04-01',
                     query={'$filter': 'atScope()'})
    if inventory.get('nextLink') or not isinstance(inventory.get('value'), list):
        return False
    subscription = scope.lower().split('/resourcegroups/')[0]
    prefix = '/providers/microsoft.authorization/roledefinitions/'
    found = False
    for entry in inventory['value']:
        assignment = entry['properties']
        parent, separator, name = assignment['roleDefinitionId'].lower().rpartition(prefix)
        if not separator or parent not in ('', subscription) or str(UUID(name)) != name:
            return False
        if name == role:
            if (found or assignment['scope'].lower() != scope.lower() or assignment.get('condition')
                    or assignment.get('principalType') != 'ServicePrincipal' or assignment['principalId'].lower() != principal
                    or assignment.get('delegatedManagedIdentityResourceId')):
                return False
            found = True
            continue
        if name not in definitions:
            if len(definitions) >= 64:
                return False
            definition = read(ARM+subscription+prefix+name, '2022-04-01')
            if definition.get('name', '').lower() != name:
                return False
            definitions[name] = definition['properties']['permissions']
        permissions = definitions[name]
        if not isinstance(permissions, list) or not permissions:
            return False
        for permission in permissions:
            allowed, excluded = permission.get('dataActions'), permission.get('notDataActions')
            if not isinstance(allowed, list) or not isinstance(excluded, list):
                return False
            for action in actions:
                if (any(fnmatchcase(action, pattern.lower()) for pattern in allowed)
                        and not any(fnmatchcase(action, pattern.lower()) for pattern in excluded)):
                    return False
    return found


def host_review(read, path, role, *, site=None):
    web = read(path+'/config/web', '2024-11-01')['properties']

    def closed(prefix):
        rules = web.get(prefix)
        return (web.get(prefix+'DefaultAction') == 'Deny' and isinstance(rules, list)
                and all(rule.get('action') == 'Deny' for rule in rules))

    expected = dict(python=web.get('linuxFxVersion') == 'PYTHON|3.12', always_on=web.get('alwaysOn') is True,
                    startup=web.get('appCommandLine') == STARTUP[role], ftp_disabled=web.get('ftpsState') == 'Disabled',
                    tls=all(web.get(key) in ('1.2', '1.3') for key in ('minTlsVersion', 'scmMinTlsVersion')),
                    scm_closed=closed('scmIpSecurityRestrictions') and web.get('scmIpSecurityRestrictionsUseMain') is False,
                    logging_off=all(web.get(key) is False for key in ('httpLoggingEnabled', 'detailedErrorLoggingEnabled',
                                                                     'requestTracingEnabled', 'remoteDebuggingEnabled')))
    if role == 'worker' or site is not None and site.get('enabled') is not True:
        expected['inbound_closed'] = closed('ipSecurityRestrictions')
    if role == 'gateway':
        expected['health_check'] = web.get('healthCheckPath') == '/healthz'
        if site is not None:
            expected['scm_stops_with_site'] = site.get('scmSiteAlsoStopped') is True
    for policy in ('ftp', 'scm'):
        metadata = read(path+'/basicPublishingCredentialsPolicies/'+policy, '2024-11-01', optional=True)
        expected[policy+'_basic_auth_off'] = (metadata.get('properties') or {}).get('allow') is False
    return dict(expected_startup=STARTUP[role], missing=[key for key, passed in expected.items() if not passed])


def runtime_checks(read, root, config, suffix, preview=None, *, stage=None, receipts=None, hosts=None, workspace=None,
                   resume=None, defer_delivery=False, scan_required=True):
    prefix = f'{root}/Microsoft.ManagedIdentity/userAssignedIdentities/id-fde-'
    identities = {'configuration':prefix+'config-'+suffix, 'ingestion':prefix+'ingest-'+suffix, 'retrieval':prefix+'read-'+suffix}
    if any(config['identities'][key].lower() != value.lower() for key, value in identities.items()):
        raise ValueError('Identity bindings must belong to the selected foundation.')
    storage = f'{root}/Microsoft.Storage/storageAccounts/stfdelib{suffix}'
    foundry = f'{root}/Microsoft.CognitiveServices/accounts/ai-fdek-{suffix}'
    search = f'{root}/Microsoft.Search/searchServices/srch-fde-{suffix}'
    topic = f'{root}/Microsoft.EventGrid/topics/fde-scans-{suffix}'
    queue = storage+'/queueServices/default/queues/'
    container = storage+'/blobServices/default/containers/'
    catalog = storage+'/tableServices/default/tables/FdeSources'
    storage_reader = '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
    storage_writer = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
    table_reader = '76199698-9eea-4c19-bc75-cec21354c6b6'
    table_writer = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
    sender = 'c6a89b2d-59bc-44d0-9896-0f6e12d7b80a'
    processor = '8a0f0c08-91a1-4084-bc3d-661d67233fed'
    openai_user = '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
    foundation = {
        'configuration': [(container+'originals', storage_writer), (catalog, table_writer), (queue+'ingestion', sender),
                          (search, '7ca78c08-252a-4471-8644-bb5ff32d4ba0')],
        'ingestion': [(container+'originals', storage_reader), (container+'analysis', storage_writer),
                      (catalog, table_reader), (queue+'ingestion', processor), (foundry, openai_user),
                      (foundry, '379c52cb-64de-498c-8b5b-c6170d6c49d4'), (search, '8ebe5a00-799e-43f5-93ac-243d3dce84a7')],
        'retrieval': [(catalog, table_reader), (search, '1407120a-92aa-4202-b7e9-c0e197c71c8f')],
        'search': [(foundry, openai_user)]}

    def roles(principal):
        principal = str(UUID(principal))
        grants = read(ARM+root.removesuffix('/providers')+'/providers/Microsoft.Authorization/roleAssignments',
                      '2022-04-01', query={'$filter':f"principalId eq '{principal}'"})
        if grants.get('nextLink') or not isinstance(grants.get('value'), list):
            raise ValueError('Incomplete role assignment inventory.')
        return {(item['scope'].lower(), item['roleDefinitionId'].split('/')[-1].lower())
                for entry in grants['value'] if (item := entry['properties']) and item['principalId'].lower() == principal
                and item.get('principalType') == 'ServicePrincipal' and not item.get('condition')}

    records = {key:read(ARM+value, '2024-11-30') for key, value in identities.items()}
    managed = {key:record['properties'] for key, record in records.items()}
    principals = {key:properties['principalId'] for key, properties in managed.items()}
    principals['search'] = read(ARM+search, '2025-05-01')['identity']['principalId']
    if len({UUID(value) for value in principals.values()}) != 4:
        raise ValueError('Expected independent application and Search identities.')
    grants = {key:roles(value) for key, value in principals.items()}

    def has(key, scope, role):
        return (scope.lower(), role) in grants[key]

    plan_id = f'{root}/Microsoft.Web/serverfarms/asp-fdek-{suffix}'
    plan = read(ARM+plan_id, '2024-11-01', optional=True)
    sku = plan.get('sku') or {}
    hosting = plan.get('properties') or {}
    linux_b1 = (config['plan'].lower() == plan_id.lower() == plan.get('id', '').lower()
                and plan.get('location', '').replace(' ', '').lower() == config['location']
                and plan.get('kind', '').lower() == 'linux' and hosting.get('reserved') is True
                and hosting.get('provisioningState') == 'Succeeded' and hosting.get('status') == 'Ready'
                and sku.get('name') == 'B1' and sku.get('tier') == 'Basic')
    checks = dict(linux_b1_plan=linux_b1,
                  k02_grants=all(has(key, scope, role) for key, entries in foundation.items() for scope, role in entries),
                  retrieval_model=has('retrieval', foundry, openai_user),
                  retrieval_analysis=has('retrieval', container+'analysis', storage_reader),
                  worker_catalog_updates=has('ingestion', catalog, table_writer))
    if scan_required:
        checks['worker_scan_results'] = has('ingestion', queue+'scan-results', processor)
    for role, site, names in [('gateway','fde-workspace-'+suffix,('configuration','retrieval')),
                              ('worker','fde-ingest-'+suffix,('ingestion',))]:
        path = f'{ARM}{root}/Microsoft.Web/sites/{site}'
        app = read(path, '2024-11-01', optional=True)
        properties = app.get('properties') or {}
        identity = app.get('identity') or {}
        actual = {key.lower() for key in identity.get('userAssignedIdentities', {})}
        checks[role+'_running'] = (properties.get('enabled') is True and properties.get('state') == 'Running'
                                  and properties.get('httpsOnly') is True and properties.get('serverFarmId','').lower() == config['plan'].lower()
                                  and identity.get('type') == 'UserAssigned' and actual == {identities[key].lower() for key in names})
        if app:
            review = host_review(read, path, role, site=properties)
            checks[role+'_settings'] = not review['missing']
        else:
            review = dict(expected_startup=STARTUP[role], missing=['site'])
        if hosts is not None:
            hosts[role] = review
    metadata = read(ARM+topic, '2025-02-15', optional=True) if scan_required else {}
    topic_identity = metadata.get('identity') or {}
    if scan_required:
        checks['dedicated_topic'] = (metadata.get('id', '').lower() == topic.lower() and scan_transport(metadata, config['location'])
                                     and metadata['properties'].get('provisioningState') == 'Succeeded')
        checks['queue_delivery'] = checks['delivery_sender'] = False
        checks['scan_publisher'] = checks['scan_queue_writers'] = False
    delivery_id = None
    empty_topic = False
    if metadata:
        subscriptions = read(ARM+topic+'/eventSubscriptions', '2025-02-15')
        entries = subscriptions['value']
        empty_topic = entries == [] and not subscriptions.get('nextLink')
        if len(entries) == 1 and not subscriptions.get('nextLink'):
            entry = entries[0]['properties']
            expected = topic+'/eventSubscriptions/malware-results-'+suffix
            checks['queue_delivery'] = (entries[0].get('id', '').lower() == expected.lower()
                                        and entry.get('topic', topic).lower() == topic.lower()
                                        and entry.get('provisioningState') == 'Succeeded' and scan_delivery(entry, storage))
        if topic_identity.get('principalId'):
            try:
                delivery_id = str(UUID(topic_identity['principalId']))
            except (ValueError, TypeError, AttributeError):
                raise ValueError('The scan topic identity is unresolved.') from None
            reserved = {str(UUID(value)) for value in principals.values()}
            if delivery_id in reserved or not UUID(delivery_id).int:
                raise ValueError('The scan topic identity is unresolved or not independent.')
            checks['delivery_sender'] = ((queue+'scan-results').lower(), sender) in roles(delivery_id)
            definitions = {}
            if checks['delivery_sender']:
                actions = ['microsoft.storage/storageaccounts/queueservices/queues/messages/'+operation
                           for operation in ('add/action', 'write')]
                checks['scan_queue_writers'] = exclusive_sender(read, queue+'scan-results', delivery_id, sender, actions, definitions)
            publisher = os.getenv('FDE_DEFENDER_PUBLISHER_ID')
            if publisher and UUID(publisher).int and str(UUID(publisher)) not in reserved | {delivery_id}:
                checks['scan_publisher'] = exclusive_sender(read, topic, str(UUID(publisher)),
                    'd5a91429-5739-47e2-a06b-3470a27159e7', ['microsoft.eventgrid/events/send/action'], definitions)
    if preview is not None or workspace is not None:
        scan_queue = (queue+'scan-results').lower()
        if stage == 'transport':
            check_transport_preview(preview_additions(preview, root.lower()), topic, scan_queue, config['location'],
                                    names_available=not metadata and not receipts)
            return dict(checks, preview_transport_only=True)
        if stage != 'workspace' or scan_required and (not delivery_id or not empty_topic or not checks['dedicated_topic']
                or metadata.get('id', '').lower() != topic.lower() or not receipts
                or receipts.get('id', '').lower() != scan_queue or receipts.get('name') != 'scan-results'):
            raise ValueError('The transport or topic identity is unresolved. Verify the first stage before the workspace.')
        expected = [(foundry, openai_user, principals['retrieval']), (container+'analysis', storage_reader, principals['retrieval']),
                    (catalog, table_writer, principals['ingestion'])]
        if scan_required:
            expected.extend([(queue+'scan-results', processor, principals['ingestion']), (queue+'scan-results', sender, delivery_id)])
        clients = dict(api=os.getenv('FDE_ENTRA_API_ID'), browser=os.getenv('FDE_ENTRA_CLIENT_ID'),
                       configuration=managed['configuration'].get('clientId'), retrieval=managed['retrieval'].get('clientId'))
        if workspace is None:
            checks.update(preview_checks(preview_additions(preview, root.lower()), root, config, suffix, expected, clients,
                                         scan_required=scan_required))
        else:
            from infra import workspace_preview

            if (not linux_b1 or not checks['k02_grants']
                    or (scan_required and topic_identity['tenantId'].lower() != config['tenantId'].lower())
                    or any(records[key]['id'].lower() != target.lower() or not UUID(managed[key]['principalId']).int
                           or managed[key]['tenantId'].lower() != config['tenantId'].lower() for key, target in identities.items())):
                raise ValueError('Verify the K02 plan, grants and tenant-bound identities before previewing the workspace.')
            pins = dict(reader=principals['retrieval'], worker=principals['ingestion'])
            if scan_required:
                pins['delivery'] = delivery_id
            live_grants = None
            if resume is not None:
                if not all(checks[key] for key in ('retrieval_model', 'retrieval_analysis', 'worker_catalog_updates',
                                                   'worker_scan_results', 'delivery_sender', 'scan_queue_writers')):
                    raise ValueError('Recovery requires all five live grants and an exclusive scan queue sender.')
                module, live_grants = workspace_preview.completed_access(
                    lambda target, version: read(ARM+target, version), root, suffix, config, clients, pins, resume)
                pins['completedAccess'] = module
                if defer_delivery:
                    pins['deferDelivery'] = True
            mode = 'defender' if scan_required else 'pilot'
            response, resources, proof = workspace_preview.collect(root, config, clients, pins, file_scan_mode=mode)
            additions = preview_additions(response, root.lower())
            declared, source_only = workspace_preview.compare(root, suffix, additions, resources, proof,
                                                             recovery=resume is not None, defer_delivery=defer_delivery,
                                                             scan_required=scan_required)
            guard = workspace_preview.principal_guard(root, suffix, pins['reader'])
            preview_checks(declared, root, config, suffix, expected, clients, source_guard=guard, live_grants=live_grants,
                           defer_delivery=defer_delivery, scan_required=scan_required)
            workspace.update(template_hash=proof['templateHash'], validated_at=proof['timestamp'],
                             changes=dict(Counter(item['changeType'] for item in response.get('properties', response)['changes'])),
                             source_only=source_only, matched_grants=len(expected), reused_grants=len(live_grants or ()),
                             delivery_deferred=defer_delivery, deployed=False)
            checks['workspace_proposal_matches'] = True
    return checks


def service_review(checks, endpoint, defaults, defender, topic, scan_cap, *, scan_required=True):
    aliases = {alias:MODELS[key] for key, alias in ALIASES.items()}
    missing = {alias:model for alias, model in aliases.items() if alias not in defaults}
    conflicts = [alias for alias, model in aliases.items() if alias in defaults and defaults[alias] != model]
    analyzer = dict(status='unchanged')
    if conflicts or not checks[DOCUMENT_SEARCH] or not checks[IMAGE_SEARCH]:
        analyzer = dict(status='blocked', conflicting_aliases=conflicts,
                        unavailable=[name for name in (DOCUMENT_SEARCH, IMAGE_SEARCH) if not checks[name]])
    elif missing:
        analyzer = dict(status='review', method='PATCH', url=f'{endpoint}/defaults?api-version={ANALYZER_VERSION}',
                        content_type='application/merge-patch+json', body=dict(modelDeployments=missing))

    if not scan_required:
        return dict(mode='review-only', analyzer=analyzer, scanning=dict(status='deferred'))
    scanner = defender.get('malwareScanning') or {}
    upload = scanner.get('onUpload') or {}
    current = scanner.get('scanResultsEventGridTopicResourceId') or ''
    override = defender.get('overrideSubscriptionLevelSettings')
    current_cap = upload.get('capGBPerMonth')
    observed = dict(policy='account' if override is True else 'subscription' if override is False else 'unknown',
                    reported_cap_gb=current_cap if type(current_cap) is int else None,
                    filters_reported=bool(upload.get('filters')),
                    destination='not_reported' if not current else 'expected' if current.lower() == topic.lower() else 'other')
    blockers = [key for key in ('scan_queue', 'dedicated_topic', 'queue_delivery', 'delivery_sender',
                                'scan_publisher', 'scan_queue_writers') if not checks.get(key)]
    if observed['destination'] == 'other':
        blockers.append('other_destination')
    if observed['filters_reported']:
        blockers.append('existing_filters')
    if scan_cap is None:
        blockers.append('monthly_cap_required')
    elif type(scan_cap) is not int or not 1 <= scan_cap <= 10000:
        raise ValueError('For a bounded trial, specify a reviewed monthly scanning limit of 1 to 10000 GB.')
    elif upload.get('isEnabled') is True and observed['reported_cap_gb'] != scan_cap:
        blockers.append('different_active_cap')
    if type((defender.get('sensitiveDataDiscovery') or {}).get('isEnabled')) is not bool:
        blockers.append('discovery_policy_unknown')
    scanning = dict(status='blocked', blockers=blockers)
    if not blockers:
        expected = {'isEnabled':True, 'overrideSubscriptionLevelSettings':True,
                    'malwareScanning.onUpload.isEnabled':True, 'malwareScanning.onUpload.capGBPerMonth':scan_cap,
                    'malwareScanning.scanResultsEventGridTopicResourceId':topic}
        changes = {}
        for field, value in expected.items():
            existing = defender
            for part in field.split('.'):
                existing = (existing or {}).get(part)
            if isinstance(existing, str) and isinstance(value, str) and existing.lower() == value.lower():
                continue
            if existing != value or type(existing) is not type(value):
                changes[field] = value
        scanning = dict(status='review' if changes else 'unchanged', account_changes=changes)
    return dict(mode='review-only', analyzer=analyzer, scanning=dict(scanning, observed=observed))


def transport_baseline(read, storage, config):
    if (config['library'] != dict(account=storage.rsplit('/', 1)[-1], originals='originals', analysis='analysis',
                                  catalog='FdeSources', queue='ingestion') or not config.get('location')):
        raise ValueError('Expected the original K02 library and queue bindings.')
    account = read(ARM+storage, '2025-06-01')
    settings = account.get('properties') or {}
    queue = storage+'/queueServices/default/queues/ingestion'
    intake = read(ARM+queue, '2025-06-01')
    return dict(storage_bound=account.get('id', '').lower() == storage.lower() and account.get('location') == config['location']
                and (account.get('tags') or {}).get('application') == 'azure-fde-enterprise'
                and settings.get('provisioningState') == 'Succeeded' and account.get('kind') == 'StorageV2'
                and (account.get('sku') or {}).get('name') == 'Standard_LRS',
                storage_https=settings.get('supportsHttpsTrafficOnly') is True and settings.get('minimumTlsVersion') == 'TLS1_2',
                storage_keyless=settings.get('allowSharedKeyAccess') is False and settings.get('defaultToOAuthAuthentication') is True,
                storage_public_blobs_off=settings.get('allowBlobPublicAccess') is False,
                cross_tenant_replication_off=settings.get('allowCrossTenantReplication') is False,
                ingestion_queue=intake.get('id', '').lower() == queue.lower() and intake.get('name') == 'ingestion')


def library_protections(read, storage):
    def resource(path):
        target = storage+path
        item = read(ARM+target, '2025-06-01')
        if item.get('id', '').lower() != target.lower() or item.get('name') != path.rsplit('/', 1)[-1]:
            raise ValueError('The library metadata does not identify the expected K02 resource.')
        return item.get('properties') or {}

    service = resource('/blobServices/default')
    retention = service.get('deleteRetentionPolicy') or {}
    containers = service.get('containerDeleteRetentionPolicy') or {}
    checks = dict(blob_retention=retention.get('enabled') is True and retention.get('days') == 7
                  and not retention.get('allowPermanentDelete'),
                  container_retention=containers.get('enabled') is True and containers.get('days') == 7,
                  versioning_off=service.get('isVersioningEnabled') is False)
    for name in ('originals', 'analysis'):
        container = resource('/blobServices/default/containers/'+name)
        checks[name+'_private'] = container.get('publicAccess') == 'None' and not container.get('deleted')
    resource('/tableServices/default/tables/FdeSources')
    checks['catalog_table'] = True
    return checks


def inspect(subscription, group, deployment, *, credential, client, runtime=False, preview=None, stage=None, scan_cap=None,
            search_capacity=False, transport_inventory=False, workspace_objects=None, resume=None, defer_delivery=False,
            file_scan_mode='defender'):
    subscription = str(UUID(subscription))
    if file_scan_mode not in ('defender', 'pilot'):
        raise ValueError('Expected a file scan mode of defender or pilot.')
    scan_required = file_scan_mode == 'defender'
    if not scan_required and (stage == 'transport' or transport_inventory or scan_cap is not None or resume or defer_delivery):
        raise ValueError('The pilot does not use the scan transport, scanner policy or Defender recovery options.')
    if not re.fullmatch(r'[\w.()-]{1,90}', group) or not re.fullmatch(r'[\w.-]{1,64}', deployment):
        raise ValueError('Invalid deployment coordinates.')
    if transport_inventory and (runtime or search_capacity or preview is not None or stage is not None or scan_cap is not None):
        raise ValueError('The transport inventory is a standalone metadata check.')
    if workspace_objects is not None and (not runtime or preview is not None or stage is not None or transport_inventory):
        raise ValueError('Use --workspace-preview with --runtime and no supplied preview.')
    if resume is not None and workspace_objects is None:
        raise ValueError('Use --resume-workspace only with a fresh --workspace-preview.')
    if defer_delivery and resume is None:
        raise ValueError('Use --defer-delivery only with --resume-workspace.')
    transport_only = not runtime and (preview is not None or stage is not None)
    if transport_only and (preview is None or stage != 'transport' or search_capacity or scan_cap is not None):
        raise ValueError('Only a transport preview can be reviewed without runtime checks.')
    root = f'/subscriptions/{subscription}/resourceGroups/{group}/providers'

    def read(url, version, *, resource=ARM, optional=False, query=None):
        token = credential.get_token(resource+'/.default')
        response = client.get(url, headers={'Authorization': 'Bearer '+token.token, 'x-ms-client-request-id':str(uuid4())},
                              params={'api-version': version, **(query or {})}, follow_redirects=False)
        if optional and response.status_code == 404:
            if url.endswith('/queues/scan-results') or '/Microsoft.EventGrid/topics/' in url:
                result = response.json()
                error = result.get('error', result) if isinstance(result, dict) else {}
                allowed = ('QueueNotFound', 'ResourceNotFound') if url.endswith('/queues/scan-results') else ('ResourceNotFound',)
                if not isinstance(error, dict) or error.get('code') not in allowed:
                    raise ValueError('Could not confirm absence of the exact scan resource.')
            return {}
        if response.status_code == 400 and url.endswith('/defaults'):
            if response.json().get('error', {}).get('innererror', {}).get('code') == 'DefaultsNotSet':
                return {}
        if response.status_code != 200:
            raise ValueError(f'Metadata read failed (HTTP {response.status_code}). Check access and the deployment target.')
        result = response.json()
        if not isinstance(result, dict) or 'error' in result or optional and not result:
            raise ValueError('Unexpected Azure metadata response.')
        return result

    record = read(f'{ARM}{root}/Microsoft.Resources/deployments/{deployment}', '2022-09-01')['properties']
    config = record['outputs']['config']['value']
    suffix = config['worker'].removeprefix('fde-ingest-')
    if (record['provisioningState'] != 'Succeeded' or config.get('enableKnowledge') is not True
            or not re.fullmatch('[a-z0-9]{13}', suffix) or config['worker'] != 'fde-ingest-'+suffix
            or config['plan'].lower() != f'{root}/Microsoft.Web/serverfarms/asp-fdek-{suffix}'.lower()
            or config['library']['account'] != 'stfdelib'+suffix or config['account'] != 'ai-fdek-'+suffix
            or config['search'] != 'srch-fde-'+suffix or config['planner'] != MODELS['completion']
            or config['embedding'] != MODELS['embedding']):
        raise ValueError('Expected a successful, isolated K02 deployment in the named resource group.')

    storage = f'{root}/Microsoft.Storage/storageAccounts/stfdelib{suffix}'
    topic = f'{root}/Microsoft.EventGrid/topics/fde-scans-{suffix}'
    queue_id = storage+'/queueServices/default/queues/scan-results'
    if transport_inventory or runtime or transport_only:
        baseline = transport_baseline(read, storage, config)
        if runtime or transport_only:
            baseline.update(library_protections(read, storage))
        if (preview is not None or workspace_objects is not None) and not all(baseline.values()):
            raise ValueError('K02 storage or ingestion queue drift blocks preview review.')
    queue = read(ARM+queue_id, '2025-06-01', optional=True) if scan_required else {}
    if transport_inventory or transport_only:
        existing_topic = read(ARM+topic, '2025-02-15', optional=True)
        baseline.update(scan_queue_absent=not queue, scan_topic_absent=not existing_topic)
        if transport_only:
            check_transport_preview(preview_additions(preview, root), topic, queue_id, config['location'],
                                    names_available=not queue and not existing_topic)
            changes = preview.get('properties', preview)['changes']
            counts = Counter(change['changeType'] for change in changes)
            return dict(mode='transport-preview', checks=dict(baseline, preview_transport_only=True), blockers=[],
                        changes={kind:counts[kind] for kind in ('Create', 'Modify', 'Delete', 'Ignore', 'NoChange')},
                        arm_validated=False, runtime_checked=False, deployed=False)
        return dict(mode='transport-inventory', checks=baseline, blockers=[key for key, passed in baseline.items() if not passed],
                    arm_validated=False, previewed=False, deployed=False)
    checks = {}
    defender = None
    if scan_required:
        defender = read(ARM+storage+'/providers/Microsoft.Security/defenderForStorageSettings/current', '2026-09-01')['properties']
        scanner = defender.get('malwareScanning') or {}
        upload = scanner.get('onUpload') or {}
        checks.update(defender=defender.get('isEnabled') is True, on_upload=upload.get('isEnabled') is True,
                      scan_topic=(scanner.get('scanResultsEventGridTopicResourceId') or '').lower() == topic.lower(),
                      scan_queue=queue.get('name') == 'scan-results' and queue.get('id','').lower() == queue_id.lower())
    endpoint = f'https://ai-fdek-{suffix}.services.ai.azure.com/contentunderstanding'
    defaults = read(endpoint+'/defaults', ANALYZER_VERSION, resource=COGNITIVE).get('modelDeployments') or {}
    for purpose, alias in ALIASES.items():
        checks[purpose+'_default'] = defaults.get(alias) == MODELS[purpose]
    for analyzer in (DOCUMENT_SEARCH, IMAGE_SEARCH):
        definition = read(f'{endpoint}/analyzers/{analyzer}', ANALYZER_VERSION, resource=COGNITIVE)
        try:
            analyzer_models(analyzer, definition, MODELS)
            checks[analyzer] = True
        except IngestionError:
            checks[analyzer] = False
    report = dict(mode='metadata-only', file_scan_mode=file_scan_mode, checks=checks)
    if search_capacity:
        service = f"https://{config['search']}.search.windows.net/servicestats"
        statistics = read(service, SEARCH_VERSION, resource=SEARCH_SCOPE.removesuffix('/.default'))
        report['search'] = service_capacity(statistics)
        checks['search_capacity'] = report['search']['status'] == 'available'
    if runtime:
        checks.update(baseline)
        report['hosts'] = {}
        if workspace_objects is not None:
            from infra.entra import review_registrations

            targets = {role:(str(UUID(os.getenv(key, ''))), str(object_id)) for (role, key), object_id in zip(
                [('api','FDE_ENTRA_API_ID'), ('browser','FDE_ENTRA_CLIENT_ID')], workspace_objects, strict=True)}
            pair = review_registrations(config, targets)
            if pair['requests'] or not pair['redirectsDeferred']:
                raise ValueError('The create-only preview requires the configured K02 pair and an absent workspace site.')
            stage = 'workspace'
            report.update(mode='workspace-preview', workspace_preview={})
        checks.update(runtime_checks(read, root, config, suffix, preview, stage=stage, receipts=queue,
                                     hosts=report['hosts'], workspace=report.get('workspace_preview'), resume=resume,
                                     defer_delivery=defer_delivery, scan_required=scan_required))
        review = service_review(checks, endpoint, defaults, defender, topic, scan_cap, scan_required=scan_required)
        report['service_review'] = review
        if scan_required:
            checks['scan_policy'] = review['scanning']['status'] == 'unchanged'
    report['blockers'] = [key for key, passed in checks.items() if not passed]
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--local', choices=['worker', 'gateway'], help='Verify the local runtime allowlist without Azure access')
    mode.add_argument('--subscription', type=UUID)
    mode.add_argument('--graph-corpus', type=Path, help='Compare a local FDE collection fingerprint; no Azure access')
    graph = parser.add_mutually_exclusive_group()
    graph.add_argument('--graph-handoff', type=Path, help='Candidate handoff metadata for this fingerprint, not the text archive')
    graph.add_argument('--graph-releases', type=Path, help='Candidate entity and/or topic release metadata for this fingerprint')
    parser.add_argument('--graph-operator', help='Independently verified operator object ID for a local handoff comparison')
    parser.add_argument('--archive', type=Path, help='Build a fresh ZIP for the selected local role')
    parser.add_argument('--check', action='store_true', help='Compare an existing local ZIP to the role inputs')
    parser.add_argument('--resource-group')
    parser.add_argument('--deployment')
    parser.add_argument('--transport-inventory', action='store_true', help='Read only the K02 deployment and four named transport resources')
    parser.add_argument('--runtime', action='store_true', help='Also verify the scoped identities, host and event routing metadata')
    parser.add_argument('--file-scan-mode', choices=['defender', 'pilot'], default=os.getenv('FDE_FILE_SCAN_MODE', 'defender'),
                        help='Check prerequisites for the selected installation policy; does not change live settings')
    parser.add_argument('--search-capacity', action='store_true', help='Read only aggregate service statistics from the K02 Search endpoint')
    parser.add_argument('--scan-cap-gb', type=int, help='Compare the reviewed monthly Defender GB cap; does not set it')
    parser.add_argument('--what-if', type=Path, help='Review full ARM JSON from a file or - for piped input; never apply it')
    parser.add_argument('--workspace-preview', nargs=2, type=UUID, metavar=('API_OBJECT_ID', 'BROWSER_OBJECT_ID'),
                        help='Check the dedicated app pair, run provider validation and what-if, and compare to a fresh Bicep snapshot')
    parser.add_argument('--resume-workspace', nargs=2, metavar=('FAILED_DEPLOYMENT', 'TEMPLATE_HASH'),
                        help='Verify completed access after a delivery authorization failure and preview only the four missing resources')
    parser.add_argument('--defer-delivery', action='store_true',
                        help='In recovery, preview just the stopped web app and two publishing policies; delivery stays blocked')
    parser.add_argument('--stage', choices=['transport', 'workspace'],
                        help='Transport uses only storage and topic metadata by default; workspace requires --runtime')
    args = parser.parse_args()
    if args.workspace_preview and (not args.subscription or not args.runtime or args.what_if or args.stage or args.transport_inventory):
        parser.error('Use --workspace-preview with --runtime and the named K02 deployment only.')
    if args.resume_workspace and not args.workspace_preview:
        parser.error('Use --resume-workspace only with --workspace-preview.')
    if args.defer_delivery and not args.resume_workspace:
        parser.error('Use --defer-delivery only with --resume-workspace.')
    if args.transport_inventory and (not args.subscription or args.runtime or args.search_capacity or args.what_if):
        parser.error('Use --transport-inventory only with the named K02 subscription, resource group and deployment.')
    candidates = args.graph_handoff or args.graph_releases
    if bool(args.graph_corpus) != bool(candidates) or bool(args.graph_handoff) != (args.graph_operator is not None):
        parser.error('Use --graph-corpus with either --graph-handoff and --graph-operator, or --graph-releases.')
    if args.check and not args.archive or args.archive and not args.local:
        parser.error('Use --local ROLE --archive PATH [--check] without an Azure target.')
    if bool(args.what_if) != bool(args.stage) or args.what_if and not args.subscription:
        parser.error('Supply --stage transport|workspace --what-if PATH with a named K02 deployment.')
    if args.what_if and not args.runtime and (args.stage != 'transport' or args.search_capacity):
        parser.error('Only a transport preview can be reviewed without runtime checks.')
    if args.scan_cap_gb is not None and (not args.runtime or not 1 <= args.scan_cap_gb <= 10000):
        parser.error('Use --runtime --scan-cap-gb with a reviewed value of 1 to 10000.')
    try:
        if args.local or args.graph_corpus:
            if args.resource_group or args.deployment or args.runtime or args.search_capacity:
                parser.error('Local checks do not accept an Azure target.')
            if args.graph_corpus:
                corpus = grant_readback(args.graph_corpus, description='collection fingerprint')
                entries = grant_readback(candidates, description='graph candidate array')
                print(json.dumps(graph_metadata(corpus, entries, operator=args.graph_operator), indent=2))
                return 0
            if args.archive:
                package_role(args.local, args.archive, check=args.check)
            else:
                print(json.dumps(runtime_inputs(args.local), indent=2))
            return 0
        if not args.resource_group or not args.deployment:
            parser.error('Supply the K02 resource group and deployment name.')
        preview = None
        if args.what_if:
            if args.what_if == Path('-'):
                if sys.stdin.isatty():
                    parser.error('Pipe the full ARM preview JSON to --what-if - or specify a file.')
                preview = readback_json(sys.stdin.buffer, description='ARM preview', max_kib=4096)
            else:
                preview = grant_readback(args.what_if, description='ARM preview', max_kib=4096)
            root = f'/subscriptions/{args.subscription}/resourceGroups/{args.resource_group}/providers'
            if not preview_additions(preview, root):
                parser.error('Expected an additive ARM preview for the selected stage.')
        with AzureCliCredential(subscription=str(args.subscription)) as credential, httpx.Client(timeout=15, trust_env=False) as client:
            report = inspect(str(args.subscription), args.resource_group, args.deployment, credential=credential, client=client,
                             runtime=args.runtime, preview=preview, stage=args.stage, scan_cap=args.scan_cap_gb,
                             search_capacity=args.search_capacity, transport_inventory=args.transport_inventory,
                             workspace_objects=args.workspace_preview, resume=args.resume_workspace, defer_delivery=args.defer_delivery,
                             file_scan_mode=args.file_scan_mode)
    except (OSError, BadZipFile) as error:
        parser.error(f'Local package input or destination unavailable ({type(error).__name__}).')
    except (AzureError, httpx.HTTPError, KeyError, TypeError, ValueError, AttributeError, IngestionError) as error:
        parser.error(str(error) if type(error) is ValueError else 'The K02 metadata could not be verified.')
    print(json.dumps(report, indent=2))
    return 1 if report['blockers'] else 0


if __name__ == '__main__':
    raise SystemExit(main())