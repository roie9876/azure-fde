"""Collect matching Azure what-if and Bicep source evidence for a staged workspace. Never deploy."""

import io
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from infra.entra import grant_readback, readback_json
from infra.release import ROOT, bicep_cli


def collect(root, config, clients, principals, *, file_scan_mode='defender'):
    compiler = bicep_cli()
    if not compiler:
        raise ValueError('Workspace preview needs the Bicep CLI with snapshot support.')
    _, _, subscription, _, group, _ = root.split('/')
    parameters = dict(config=config, apiId=clients['api'], browserId=clients['browser'], identityBindings=principals,
                      fileScanMode=file_scan_mode)
    environment = dict(os.environ, FDE_K02_CONFIG=json.dumps(config), FDE_ENTRA_API_ID=clients['api'],
                       FDE_ENTRA_CLIENT_ID=clients['browser'], FDE_WORKSPACE_IDENTITIES=json.dumps(principals),
                       FDE_FILE_SCAN_MODE=file_scan_mode)

    with TemporaryDirectory(prefix='fde-workspace-') as directory:
        folder = Path(directory)
        (folder/'modules').mkdir()
        for name in ('main.bicep', 'main.bicepparam', 'modules/access.bicep'):
            shutil.copyfile(ROOT/'infra/enterprise-runtime'/name, folder/name)

        def run(name, *args):
            result = subprocess.run(args, cwd=folder, env=environment, capture_output=True)
            if result.returncode:
                raise ValueError(f'Workspace {name} failed. No changes applied.')
            if name != 'snapshot':
                return readback_json(io.BytesIO(result.stdout), description='workspace evidence', max_kib=4096)

        template = run('build', compiler, 'build', 'main.bicep', '--no-restore', '--stdout')
        run('snapshot', compiler, 'snapshot', 'main.bicepparam', '--subscription-id', subscription, '--resource-group', group,
            '--tenant-id', config['tenantId'], '--location', config['location'], '--deployment-name', 'main')
        snapshot = grant_readback(folder/'main.snapshot.json', description='workspace snapshot', max_kib=4096)
        options = ['--subscription', subscription, '--resource-group', group, '--name', 'main',
                   '--parameters', 'main.bicepparam', '--mode', 'Incremental', '--validation-level', 'Provider',
                   '--only-show-errors', '--output', 'json']
        validation = run('validate', 'az', 'deployment', 'group', 'validate', *options)
        proof = validation['properties']
        fingerprint = template['metadata']['_generator']['templateHash']
        if (not fingerprint or proof.get('templateHash') != fingerprint or proof.get('provisioningState') != 'Succeeded'
                or validation.get('error') or proof.get('error') or proof.get('diagnostics') or snapshot.get('diagnostics')
                or {name:item['value'] for name, item in proof['parameters'].items()} != parameters):
            raise ValueError('Provider validation does not match the workspace template and live inputs.')
        preview = run('what-if', 'az', 'deployment', 'group', 'what-if', *options,
                      '--result-format', 'FullResourcePayloads', '--no-pretty-print')
        return preview, snapshot['predictedResources'], proof


def completed_access(read, root, suffix, config, clients, principals, resume):
    failed_name, fingerprint = resume
    if not re.fullmatch(r'[\w.-]{1,64}', failed_name) or not re.fullmatch(r'[0-9]{1,20}', fingerprint):
        raise ValueError('Expected the failed workspace deployment name and its approved template hash.')
    deployments = root+'/Microsoft.Resources/deployments/'
    failed = deployments+failed_name
    name = 'fde-runtime-access-'+suffix
    module = deployments+name
    route = f'{root}/Microsoft.EventGrid/topics/fde-scans-{suffix}/eventSubscriptions/malware-results-{suffix}'

    def verify(target, state, parameters):
        record = read(target, '2022-09-01')
        properties = record['properties']
        if target == failed and 'fileScanMode' in properties['parameters']:
            parameters = dict(parameters, fileScanMode='defender')
        if (record['id'].lower() != target.lower() or properties['mode'] != 'Incremental'
                or properties['provisioningState'] != state
                or {key:item['value'] for key, item in properties['parameters'].items()} != parameters):
            raise ValueError('Workspace recovery deployment or inputs changed.')
        return properties

    inputs = dict(config=config, apiId=clients['api'], browserId=clients['browser'], identityBindings=principals)
    parent = verify(failed, 'Failed', inputs)
    if parent['templateHash'] != fingerprint:
        raise ValueError('Failed workspace template hash differs from the approved proposal.')
    operations = read(failed+'/operations', '2022-09-01')
    remaining = {module.lower():'Succeeded', route.lower():'Failed'}
    for entry in operations['value']:
        operation = entry['properties']
        state = operation['provisioningState']
        if operation['provisioningOperation'] == 'Read' and state == 'Succeeded':
            continue
        if (operation['provisioningOperation'] != 'Create'
                or remaining.pop(operation['targetResource']['id'].lower(), None) != state
                or state == 'Failed' and (operation.get('statusCode') != 'Conflict'
                    or operation['statusMessage']['error']['code'] != 'Managed Identity Authorization Error')):
            raise ValueError('Only a delivery authorization failure after successful access creation can be resumed.')
    if operations.get('nextLink') or remaining:
        raise ValueError('Incomplete workspace deployment operations.')

    access = verify(module, 'Succeeded', dict(principals, suffix=suffix))
    grants = set()
    subscription = root.lower().split('/resourcegroups/')[0]
    if len(access['outputResources']) != 5:
        raise ValueError('Expected exactly five completed workspace role assignments.')
    for target in access['outputResources']:
        resource = target['id']
        scope, kind, assignment = resource.lower().rpartition('/providers/microsoft.authorization/roleassignments/')
        if not kind or not scope.startswith(root.lower()+'/') or str(UUID(assignment)) != assignment:
            raise ValueError('Unexpected completed role assignment target.')
        record = read(resource, '2022-04-01')
        grant = record['properties']
        parent, separator, role = grant['roleDefinitionId'].lower().rpartition('/providers/microsoft.authorization/roledefinitions/')
        if (record['id'].lower() != resource.lower() or grant['scope'].lower() != scope
                or grant['principalType'] != 'ServicePrincipal' or grant.get('condition')
                or grant.get('delegatedManagedIdentityResourceId') or not separator or parent not in ('', subscription)):
            raise ValueError('Completed role assignment no longer matches its scope or principal type.')
        grants.add((scope, role, grant['principalId'].lower()))
    return name, grants


def compare(root, suffix, additions, resources, proof, *, recovery=False, defer_delivery=False, scan_required=True):
    group = root.split('/')[4]
    targets = {item['id'].lower():item for item in resources}
    validated = [item['id'].lower() for item in proof['validatedResources']]
    module = f'{root}/Microsoft.Resources/deployments/fde-runtime-access-{suffix}'.lower()
    if defer_delivery and not recovery or recovery and not scan_required:
        raise ValueError('Delivery can only be deferred for a verified stopped-site recovery.')
    count = 9 if scan_required else 6
    if recovery:
        count = 3 if defer_delivery else 4
    expected = set(targets) if recovery else set(targets) | {module}
    if (len(resources) != count or len(targets) != count or targets.keys() != additions.keys()
            or len(validated) != len(expected) or set(validated) != expected):
        raise ValueError('Bicep, provider validation and what-if must identify the same workspace resources.')

    source_only = Counter()
    for target, declared in targets.items():
        after = additions[target]
        projected = dict(declared, resourceGroup=group, properties=dict(declared['properties']))
        if after['name'] == declared['name'].rsplit('/', 1)[-1]:
            projected['name'] = after['name']
        if declared['type'] == 'Microsoft.Web/sites':
            if after.get('identity') == '*******':
                projected['identity'] = '*******'
                source_only['identity'] += 1
            if after['properties'].get('siteConfig') == '*******':
                projected['properties']['siteConfig'] = '*******'
                source_only['siteConfig'] += 1
        elif declared['type'] == 'Microsoft.Authorization/roleAssignments' and 'principalType' not in after['properties']:
            del projected['properties']['principalType']
            source_only['principalType'] += 1
        if json.dumps(after, sort_keys=True) != json.dumps(projected, sort_keys=True):
            raise ValueError('Azure what-if differs from the Bicep declaration outside the known projections.')
    return targets, dict(source_only)


def principal_guard(root, suffix, reader):
    identity = f'{root}/Microsoft.ManagedIdentity/userAssignedIdentities/id-fde-read-{suffix}'
    return (
        f"[if(and(and(equals('{UUID(reader)}', reference('{identity}', '2024-11-30').principalId), "
        "equals(parameters('worker'), reference(resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', "
        "format('id-fde-ingest-{0}', variables('installation'))), '2024-11-30').principalId)), "
        "if(empty(parameters('delivery')), true(), equals(parameters('delivery'), reference(resourceId('Microsoft.EventGrid/topics', "
        "format('fde-scans-{0}', variables('installation'))), '2025-02-15', 'full').identity.principalId))), "
        "'ServicePrincipal', fail('Workspace identities changed. Refresh the Azure metadata and preview again.'))]"
    )