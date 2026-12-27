"""Offline installation, release and public full-design contracts."""

import asyncio
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fde import version
from infra import package, release
from research import app_service


@unittest.skipUnless(release.bicep_cli(), 'Offline template checks require the Bicep CLI')
class EnterpriseFoundation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.template = release.compile_foundation()
        cls.resources = cls.template['resources']
        cls.config = cls.template['outputs']['config']['value']
        cls.modules = {item['name']: item['properties'] for item in cls.resources
                       if item['type'] == 'Microsoft.Resources/deployments'}

    def module(self, prefix):
        result, = [value for name, value in self.modules.items() if prefix in name]
        return result

    def test_enterprise_stack_propagates_workspace_outputs_in_order(self):
        entry = release.ROOT/'infra/enterprise-stack.bicep'
        result = subprocess.run([release.bicep_cli(), 'build', str(entry), '--no-restore', '--stdout'],
                                check=True, capture_output=True, text=True)
        stack = json.loads(result.stdout)
        self.assertNotIn('workspaceHost', stack['parameters'])
        self.assertNotIn('azurewebsites.net', result.stdout)
        self.assertIn('registrationScope', stack['outputs']['config']['value'])
        self.assertIn('toLower(resourceGroup().id)', stack['outputs']['config']['value'])
        stages = {item['name']:item for item in stack['resources']}
        self.assertEqual(set(stages), {'fde-enterprise-foundation', 'fde-enterprise-transport', 'fde-enterprise-workspace'})
        self.assertIn('fde-enterprise-foundation', str(stages['fde-enterprise-transport']['dependsOn']))
        self.assertEqual(stack['parameters']['fileScanMode']['defaultValue'], 'defender')
        self.assertEqual(stages['fde-enterprise-transport']['condition'], "[equals(parameters('fileScanMode'), 'defender')]")
        workspace = stages['fde-enterprise-workspace']
        self.assertEqual(workspace['properties']['parameters']['fileScanMode']['value'], "[parameters('fileScanMode')]")
        self.assertIn('fde-enterprise-transport', str(workspace['dependsOn']))
        self.assertIn('outputs.config.value', workspace['properties']['parameters']['config']['value'])
        for name in ('workspaceHost', 'gatewayId', 'workerSettings'):
            value = stack['outputs'][name]['value']
            self.assertIn('fde-enterprise-workspace', value)
            self.assertIn('outputs.'+name+'.value', value)

    def test_runtime_bicep_is_additive_disabled_and_keyless(self):
        from infra.knowledge_check import STARTUP

        folder = release.ROOT/'infra/enterprise-runtime'
        compiler = release.bicep_cli()
        env = dict(os.environ, FDE_K02_CONFIG='{}', FDE_ENTRA_API_ID=str(uuid4()), FDE_ENTRA_CLIENT_ID=str(uuid4()))

        def compile_stage(stage, inputs):
            output = subprocess.run([compiler, 'build', str(folder/(stage+'.bicep')), '--no-restore', '--stdout'],
                                    capture_output=True, check=True, text=True)
            stage_template = json.loads(output.stdout)
            self.assertEqual(set(stage_template['parameters']), inputs)
            self.assertIn('fail(', stage_template['variables']['suffix'])
            self.assertIn('tenantId', str(stage_template['variables']['checks']))
            compiled = subprocess.run([compiler, 'build-params', str(folder/(stage+'.bicepparam')), '--no-restore', '--stdout'],
                                      env=env, capture_output=True, check=True, text=True)
            params = json.loads(json.loads(compiled.stdout)['parametersJson'])['parameters']
            self.assertEqual(set(params), inputs)
            return stage_template

        transport = compile_stage('transport', {'config'})
        template = compile_stage('main', {'config', 'apiId', 'browserId', 'identityBindings', 'fileScanMode', 'turnTraceMonitorName', 'interactiveDeployment', 'entityGraphs'})
        self.assertEqual(template['parameters']['interactiveDeployment']['defaultValue'], 'gpt-5.4-mini')
        self.assertNotIn('FDE_INTERACTIVE_DEPLOYMENT', str(template['outputs']['workerSettings']))
        self.assertEqual(template['parameters']['turnTraceMonitorName']['defaultValue'], '')
        self.assertNotIn('ConnectionString', str(template['outputs']))
        self.assertNotIn('FDE_TRACE_ENTERPRISE_TURNS', str(template['outputs']))
        self.assertEqual(template['parameters']['fileScanMode']['allowedValues'], ['defender', 'pilot'])
        self.assertEqual(template['parameters']['fileScanMode']['defaultValue'], 'defender')
        variables = template['variables']
        self.assertIn('azure-fde-enterprise', variables['expected'])
        self.assertIn('enableKnowledge', str(variables['checks']))
        self.assertEqual(transport['variables']['expected'], variables['expected'])
        resources = transport['resources'] + template['resources']
        expected = ['Microsoft.Storage/storageAccounts/queueServices/queues', 'Microsoft.EventGrid/topics',
                    'Microsoft.EventGrid/topics/eventSubscriptions', 'Microsoft.Web/sites',
                    'Microsoft.Web/sites/basicPublishingCredentialsPolicies', 'Microsoft.Web/sites/basicPublishingCredentialsPolicies',
                    'Microsoft.Resources/deployments']
        self.assertCountEqual([item['type'] for item in transport['resources']], expected[:2])
        self.assertCountEqual([item['type'] for item in template['resources']], expected[2:])
        by_type = {item['type']:item for item in resources}
        access = by_type['Microsoft.Resources/deployments']['properties']
        delivery_id = access['parameters']['delivery']['value']
        self.assertEqual(template['parameters']['identityBindings']['defaultValue'], {})
        self.assertEqual(by_type['Microsoft.Resources/deployments']['condition'], "[empty(variables('completedAccess'))]")
        self.assertIn('accessName', str(variables['checks']))
        self.assertIn('deferDelivery', str(variables['checks']))
        self.assertIn('deferDelivery', by_type[expected[2]]['condition'])
        self.assertIn('scanRequired', by_type[expected[2]]['condition'])
        self.assertIn('Microsoft.Resources/deployments', str(by_type[expected[3]]['dependsOn']))
        self.assertIn('Microsoft.Resources/deployments', str(by_type[expected[2]]['dependsOn']))
        self.assertIn('Microsoft.EventGrid/topics/eventSubscriptions', str(by_type[expected[3]]['dependsOn']))
        self.assertEqual(set(access['parameters']), {'suffix', 'reader', 'worker', 'delivery'})
        self.assertIn('identityBindings', delivery_id)
        self.assertIn('Microsoft.EventGrid/topics', delivery_id)
        self.assertIn('identity.principalId', delivery_id)
        self.assertIn('scan-results', by_type[expected[0]]['name'])
        self.assertEqual(by_type[expected[0]]['apiVersion'], '2025-06-01')
        self.assertEqual(by_type[expected[0]]['properties'], {})
        topic = by_type['Microsoft.EventGrid/topics']
        self.assertEqual(topic['identity'], {'type':'SystemAssigned'})
        self.assertTrue(topic['properties']['disableLocalAuth'])
        self.assertEqual(topic['properties']['minimumTlsVersionAllowed'], '1.2')
        self.assertEqual(topic['properties']['inputSchema'], 'EventGridSchema')
        delivery = by_type['Microsoft.EventGrid/topics/eventSubscriptions']['properties']
        self.assertEqual(delivery['filter']['includedEventTypes'], ['Microsoft.Security.MalwareScanningResult'])
        self.assertEqual(delivery['eventDeliverySchema'], 'EventGridSchema')
        self.assertNotIn('destination', delivery)
        target = delivery['deliveryWithResourceIdentity']
        self.assertEqual(target['identity']['type'], 'SystemAssigned')
        self.assertEqual(target['destination']['endpointType'], 'StorageQueue')
        self.assertIn('stfdelib', target['destination']['properties']['resourceId'])
        self.assertEqual(target['destination']['properties']['queueName'], 'scan-results')
        route, = compile_stage('delivery', {'config'})['resources']
        self.assertEqual(route['type'], 'Microsoft.EventGrid/topics/eventSubscriptions')
        self.assertEqual(route['name'], by_type[route['type']]['name'])
        self.assertEqual(route['properties'], delivery)
        site = by_type['Microsoft.Web/sites']
        self.assertIn('fde-workspace-', variables['gatewayName'])
        self.assertIn('asp-fdek-', site['properties']['serverFarmId'])
        self.assertIs(site['properties']['enabled'], False)
        self.assertTrue(site['properties']['httpsOnly'])
        self.assertEqual(site['identity']['type'], 'UserAssigned')
        users = site['identity']['userAssignedIdentities']
        self.assertEqual(len(users), 2)
        for identity in ('id-fde-config-', 'id-fde-read-'):
            self.assertIn(identity, str(users))
        self.assertNotIn('id-fde-ingest-', str(users))
        config = site['properties']['siteConfig']
        self.assertEqual(config['appCommandLine'], STARTUP['gateway'])
        self.assertEqual(config['healthCheckPath'], '/healthz')
        self.assertIs(config['scmIpSecurityRestrictionsUseMain'], False)
        self.assertIn('--no-access-log', config['appCommandLine'])
        self.assertNotIn('*', config['appCommandLine'])
        self.assertEqual(config['ipSecurityRestrictionsDefaultAction'], 'Deny')
        self.assertEqual(config['scmIpSecurityRestrictionsDefaultAction'], 'Deny')
        self.assertEqual((config['minTlsVersion'],config['scmMinTlsVersion']), ('1.2','1.2'))
        self.assertEqual(config['ftpsState'], 'Disabled')
        self.assertTrue(all(item['properties']['allow'] is False for item in resources if item['type'].endswith('Policies')))
        shared = variables['shared']
        self.assertEqual(shared['FDE_RUN_LIVE'], '0')
        self.assertEqual(shared['FDE_AUTH_MODE'], 'entra')
        self.assertEqual(shared['FDE_TRACE_PUBLIC_TURNS'], '0')
        self.assertEqual(shared['OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT'], 'false')
        self.assertNotIn('FDE_WORKSPACE_HOST', shared)
        self.assertNotIn('azurewebsites.net', str(template))
        hostname = template['outputs']['workspaceHost']['value']
        self.assertIn('reference(', hostname)
        self.assertIn('Microsoft.Web/sites', hostname)
        self.assertIn('defaultHostName', hostname)
        self.assertIn('FDE_CONFIG_CLIENT_ID', str(config['appSettings']))
        self.assertIn('FDE_TRACE_ENTERPRISE_TURNS', str(config['appSettings']))
        self.assertIn('FDE_INTERACTIVE_DEPLOYMENT', str(config['appSettings']))
        self.assertIn('turnTraceMonitorName', str(config['appSettings']))
        worker = str(template['outputs']['workerSettings'])
        self.assertIn('FDE_WORKSPACE_HOST', worker)
        self.assertIn('defaultHostName', worker)
        self.assertIn('id-fde-ingest-', worker)
        self.assertNotIn('FDE_CONFIG_CLIENT_ID', worker)
        self.assertEqual(template['outputs']['workerSiteConfig']['value'], dict(alwaysOn=True, appCommandLine=STARTUP['worker']))
        self.assertNotIn('create_worker', str(resources))
        for prohibited in ('FDE_PUBLIC_ENDPOINT','FDE_HOSTED_ENDPOINT','FDE_EXTERNAL_SCOPES','FDE_GRAPH_RELEASES',
                           'FDE_CONNECTOR_TRUST','FDE_GITHUB_APP_PEM','listKeys(', 'connectionString', 'Microsoft.Security/defenderForStorageSettings'):
            self.assertNotIn(prohibited, str(resources))
        access = by_type['Microsoft.Resources/deployments']['properties']['template']
        assignments = access['resources']
        self.assertEqual(len(assignments), 4)
        self.assertEqual(access['variables']['principals'], [f"[parameters('{role}')]" for role in ('reader','worker','delivery')])
        for item in assignments:
            self.assertEqual(item['type'], 'Microsoft.Authorization/roleAssignments')
            guard = item['properties']['principalType']
            self.assertTrue(guard.startswith('[if(and(and(equals('))
            self.assertIn("'ServicePrincipal', fail(", guard)
            for role, prefix in [('reader','id-fde-read-'), ('worker','id-fde-ingest-'), ('delivery','fde-scans-')]:
                self.assertIn(f"equals(parameters('{role}'), reference(", guard)
                self.assertIn(prefix, guard)
        for scope, principal, role in [('default/analysis','reader','blobReader'), ('ai-fdek-', 'reader','openAIUser'),
                                       ('default/FdeSources','worker','tableWriter')]:
            assignment, = [item for item in assignments if scope in item['scope']]
            self.assertEqual(assignment['properties']['principalId'], f"[parameters('{principal}')]")
            self.assertIn(f"variables('{role}')", assignment['properties']['roleDefinitionId'])
        queue, = [item for item in assignments if 'default/scan-results' in item['scope']]
        self.assertIn('copy', queue)
        self.assertEqual(queue['condition'], "[not(empty(parameters('delivery')))]")
        self.assertEqual(access['variables']['access'], [dict(principal="[parameters('worker')]", role="[variables('messageProcessor')]"),
                                                        dict(principal="[parameters('delivery')]", role="[variables('messageSender')]")])

    def test_check_foundation_does_not_run_azure_commands(self):
        args = SimpleNamespace(check_profile=False, check_foundation=True, enable_knowledge=True,
                               tenant_id=str(uuid4()), initial_admin_id=str(uuid4()), initial_admin_type='Group',
                               location='eastus2', chat_sku='DataZoneStandard', model='gpt-5.4-mini',
                               capacity=25, embedding_capacity=5, publisher_id=None)
        with patch.object(release, 'command') as command, patch.object(release, 'compile_foundation', return_value=self.template):
            with patch('sys.stdout', new_callable=io.StringIO) as output:
                release.release(args)
            report = json.loads(output.getvalue())
            self.assertEqual(report['mode'], 'offline')
            self.assertEqual(report['template'], 'infra/enterprise.bicep')
            self.assertEqual(report['parameters']['embeddingCapacity']['value'], 5)
            self.assertEqual(report['parameters']['initialAdminId']['value'], args.initial_admin_id)
            self.assertEqual(report['requiredAnalyzerDefaults'], self.config['requiredAnalyzerDefaults'])
            for invalid in [dict(capacity=0), dict(embedding_capacity=1001), dict(model='gpt-6.3-astra'),
                            dict(publisher_id=str(uuid4())), dict(chat_sku=None)]:
                with patch.dict(vars(args), invalid), self.assertRaises(ValueError):
                    release.release(args)
            command.assert_not_called()

    def test_empty_platform_and_worker(self):
        resources = list(self.resources)
        for module in self.modules.values():
            resources.extend(module['template']['resources'])
        self.assertTrue(self.config['enableKnowledge'])
        self.assertIn('fail(', self.template['variables']['suffix'])
        self.assertNotIn('defaultValue', self.template['parameters']['chatSku'])
        types = [item['type'] for item in resources]
        self.assertEqual(types.count('Microsoft.ManagedIdentity/userAssignedIdentities'), 3)
        self.assertEqual(types.count('Microsoft.Web/sites'), 1)
        self.assertEqual(types.count('Microsoft.Search/searchServices'), 1)
        self.assertFalse(any(kind.startswith(('Microsoft.Network/', 'Microsoft.Search/searchServices/',
                                             'Microsoft.KeyVault/vaults/', 'Microsoft.Resources/deploymentScripts'))
                             for kind in types))
        services = {item['type']: item['properties'] for item in self.resources if 'properties' in item}
        for name in ('Microsoft.Search/searchServices', 'Microsoft.CognitiveServices/accounts'):
            self.assertIs(services[name]['disableLocalAuth'], True)
            self.assertEqual(services[name]['publicNetworkAccess'].lower(), 'enabled')
        self.assertNotIn('authOptions', services['Microsoft.Search/searchServices'])
        self.assertTrue(services['Microsoft.KeyVault/vaults']['enableRbacAuthorization'])
        self.assertTrue(services['Microsoft.KeyVault/vaults']['enablePurgeProtection'])
        models = {item['properties']['model']['name'] for item in self.resources
                  if item['type'] == 'Microsoft.CognitiveServices/accounts/deployments'}
        self.assertEqual(models, {'gpt-5.4-mini', 'text-embedding-3-large'})
        self.assertEqual(self.config['requiredAnalyzerDefaults']['modelDeployments'], {
            'prebuilt-analyzer-completion-mini': self.config['planner'],
            'prebuilt-analyzer-embedding': self.config['embedding']})
        worker, = [item for item in self.resources if item['type'] == 'Microsoft.Web/sites']
        identity, = worker['identity']['userAssignedIdentities']
        self.assertIn('ingestionId', identity)
        self.assertIs(worker['properties']['enabled'], False)
        self.assertTrue(worker['properties']['httpsOnly'])
        settings = worker['properties']['siteConfig']
        self.assertEqual(settings['ipSecurityRestrictionsDefaultAction'], 'Deny')
        self.assertEqual(settings['scmIpSecurityRestrictionsDefaultAction'], 'Deny')
        self.assertEqual([item['properties']['allow'] for item in self.resources
                          if item['type'].endswith('/basicPublishingCredentialsPolicies')], [False, False])
        environment = {item['name']: item['value'] for item in settings['appSettings']}
        self.assertEqual(environment['WEBJOBS_STOPPED'], '1')
        self.assertEqual(environment['FDE_RUN_LIVE'], '0')
        self.assertEqual(environment['FDE_TRACE_PUBLIC_TURNS'], '0')
        self.assertEqual(environment['OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT'], 'false')
        self.assertNotIn('FDE_HOSTED_ENDPOINT', environment)

    def test_library_and_grant_boundaries(self):
        storage = self.module('fde-library-')['template']
        account, = [item['properties'] for item in storage['resources'] if item['type'] == 'Microsoft.Storage/storageAccounts']
        self.assertFalse(account['allowSharedKeyAccess'])
        self.assertFalse(account['allowBlobPublicAccess'])
        self.assertTrue(account['supportsHttpsTrafficOnly'])
        self.assertEqual([item['properties']['publicAccess'] for item in storage['resources']
                          if item['type'].endswith('/containers')], ['None', 'None'])
        self.assertFalse(any(item['type'].endswith('/managementPolicies') for item in storage['resources']))
        self.assertEqual(storage['outputs']['config']['value']['queue'], 'ingestion')
        self.assertEqual(storage['outputs']['config']['value']['catalog'], 'FdeSources')
        access = self.module('fde-access-')['template']
        for template in (storage, access):
            for resource in template['resources']:
                if resource['type'] == 'Microsoft.Authorization/roleAssignments':
                    self.assertEqual(resource['properties']['principalType'], 'ServicePrincipal')
                    self.assertRegex(resource['scope'], r"/(containers|tables|queues|searchServices|accounts)'")
                    self.assertNotIn('initialAdmin', str(resource))
        for template, expected in [(storage, {'originalAccess': [('configuration', 'blobWriter'), ('ingestion', 'blobReader')],
                                              'catalogAccess': [('configuration', 'tableWriter'), ('ingestion', 'tableReader'),
                                                                ('retrieval', 'tableReader')],
                                              'queueAccess': [('configuration', 'messageSender'), ('ingestion', 'messageProcessor')]}),
                                   (access, {'searchAccess': [('configuration', 'searchServiceContributor'),
                                                              ('ingestion', 'searchIndexDataContributor'),
                                                              ('retrieval', 'searchIndexDataReader')],
                                             'modelAccess': [('search', 'openAIUser'), ('ingestion', 'openAIUser'),
                                                             ('ingestion', 'contentUnderstandingReader')]})]:
            for assignment, roles in expected.items():
                self.assertEqual(template['variables'][assignment], [
                    dict(principal=f"[parameters('{principal}Principal')]", role=f"[variables('{role}')]")
                    for principal, role in roles])


class Release(unittest.IsolatedAsyncioTestCase):
    def test_isolated_enterprise_role_archives(self):
        import importlib
        import sys
        from types import ModuleType
        from zipfile import ZipFile
        from infra.knowledge_check import package_role, runtime_inputs

        with tempfile.TemporaryDirectory() as directory, patch('socket.socket.connect', side_effect=AssertionError('network')):
            root = Path(directory).resolve()
            for role, other in [('gateway', 'worker'), ('worker', 'gateway')]:
                archive = root/(role+'.zip')
                package_role(role, archive)
                package_role(role, archive, check=True)
                with self.assertRaises(FileExistsError):
                    package_role(role, archive)
                with self.assertRaises(ValueError):
                    package_role(other, archive, check=True)
                with ZipFile(archive) as bundle:
                    self.assertEqual(set(bundle.namelist()), {'requirements.txt', *runtime_inputs(role)['files']})
                    self.assertFalse(any(name.startswith(('infra/', 'tests/', 'pilot/', 'hosted/', '.'))
                                         for name in bundle.namelist()))
                    bundle.extractall(root/role)
                module = ModuleType('isolated_'+role)
                module.__path__ = [str(root/role/'fde')]
                with patch.dict(sys.modules, {module.__name__:module}):
                    runtime = importlib.import_module(module.__name__+'.azure_runtime')
                    self.assertTrue(callable(getattr(runtime, 'create_'+role)))
                    if role == 'gateway':
                        enterprise = importlib.import_module(module.__name__+'.enterprise')
                        self.assertEqual(enterprise.ROOT, root/role)
                        browser = importlib.import_module(module.__name__+'.browser')
                        self.assertIn(b'id="topology"', browser.icon_sprite())
                    else:
                        with self.assertRaises(ModuleNotFoundError):
                            importlib.import_module(module.__name__+'.enterprise')
                with ZipFile(archive, 'a') as bundle:
                    bundle.writestr('unexpected.txt', 'synthetic')
                with self.assertRaisesRegex(ValueError, 'unexpected'):
                    package_role(role, archive, check=True)

    def test_enterprise_runtime_inputs_are_private_and_bounded(self):
        import ast
        from infra.knowledge_check import runtime_inputs

        for role in ('gateway', 'worker'):
            spec = runtime_inputs(role)
            paths = set(spec['files'])
            self.assertIn('fde/azure_runtime.py', paths)
            self.assertEqual('fde/enterprise.html' in paths, role == 'gateway')
            self.assertEqual('fde/model.py' in paths, role == 'gateway')
            for requirement in ('agent-framework-core', 'agent-framework-openai', 'mcp', 'python-dotenv'):
                self.assertEqual(any(item.startswith(requirement) for item in spec['requirements']), role == 'gateway')
            self.assertEqual(any('msal-browser.min.js' in name for name in paths), role == 'gateway')
            self.assertEqual(any('azure-ai-contentunderstanding' in name for name in spec['requirements']), role == 'worker')
            self.assertEqual('graphifyy[terraform]==0.9.133' in spec['requirements'], role == 'worker')
            self.assertNotIn('fde/preview.py', paths)
            self.assertFalse(any(name.startswith(('pilot/', 'hosted/', 'tests/', '.')) for name in paths))
            self.assertEqual({name for name in paths if name.startswith('research/')},
                             {'research/topology.py', 'research/topology.js', 'research/azure2.json'} if role == 'gateway' else set())
            self.assertEqual('node_modules/elkjs/lib/elk.bundled.js' in paths, role == 'gateway')
            for name in paths:
                if not name.endswith('.py'):
                    continue
                tree = ast.parse(package.source(name).read_text(encoding='utf-8'))
                for node in tree.body:
                    if isinstance(node, ast.ImportFrom) and node.level:
                        modules = [node.module] if node.module else [item.name for item in node.names]
                        for module in modules:
                            self.assertIn(f'fde/{module}.py', paths, name)
                    elif isinstance(node, ast.ImportFrom):
                        self.assertNotIn(node.module.split('.')[0], ('pilot', 'research', 'hosted', 'sqlalchemy'), name)
        with self.assertRaises(ValueError):
            runtime_inputs('public')

    def test_runtime_what_if_cli_passes_explicit_stage_and_keeps_live_blockers(self):
        from infra import knowledge_check

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory)/'preview.json'
            subscription = str(uuid4())
            topic = f'/subscriptions/{subscription}/resourceGroups/test/providers/Microsoft.EventGrid/topics/fde-scans-abcdefgh12345'
            preview = dict(status='Succeeded', changes=[dict(resourceId=topic, changeType='Create', after=dict(properties={}))])
            source.write_text(json.dumps(preview), encoding='utf-8-sig')
            args = ['infra.knowledge_check', '--subscription', subscription, '--resource-group', 'test',
                    '--deployment', 'k02', '--runtime', '--what-if', str(source)]
            with patch.object(knowledge_check, 'AzureCliCredential'), patch.object(knowledge_check.httpx, 'Client'), \
                    patch.object(knowledge_check, 'inspect', return_value=dict(blockers=['defender'])) as inspect:
                with patch('sys.argv', args), patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
                    knowledge_check.main()
                inspect.assert_not_called()
                for stage in ('transport', 'workspace'):
                    with patch('sys.argv', [*args, '--stage', stage]), patch('sys.stdout', new_callable=io.StringIO):
                        self.assertEqual(knowledge_check.main(), 1)
                    self.assertEqual(inspect.call_args.kwargs['stage'], stage)
                    self.assertEqual(inspect.call_args.kwargs['preview'], preview)
                    self.assertTrue(inspect.call_args.kwargs['runtime'])
                args.remove('--runtime')
                with patch('sys.argv', [*args, '--stage', 'transport']), patch('sys.stdout', new_callable=io.StringIO):
                    self.assertEqual(knowledge_check.main(), 1)
                self.assertFalse(inspect.call_args.kwargs['runtime'])
                self.assertEqual(inspect.call_args.kwargs['preview'], preview)
                inspect.reset_mock()
                for flags in (['--stage', 'workspace'], ['--stage', 'transport', '--transport-inventory'],
                              ['--stage', 'transport', '--search-capacity'], ['--stage', 'transport', '--scan-cap-gb', '1']):
                    with patch('sys.argv', [*args, *flags]), patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
                        knowledge_check.main()
                inspect.assert_not_called()

    def test_workspace_preview_is_opt_in_and_cannot_accept_user_evidence(self):
        from infra import knowledge_check

        objects = [str(uuid4()), str(uuid4())]
        command = ['infra.knowledge_check', '--subscription', str(uuid4()), '--resource-group', 'demo',
                   '--deployment', 'foundation', '--workspace-preview', *objects]
        with patch.object(knowledge_check, 'AzureCliCredential') as credential, patch.object(knowledge_check.httpx, 'Client'), \
                patch.object(knowledge_check, 'inspect', return_value=dict(blockers=['worker_running'])) as inspect:
            for flags in ([], ['--runtime','--stage','workspace','--what-if','-'], ['--runtime','--transport-inventory'],
                          ['--runtime','--defer-delivery']):
                with patch('sys.argv', command+flags), patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
                    knowledge_check.main()
            with patch('sys.argv', [*command[:-3], '--runtime', '--resume-workspace', 'failed', '123']), \
                    patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
                knowledge_check.main()
            credential.assert_not_called()
            with patch('sys.argv', [*command,'--runtime']), patch('sys.stdout', new_callable=io.StringIO) as output:
                self.assertEqual(knowledge_check.main(), 1)
            self.assertEqual(list(map(str, inspect.call_args.kwargs['workspace_objects'])), objects)
            self.assertNotIn(objects[0], output.getvalue())
            with patch('sys.argv', [*command, '--runtime', '--resume-workspace', 'failed', '123']), \
                    patch('sys.stdout', new_callable=io.StringIO):
                self.assertEqual(knowledge_check.main(), 1)
            self.assertEqual(inspect.call_args.kwargs['resume'], ['failed', '123'])

    def test_workspace_preview_pins_the_provider_template_and_parameters(self):
        from infra import workspace_preview

        root = f'/subscriptions/{uuid4()}/resourceGroups/demo/providers'
        config = dict(tenantId=str(uuid4()), location='swedencentral')
        clients = dict(api=str(uuid4()), browser=str(uuid4()))
        pins = {key:str(uuid4()) for key in ('reader', 'worker', 'delivery')}
        parameters = dict(config=config, apiId=clients['api'], browserId=clients['browser'], identityBindings=pins,
                  fileScanMode='defender')
        proof = dict(templateHash='12345', provisioningState='Succeeded', timestamp='2026-12-23T00:00:00Z',
                     parameters={key:dict(value=value) for key, value in parameters.items()})
        operations = []

        def tool(command, *, cwd, env, capture_output):
            self.assertTrue(capture_output)
            self.assertNotEqual(cwd, release.ROOT)
            self.assertEqual(json.loads(env['FDE_WORKSPACE_IDENTITIES']), pins)
            self.assertEqual(env['FDE_FILE_SCAN_MODE'], parameters['fileScanMode'])
            if command[0] == 'az':
                self.assertEqual(command[1:3], ('deployment', 'group'))
                self.assertEqual(command[command.index('--subscription')+1], root.split('/')[2])
                self.assertEqual(command[command.index('--resource-group')+1], 'demo')
                self.assertEqual(command[command.index('--mode')+1], 'Incremental')
                operations.append(command[3])
                self.assertIn(command[3], ('validate', 'what-if'))
                result = dict(properties=proof) if command[3] == 'validate' else dict(changes=[])
            else:
                self.assertIn(command[1], ('build', 'snapshot'))
                result = dict(metadata={'_generator':dict(templateHash='12345')})
            return SimpleNamespace(returncode=0, stdout=json.dumps(result).encode())

        with patch.object(workspace_preview, 'bicep_cli', return_value='bicep'), \
                patch.object(workspace_preview.subprocess, 'run', side_effect=tool), \
                patch.object(workspace_preview, 'grant_readback', return_value=dict(predictedResources=[])):
            workspace_preview.collect(root, config, clients, pins)
            self.assertEqual(operations, ['validate', 'what-if'])
            with patch.dict(parameters, fileScanMode='pilot'), patch.dict(proof['parameters'], fileScanMode=dict(value='pilot')):
                workspace_preview.collect(root, config, clients, pins, file_scan_mode='pilot')
            for change in (dict(templateHash='other'), dict(provisioningState='Failed'), dict(parameters={}),
                           dict(diagnostics=[dict(code='NestedDeploymentShortCircuited')]),
                           dict(parameters=dict(proof['parameters'], browserId=dict(value=str(uuid4()))))):
                operations.clear()
                with patch.dict(proof, change), self.assertRaisesRegex(ValueError, 'Provider validation'):
                    workspace_preview.collect(root, config, clients, pins)
                self.assertEqual(operations, ['validate'])

    def test_transport_preview_pipe_checks_input_before_sign_in(self):
        from infra import knowledge_check

        subscription = str(uuid4())
        root = f'/subscriptions/{subscription}/resourceGroups/test/providers'
        topic = root+'/Microsoft.EventGrid/topics/fde-scans-abcdefgh12345'
        queue = root+'/Microsoft.Storage/storageAccounts/stfdelibabcdefgh12345/queueServices/default/queues/scan-results'
        preview = dict(changes=[dict(resourceId=target, changeType='Create', after={'properties':{}}) for target in (topic, queue)])
        args = ['infra.knowledge_check', '--subscription', subscription, '--resource-group', 'test',
                '--deployment', 'k02', '--stage', 'transport', '--what-if', '-']
        with patch('sys.argv', args), patch.object(knowledge_check, 'AzureCliCredential') as credential, \
                patch.object(knowledge_check.httpx, 'Client'), patch.object(knowledge_check, 'inspect', return_value=dict(blockers=[])) as review:
            valid = json.dumps(preview).encode()
            for raw in (b'', b'private-invalid-input', b'\xff', b'{"changes":[]}', b'{"Changes":[],'+valid[1:],
                        b'{"extra":NaN,'+valid[1:], valid+b' '*(4*1024*1024)):
                stream = io.TextIOWrapper(io.BytesIO(raw))
                with patch('sys.stdin', stream), patch('sys.stderr', new_callable=io.StringIO) as error, self.assertRaises(SystemExit):
                    knowledge_check.main()
                self.assertNotIn('private-invalid-input', error.getvalue())
                self.assertNotIn(subscription, error.getvalue())
            credential.assert_not_called()
            review.assert_not_called()
            stream = io.TextIOWrapper(io.BytesIO(json.dumps(preview).encode('utf-8-sig')))
            with patch('sys.stdin', stream), patch('sys.stdout', new_callable=io.StringIO) as output:
                self.assertEqual(knowledge_check.main(), 0)
            self.assertEqual(review.call_args.kwargs['preview'], preview)
            self.assertEqual(review.call_args.kwargs['stage'], 'transport')
            self.assertFalse(review.call_args.kwargs['runtime'])
            self.assertNotIn(subscription, output.getvalue())

    def test_runtime_preview_rejects_bad_files_before_credentials(self):
        from infra import knowledge_check

        subscription = str(uuid4())
        topic = f'/subscriptions/{subscription}/resourceGroups/test/providers/Microsoft.EventGrid/topics/fde-scans-abcdefgh12345'
        change = dict(resourceId=topic, changeType='Create', after=dict(properties={}))
        with tempfile.TemporaryDirectory() as directory, patch.object(knowledge_check, 'AzureCliCredential') as credential, \
                patch.object(knowledge_check.httpx, 'Client') as client:
            source = Path(directory)/'preview.json'
            args = ['infra.knowledge_check', '--subscription', subscription, '--resource-group', 'test', '--deployment', 'k02',
                    '--runtime', '--stage', 'transport', '--what-if', str(source)]
            for text in ('{', 'null', '{"changes":[]}', ' '*((4*1024*1024)+1),
                         '{"changes":[{"changeType":"Delete"}],"changes":['+json.dumps(change)+']}',
                         '{"Changes":[],"changes":['+json.dumps(change)+']}',
                         '{"amount":NaN,"changes":['+json.dumps(change)+']}',
                         json.dumps(dict(changes=[dict(change, resourceId=topic.replace('/test/','/different/'))])),
                         json.dumps(dict(changes=[dict(change, before={})])),
                         json.dumps(dict(changes=[dict(change, changeType='Delete', before=dict(private='not-for-output'))]))):
                source.write_text(text, encoding='utf-8')
                with patch('sys.argv', args), patch('sys.stderr', new_callable=io.StringIO) as output, self.assertRaises(SystemExit) as invalid:
                    knowledge_check.main()
                self.assertEqual(invalid.exception.code, 2)
                for hidden in (topic, directory, 'not-for-output'):
                    self.assertNotIn(hidden, output.getvalue())
            credential.assert_not_called()
            client.assert_not_called()

    def test_runtime_preview_rejects_conflicting_or_incomplete_changes(self):
        from infra.knowledge_check import preview_additions

        root = f'/subscriptions/{uuid4()}/resourcegroups/demo/providers'
        topic = root+'/microsoft.eventgrid/topics/fde-scans-abcdefgh12345'
        before = root+'/microsoft.storage/storageaccounts/stfdelibabcdefgh12345'
        create = dict(resourceId=topic, changeType='Create', after=dict(id=topic, properties={}))
        ignored = dict(resourceId=before, changeType='Ignore')
        preview = dict(status='Succeeded', properties=dict(changes=[ignored, create]))
        self.assertEqual(preview_additions(preview, root), {topic:create['after']})
        for extra in (dict(ignored, resourceId=topic.upper()), dict(ignored, changeType='NoChange', resourceId=topic),
                      dict(ignored, unsupportedReason='unresolved'), dict(ignored, resourceId=''),
                      dict(ignored, changeType='NoChange', delta=[dict(propertyChangeType='Modify')])):
            with self.assertRaises(ValueError):
                preview_additions(dict(changes=[extra, create]), root)
        with self.assertRaises(ValueError):
            preview_additions(dict(preview, changes=[dict(changeType='Delete', resourceId=before)]), root)

    def test_runtime_what_if_rejects_drift_and_unknown_grants(self):
        from infra.knowledge_check import ARM, runtime_checks

        subscription = '/subscriptions/'+str(uuid4())
        root = subscription+'/resourceGroups/Group/providers'
        suffix = 'abcdefgh12345'
        site = root+'/Microsoft.Web/sites/fde-workspace-'+suffix
        storage = root+'/Microsoft.Storage/storageAccounts/stfdelib'+suffix
        topic = root+'/Microsoft.EventGrid/topics/fde-scans-'+suffix
        queue = storage+'/queueServices/default/queues/scan-results'
        prefix = root+'/Microsoft.ManagedIdentity/userAssignedIdentities/id-fde-'
        identities = {key:prefix+label+'-'+suffix for key, label in [('configuration','config'),('ingestion','ingest'),('retrieval','read')]}
        clients = {name:str(uuid4()) for name in ('api', 'browser', *identities)}
        principals = {name:str(uuid4()) for name in ('search', 'delivery', *identities)}
        config = dict(plan=root+'/Microsoft.Web/serverfarms/asp-fdek-'+suffix, identities=identities, location='swedencentral',
                      tenantId=str(uuid4()), initialAdminId=str(uuid4()), initialAdminType='User')
        environment = dict(
            FDE_ENABLE_KNOWLEDGE='1', FDE_AUTH_MODE='entra', FDE_RUN_LIVE='0', FDE_ENTERPRISE_ROLE='gateway',
            FDE_MANAGED_IDENTITY='1', FDE_TRACE_PUBLIC_TURNS='0', OTEL_SDK_DISABLED='true',
            OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT='false', FDE_IQ_SERVICE='srch-fde-'+suffix,
            FDE_ACCOUNT='ai-fdek-'+suffix, FDE_LIBRARY_ACCOUNT='stfdelib'+suffix, FDE_SCAN_TOPIC=topic,
            FDE_PILOT_LIVE='0', FDE_INSTALLATION_SUFFIX=suffix, FDE_ENTRA_TENANT_ID=config['tenantId'],
            FDE_INITIAL_ADMIN_ID=config['initialAdminId'], FDE_INITIAL_ADMIN_TYPE='User',
            FDE_ENTRA_API_ID=clients['api'], FDE_ENTRA_CLIENT_ID=clients['browser'],
            FDE_CONFIG_CLIENT_ID=clients['configuration'], FDE_IDENTITY_CLIENT_ID=clients['retrieval'],
            FDE_ORIGINALS_CONTAINER='originals', FDE_ANALYSIS_CONTAINER='analysis', FDE_SOURCE_CATALOG='FdeSources',
            FDE_INGESTION_QUEUE='ingestion', FDE_DEPLOYMENT='gpt-5.4-mini', FDE_ANALYSIS_DEPLOYMENT='gpt-5.4-mini',
            FDE_EMBEDDING_DEPLOYMENT='text-embedding-3-large', SCM_DO_BUILD_DURING_DEPLOYMENT='true',
            ENABLE_ORYX_BUILD='true', ORYX_DISABLE_COMPRESSION='true', WEBJOBS_STOPPED='1'
        )
        web = dict(
            linuxFxVersion='PYTHON|3.12', alwaysOn=True, healthCheckPath='/healthz', scmIpSecurityRestrictionsUseMain=False,
            appCommandLine='python -m uvicorn fde.azure_runtime:create_gateway --factory --host 0.0.0.0 --port 8000 --workers 1 --proxy-headers --no-access-log',
            minTlsVersion='1.2', scmMinTlsVersion='1.2', remoteDebuggingEnabled=False, httpLoggingEnabled=False,
            requestTracingEnabled=False, detailedErrorLoggingEnabled=False,
            appSettings=[dict(name=name, value=value) for name, value in environment.items()],
            ipSecurityRestrictionsDefaultAction='Deny', scmIpSecurityRestrictionsDefaultAction='Deny', ftpsState='Disabled'
        )
        props = dict(enabled=False, httpsOnly=True, serverFarmId=config['plan'], siteConfig=web, scmSiteAlsoStopped=True)
        managed = dict(type='UserAssigned', userAssignedIdentities={identities[key]:{} for key in ('configuration', 'retrieval')})
        destination = dict(resourceId=storage, queueName='scan-results', queueMessageTimeToLiveInSeconds=604800)
        delivery = dict(identity=dict(type='SystemAssigned'), destination=dict(endpointType='StorageQueue', properties=destination))
        route = dict(eventDeliverySchema='EventGridSchema', deliveryWithResourceIdentity=delivery,
                 retryPolicy=dict(maxDeliveryAttempts=30, eventTimeToLiveInMinutes=1440),
                     filter=dict(includedEventTypes=['Microsoft.Security.MalwareScanningResult']))
        scan = dict(inputSchema='EventGridSchema', disableLocalAuth=True, minimumTlsVersionAllowed='1.2', publicNetworkAccess='Enabled')
        sender = dict(type='SystemAssigned', principalId=principals['delivery'])
        observed = dict(id=topic, properties=dict(scan, provisioningState='Succeeded'), location=config['location'], identity=sender)
        receipts = dict(name='scan-results', id=queue)
        subscriptions = dict(value=[])
        transport = dict(changes=[dict(resourceId=topic, changeType='Create', after=dict(properties=scan,
                       location=config['location'], identity=dict(type='SystemAssigned'))),
                       dict(resourceId=queue, changeType='Create', after=dict(properties={}))])
        resources = {site:dict(properties=props, identity=managed, location=config['location']),
                     topic+'/eventSubscriptions/malware-results-'+suffix:dict(properties=route)}
        for name in ('ftp','scm'):
            resources[site+'/basicPublishingCredentialsPolicies/'+name] = dict(properties={'allow':False})
        grants = [
            (root+'/Microsoft.CognitiveServices/accounts/ai-fdek-'+suffix, '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd', principals['retrieval']),
            (storage+'/blobServices/default/containers/analysis', '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1', principals['retrieval']),
            (storage+'/tableServices/default/tables/FdeSources', '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3', principals['ingestion']),
            (queue, '8a0f0c08-91a1-4084-bc3d-661d67233fed', principals['ingestion']),
            (queue, 'c6a89b2d-59bc-44d0-9896-0f6e12d7b80a', principals['delivery'])
        ]
        for scope, role, principal in grants:
            target = scope+'/providers/Microsoft.Authorization/roleAssignments/'+str(uuid4())
            properties = dict(principalId=principal, principalType='ServicePrincipal',
                              roleDefinitionId=subscription+'/providers/Microsoft.Authorization/roleDefinitions/'+role)
            resources[target] = dict(properties=properties)
        changes = [dict(resourceId=name, changeType='Create', after=resource) for name, resource in resources.items()]
        preview = dict(status='Succeeded', properties=dict(changes=changes))

        def read(url, version, **options):
            for key, resource_id in identities.items():
                if url == ARM+resource_id:
                    return dict(properties=dict(principalId=principals[key], clientId=clients[key]))
            if url == ARM+root+'/Microsoft.Search/searchServices/srch-fde-'+suffix:
                return dict(identity=dict(principalId=principals['search']))
            if url == ARM+root+'/Microsoft.Authorization/roleAssignments':
                return dict(value=[])
            if url == ARM+topic:
                return observed
            if url == ARM+topic+'/eventSubscriptions':
                return subscriptions
            self.assertTrue(options['optional'])
            return {}

        def check():
            with patch.dict('os.environ', FDE_ENTRA_API_ID=clients['api'], FDE_ENTRA_CLIENT_ID=clients['browser'] or ''):
                return runtime_checks(read, root, config, suffix, preview, stage='workspace', receipts=receipts)

        def first():
            return runtime_checks(read, root, config, suffix, transport, stage='transport', receipts={})

        with patch.dict(observed, clear=True):
            initial = first()
            self.assertTrue(initial['preview_transport_only'])
            self.assertNotIn('preview_grants_verified', initial)
            queue_after = dict(apiVersion='2025-06-01', id=queue, name='scan-results', resourceGroup='Group',
                               type='Microsoft.Storage/storageAccounts/queueServices/queues')
            with patch.dict(transport['changes'][1], after=queue_after):
                self.assertTrue(first()['preview_transport_only'])
                with patch.dict(queue_after, properties={}, resourceGroup='group'):
                    self.assertTrue(first()['preview_transport_only'])
                for field in queue_after:
                    partial = dict(queue_after)
                    del partial[field]
                    for malformed in (partial, dict(partial, properties={})):
                        with patch.dict(transport['changes'][1], after=malformed), self.assertRaises(ValueError):
                            first()
                for change in (dict(properties=None), dict(properties=[]), dict(properties={'metadata':{}}),
                               dict(metadata={}), dict(name='ingestion'), dict(name='SCAN-RESULTS'), dict(resourceGroup='Other'),
                               dict(apiVersion='2024-01-01'), dict(type='Microsoft.Storage/storageAccounts'),
                               dict(id=storage), dict(resources=[])):
                    with patch.dict(queue_after, change), self.assertRaises(ValueError):
                        first()
            with self.assertRaises(ValueError):
                check()
            for obj, change in [(scan, dict(disableLocalAuth=False)), (scan, dict(minimumTlsVersionAllowed='1.0')),
                                (transport, dict(changes=transport['changes']+[changes[0]])),
                                (transport['changes'][0], dict(changeType='Modify'))]:
                with patch.dict(obj, change), self.assertRaises(ValueError):
                    first()
        with self.assertRaises(ValueError):
            first()

        checks = check()
        self.assertTrue(checks['preview_additions_only'] and checks['preview_grants_verified'])
        self.assertFalse(checks['delivery_sender'] or checks['gateway_running'] or checks['k02_grants'])
        with patch.dict(changes[-1], changeType='Unsupported', unsupportedReason='private'), \
                self.assertRaisesRegex(ValueError, 'Unsupported'):
            check()
        with patch.dict(props, siteConfig='*******'), self.assertRaisesRegex(ValueError, 'siteConfig'):
            check()
        with patch.dict(resources[site], identity='*******'), self.assertRaisesRegex(ValueError, 'web app identity'):
            check()
        with patch.dict(properties), self.assertRaisesRegex(ValueError, 'Unexpected role assignment'):
            del properties['principalType']
            check()
        for obj, change in [(props, dict(enabled=True)), (destination, dict(queueName='ingestion')),
                            (destination, dict(queueMessageTimeToLiveInSeconds=30)), (route, dict(retryPolicy=None)),
                            (route['filter'], dict(subjectBeginsWith='other')), (route, dict(expirationTimeUtc='2027-01-01T00:00:00Z')),
                            (route, dict(deadLetterWithResourceIdentity={'identity':{'type':'SystemAssigned'}})),
                            (sender, dict(principalId=principals['search'])),
                    (clients, dict(api=str(uuid4()))), (clients, dict(retrieval=clients['configuration'])),
                    (clients, dict(browser=None)), (config, dict(initialAdminId=str(uuid4()))),
                    (web, dict(healthCheckPath='/api/session')), (web, dict(scmIpSecurityRestrictionsUseMain=True)),
                    (web, dict(appCommandLine='other')), (observed['properties'], dict(inputSchema='CloudEventSchemaV1_0')),
                    (observed, dict(location='other')), (receipts, dict(id=storage)), (subscriptions, dict(nextLink='missing')),
                    (preview['properties'], dict(changes=changes+transport['changes'])),
                    (web, dict(appSettings=web['appSettings']+[dict(name='FDE_WORKSPACE_HOST', value='other.example')])),
                    (web, dict(appSettings=web['appSettings']+[dict(name='WEBSITE_HOSTNAME', value='other.example')])),
                    (web, dict(appSettings=web['appSettings']+[dict(name='WEBSITE_DEFAULT_HOSTNAME', value='other.example')])),
                    (web, dict(appSettings=web['appSettings']+[dict(name='UNEXPECTED', value='1')])),
                            (props['siteConfig'], dict(requestTracingEnabled=True)), (props['siteConfig'], dict(scmMinTlsVersion='1.0')),
                            (props['siteConfig']['appSettings'][2], dict(value='1')),
                            (props['siteConfig'], dict(appSettings='[reference(other)]')),
                            (properties, dict(principalId=str(uuid4()))), (properties, dict(principalType='User')),
                            (changes[-1], dict(resourceId=target.replace('scan-results','ingestion'))),
                            (changes[0], dict(resourceId=root+'/Microsoft.Web/sites/public-demo')),
                            (changes[0], dict(changeType='Modify')), (changes[1], dict(changeType='Delete')),
                            (changes[2], dict(changeType='Unsupported')), (preview, dict(status='Failed')),
                            (preview['properties'], dict(changes=changes[:-1]))]:
            with patch.dict(obj, change), self.assertRaises(ValueError):
                check()
        for unresolved in (None, '[reference(topic).principalId]', '00000000-0000-0000-0000-000000000000'):
            with patch.dict(sender, principalId=unresolved), self.assertRaisesRegex(ValueError, 'unresolved'):
                check()

        self.check_workspace_evidence(root, config, suffix, resources, grants, clients)

    def check_workspace_evidence(self, root, config, suffix, resources, grants, clients):
        from infra import knowledge_check, workspace_preview

        guard = workspace_preview.principal_guard(root, suffix, grants[0][2])
        site = root+'/Microsoft.Web/sites/fde-workspace-'+suffix
        declared = deepcopy(resources)
        app = declared[site]
        app.update(kind='app,linux')
        app['properties'].update(publicNetworkAccess='Enabled', clientAffinityEnabled=False)
        settings = app['properties']['siteConfig']['appSettings']
        references = {'FDE_IDENTITY_CLIENT_ID':'retrieval', 'FDE_CONFIG_CLIENT_ID':'configuration'}
        for setting in settings:
            if setting['name'] in references:
                identity = config['identities'][references[setting['name']]]
                setting['value'] = f"[reference('{identity}', '2024-11-30').clientId]"
        for target, resource in declared.items():
            parts = target.rsplit('/providers/', 1)[1].split('/')
            resource.update(id=target, name='/'.join(parts[2::2]), type='/'.join([parts[0], *parts[1::2]]))
            if resource['type'] == 'Microsoft.Authorization/roleAssignments':
                resource['properties']['principalType'] = guard
        observed = {target.lower():dict(deepcopy(resource), resourceGroup='Group', name=resource['name'].split('/')[-1])
                    for target, resource in declared.items()}
        for resource in observed.values():
            if resource['type'] == 'Microsoft.Authorization/roleAssignments':
                del resource['properties']['principalType']
        live = observed[site.lower()]
        live['properties']['siteConfig'] = live['identity'] = '*******'
        module = root+'/Microsoft.Resources/deployments/fde-runtime-access-'+suffix
        proof = dict(validatedResources=[dict(id=target) for target in [*declared, module]])

        def verify():
            targets, hidden = workspace_preview.compare(root, suffix, observed, list(declared.values()), proof)
            knowledge_check.preview_checks(targets, root, config, suffix, grants, clients, source_guard=guard)
            return hidden

        before = deepcopy(observed)
        self.assertEqual(verify(), dict(identity=1, siteConfig=1, principalType=5))
        self.assertEqual(observed, before)
        storage = root+'/Microsoft.Storage/storageAccounts/stfdelib'+suffix
        pilot = {key.lower():deepcopy(value) for key, value in declared.items()
                 if '/eventSubscriptions/' not in key and '/queues/scan-results/' not in key}
        pilot_web = pilot[site.lower()]['properties']['siteConfig']
        pilot_web['appSettings'] = [setting for setting in pilot_web['appSettings'] if setting['name'] != 'FDE_SCAN_TOPIC']
        pilot_web['appSettings'].extend([dict(name='FDE_FILE_SCAN_MODE', value='pilot'),
                                         dict(name='FDE_LIBRARY_RESOURCE_ID', value=storage)])
        pilot_observed = {key:value for key, value in observed.items() if key in pilot}
        pilot_proof = dict(validatedResources=[dict(id=target) for target in [*pilot, module]])
        pilot_source, hidden = workspace_preview.compare(root, suffix, pilot_observed, list(pilot.values()), pilot_proof,
                                                        scan_required=False)
        self.assertEqual(hidden, dict(identity=1, siteConfig=1, principalType=3))
        self.assertTrue(knowledge_check.preview_checks(pilot_source, root, config, suffix, grants[:3], clients,
                        source_guard=guard, scan_required=False)['preview_grants_verified'])
        with self.assertRaises(ValueError):
            knowledge_check.preview_checks(pilot_source, root, config, suffix, grants, clients, source_guard=guard)
        with patch.dict(pilot_web['appSettings'][-1], value=storage+'other'), self.assertRaises(ValueError):
            knowledge_check.preview_checks(pilot_source, root, config, suffix, grants[:3], clients,
                                           source_guard=guard, scan_required=False)
        with self.assertRaisesRegex(ValueError, 'siteConfig'):
            knowledge_check.preview_checks(observed, root, config, suffix, grants, clients)
        grant = next(item for item in declared.values() if item['type'] == 'Microsoft.Authorization/roleAssignments')
        with patch.dict(grant['properties'], principalType='User'), self.assertRaisesRegex(ValueError, 'role assignment'):
            verify()
        for item, change in [(proof, dict(validatedResources=proof['validatedResources'][:-1])),
                             (observed, {site.lower()+'/extra':live}), (live, dict(identity=None)),
                             (live['properties'], dict(siteConfig='unresolved')), (live['properties'], dict(httpsOnly=False)),
                             (observed[grant['id'].lower()]['properties'], dict(principalId=str(uuid4()))),
                             (observed[grant['id'].lower()]['properties'], dict(principalType='User')),
                             (app['properties']['siteConfig'], dict(ipSecurityRestrictionsDefaultAction='Allow')),
                             (next(entry for entry in settings if entry['name']=='FDE_CONFIG_CLIENT_ID'), dict(value=clients['api'])),
                             (next(entry for entry in settings if entry['name']=='FDE_RUN_LIVE'), dict(value='1'))]:
            with patch.dict(item, change), self.assertRaises(ValueError):
                verify()

        pins = dict(reader=grants[0][2], worker=grants[2][2], delivery=grants[4][2])
        failed = root+'/Microsoft.Resources/deployments/failed'
        route = root+f'/Microsoft.EventGrid/topics/fde-scans-{suffix}/eventSubscriptions/malware-results-{suffix}'
        inputs = dict(config=config, apiId=clients['api'], browserId=clients['browser'], identityBindings=pins)
        parent = dict(mode='Incremental', provisioningState='Failed', templateHash='123',
                      parameters={key:dict(value=value) for key, value in inputs.items()})
        child = dict(mode='Incremental', provisioningState='Succeeded', outputResources=[],
                     parameters={key:dict(value=value) for key, value in dict(pins, suffix=suffix).items()})
        error = dict(code='Managed Identity Authorization Error')
        completed = dict(provisioningOperation='Create', provisioningState='Succeeded', targetResource=dict(id=module))
        failure = dict(provisioningOperation='Create', provisioningState='Failed', targetResource=dict(id=route),
                       statusCode='Conflict', statusMessage=dict(error=error))
        operations = dict(value=[dict(properties=completed), dict(properties=failure)])
        records = {failed:dict(id=failed, properties=parent), failed+'/operations':operations,
                   module:dict(id=module, properties=child)}
        remaining = {}
        for target, resource in resources.items():
            if '/roleAssignments/' in target:
                child['outputResources'].append(dict(id=target))
                records[target] = dict(id=target, properties=dict(resource['properties'], scope=target.split('/providers/Microsoft.Authorization/')[0]))
            else:
                remaining[target.lower()] = observed[target.lower()]
        source = [resource for target, resource in declared.items() if target.lower() in remaining]
        recovery = dict(validatedResources=[dict(id=target) for target in remaining])

        def resume(defer=False):
            name, existing = workspace_preview.completed_access(lambda target, version: records[target], root, suffix,
                                                               config, clients, pins, ('failed', '123'))
            self.assertEqual(name, module.split('/')[-1])
            targets, hidden = workspace_preview.compare(root, suffix, remaining, source, recovery, recovery=True,
                                                       defer_delivery=defer)
            knowledge_check.preview_checks(targets, root, config, suffix, grants, clients, source_guard=guard,
                                           live_grants=existing, defer_delivery=defer)
            return hidden

        self.assertEqual(resume(), dict(identity=1, siteConfig=1))
        with self.assertRaises(ValueError):
            workspace_preview.compare(root, suffix, remaining, source, recovery)
        role = records[grant['id']]['properties']
        for item, change in [(parent, dict(templateHash='456')), (parent, dict(parameters={})),
                             (operations, dict(nextLink='more')), (operations, dict(value=operations['value'][:1])),
                             (failure, dict(targetResource=dict(id=site))), (error, dict(code='RequestDisallowedByPolicy')),
                             (child, dict(provisioningState='Failed')), (child, dict(outputResources=child['outputResources'][:-1])),
                             (role, dict(condition='restricted')), (role, dict(principalId=str(uuid4()))), (role, dict(scope=root)),
                             (role, dict(principalType='User')), (remaining, {grant['id'].lower():grant}),
                             (recovery, dict(validatedResources=proof['validatedResources'])), (live['properties'], dict(enabled=True))]:
            with patch.dict(item, change), self.assertRaises(ValueError):
                resume()
        with self.assertRaises(ValueError):
            resume(defer=True)
        del remaining[route.lower()]
        source = [resource for resource in source if resource['id'].lower() in remaining]
        recovery = dict(validatedResources=[dict(id=target) for target in remaining])
        self.assertEqual(resume(defer=True), dict(identity=1, siteConfig=1))
        with self.assertRaises(ValueError):
            resume()
        with self.assertRaises(ValueError):
            knowledge_check.preview_checks(remaining, root, config, suffix, grants, clients, defer_delivery=True)
        with patch.dict(role, principalId=str(uuid4())), self.assertRaises(ValueError):
            resume(defer=True)
        with patch.dict(app['properties']['siteConfig'], ipSecurityRestrictionsDefaultAction='Allow'), self.assertRaises(ValueError):
            resume(defer=True)

    def test_host_review_requires_exact_factory_and_closed_worker_without_reading_secrets(self):
        from infra.knowledge_check import ARM, STARTUP, host_review

        site = ARM+f'/subscriptions/{uuid4()}/resourceGroups/example/providers/Microsoft.Web/sites/test'
        config = dict(linuxFxVersion='PYTHON|3.12', alwaysOn=True, appCommandLine=STARTUP['worker'],
                      ftpsState='Disabled', minTlsVersion='1.2', scmMinTlsVersion='1.3', healthCheckPath='/healthz',
                      ipSecurityRestrictionsDefaultAction='Deny', ipSecurityRestrictions=[dict(action='Deny')],
                      scmIpSecurityRestrictionsDefaultAction='Deny', scmIpSecurityRestrictions=[], scmIpSecurityRestrictionsUseMain=False,
                      httpLoggingEnabled=False, detailedErrorLoggingEnabled=False, requestTracingEnabled=False, remoteDebuggingEnabled=False)
        policies = {'ftp':dict(allow=False), 'scm':dict(allow=False)}

        def read(url, version, **kwargs):
            self.assertEqual(version, '2024-11-01')
            if url == site+'/config/web':
                return dict(properties=config)
            self.assertIn(url, [site+'/basicPublishingCredentialsPolicies/'+name for name in policies])
            return dict(properties=policies[url.rsplit('/', 1)[-1]])

        self.assertFalse(host_review(read, site, 'worker')['missing'])
        for obj, change, reason in [(config, dict(alwaysOn=False), 'always_on'),
                                    (config, dict(appCommandLine='unexpected-private-value'), 'startup'),
                                    (config, dict(scmIpSecurityRestrictionsUseMain=True), 'scm_closed'),
                                    (config, dict(ipSecurityRestrictions=[dict(action='Allow')]), 'inbound_closed'),
                                    (config, dict(scmIpSecurityRestrictions=[dict(action='Allow')]), 'scm_closed'),
                                    (config, dict(requestTracingEnabled=True), 'logging_off'),
                                    (config, dict(scmMinTlsVersion='1.0'), 'tls'), (policies['ftp'], dict(allow=True), 'ftp_basic_auth_off')]:
            with patch.dict(obj, change):
                report = host_review(read, site, 'worker')
                self.assertEqual(report['missing'], [reason])
                self.assertNotIn('unexpected-private-value', str(report))
        with patch.dict(config, appCommandLine=STARTUP['gateway'], ipSecurityRestrictions=[dict(action='Allow')]):
            self.assertFalse(host_review(read, site, 'gateway')['missing'])
            with patch.dict(config, healthCheckPath='/other'):
                self.assertEqual(host_review(read, site, 'gateway')['missing'], ['health_check'])
            properties = dict(enabled=True, scmSiteAlsoStopped=True)
            self.assertFalse(host_review(read, site, 'gateway', site=properties)['missing'])
            properties['enabled'] = False
            self.assertEqual(host_review(read, site, 'gateway', site=properties)['missing'], ['inbound_closed'])
            with patch.dict(config, ipSecurityRestrictions=[]):
                self.assertFalse(host_review(read, site, 'gateway', site=properties)['missing'])
                for value in (False, None, 'true'):
                    properties['scmSiteAlsoStopped'] = value
                    self.assertEqual(host_review(read, site, 'gateway', site=properties)['missing'], ['scm_stops_with_site'])

    def test_runtime_inventory_requires_exact_delivery_and_grant_scopes(self):
        from infra.knowledge_check import ARM, runtime_checks

        root = f'/subscriptions/{uuid4()}/resourceGroups/example/providers'
        suffix = 'abcdefgh12345'
        prefix = root+'/Microsoft.ManagedIdentity/userAssignedIdentities/id-fde-'
        identities = {key:prefix+label+'-'+suffix for key, label in [('configuration','config'),('ingestion','ingest'),('retrieval','read')]}
        config = dict(identities=identities, location='swedencentral', plan=root+'/Microsoft.Web/serverfarms/asp-fdek-'+suffix)
        plan = dict(id=config['plan'], location='Sweden Central', kind='linux', sku=dict(name='B1', tier='Basic'),
                properties=dict(reserved=True, provisioningState='Succeeded', status='Ready'))
        principals = {name:str(uuid4()) for name in [*identities.values(), 'search', 'delivery']}
        storage = root+'/Microsoft.Storage/storageAccounts/stfdelib'+suffix
        role = dict(principalId=principals['delivery'], principalType='ServicePrincipal',
                    roleDefinitionId='c6a89b2d-59bc-44d0-9896-0f6e12d7b80a', scope=storage+'/queueServices/default/queues/scan-results')
        topic = root+'/Microsoft.EventGrid/topics/fde-scans-'+suffix
        definitions = root.split('/resourceGroups/')[0]+'/providers/Microsoft.Authorization/roleDefinitions/'
        publisher = str(uuid4())
        grant = dict(principalId=publisher, principalType='ServicePrincipal', scope=topic,
                 roleDefinitionId=definitions+'d5a91429-5739-47e2-a06b-3470a27159e7')
        senders = dict(value=[dict(properties=grant)])
        writers = dict(value=[dict(properties=dict(role, roleDefinitionId=definitions+role['roleDefinitionId']))])
        custom_id = str(uuid4())
        custom = dict(dataActions=['Microsoft.EventGrid/*'], notDataActions=[])
        inherited = dict(properties=dict(grant, principalId=str(uuid4()), roleDefinitionId=definitions+custom_id,
                         scope=root.removesuffix('/providers')))
        target = dict(resourceId=storage, queueName='scan-results', queueMessageTimeToLiveInSeconds=604800)
        delivery = dict(identity={'type':'SystemAssigned'}, destination=dict(endpointType='StorageQueue', properties=target))
        subscription = dict(provisioningState='Succeeded', eventDeliverySchema='EventGridSchema', deliveryWithResourceIdentity=delivery,
                    topic=topic, retryPolicy=dict(maxDeliveryAttempts=30, eventTimeToLiveInMinutes=1440),
                    filter=dict(includedEventTypes=['Microsoft.Security.MalwareScanningResult'], subjectBeginsWith='',
                        subjectEndsWith='', isSubjectCaseSensitive=False, advancedFilters=[]))
        subscribed = dict(id=topic+'/eventSubscriptions/malware-results-'+suffix, properties=subscription)

        def read(url, version, **options):
            if url == ARM+definitions.lower()+custom_id:
                return dict(name=custom_id, properties=dict(permissions=[custom]))
            self.assertTrue(url.startswith(ARM+root+'/'))
            self.assertNotIn('appsettings', url.lower())
            if url == ARM+config['plan']:
                return plan
            if url.removeprefix(ARM) in identities.values():
                return dict(properties=dict(principalId=principals[url.removeprefix(ARM)]))
            if '/Microsoft.Search/' in url:
                return dict(identity=dict(principalId=principals['search']))
            if url.endswith('/roleAssignments'):
                if options['query']['$filter'] == 'atScope()':
                    scope = url.removeprefix(ARM).removesuffix('/providers/Microsoft.Authorization/roleAssignments')
                    self.assertIn(scope, (topic, role['scope']))
                    return senders if scope == topic else writers
                self.assertIn('principalId eq', options['query']['$filter'])
                return dict(value=[dict(properties=role)])
            if url.endswith('/eventSubscriptions'):
                return dict(value=[subscribed])
            if '/Microsoft.EventGrid/' in url:
                return dict(id=topic, location=config['location'], identity=dict(type='SystemAssigned', principalId=principals['delivery']),
                            properties=dict(inputSchema='EventGridSchema', disableLocalAuth=True, publicNetworkAccess='Enabled',
                                            minimumTlsVersionAllowed='1.2', provisioningState='Succeeded'))
            self.assertTrue(options['optional'])
            return {}

        with patch.dict('os.environ', FDE_DEFENDER_PUBLISHER_ID=''):
            checks = runtime_checks(read, root, config, suffix)
        self.assertTrue(checks['linux_b1_plan'])
        for change in (dict(sku=dict(name='F1', tier='Free')), dict(kind='windows'), dict(id=config['plan']+'-other'),
                       dict(location='eastus'), dict(properties={}), dict(sku={})):
            with patch.dict(plan, change):
                self.assertFalse(runtime_checks(read, root, config, suffix)['linux_b1_plan'])
        self.assertTrue(checks['dedicated_topic'] and checks['delivery_sender'] and checks['queue_delivery'])
        self.assertTrue(checks['scan_queue_writers'])
        self.assertFalse(checks['scan_publisher'])
        def pilot_read(url, version, **options):
            self.assertNotIn('EventGrid', url)
            self.assertNotIn('scan-results', url)
            return read(url, version, **options)

        pilot = runtime_checks(pilot_read, root, config, suffix, scan_required=False)
        self.assertEqual(set(checks)-set(pilot), {'worker_scan_results', 'dedicated_topic', 'queue_delivery',
                                                  'delivery_sender', 'scan_queue_writers', 'scan_publisher'})
        self.assertFalse(pilot['k02_grants'] or pilot['gateway_running'] or pilot['worker_running'])
        self.assertFalse(checks['k02_grants'] or checks['worker_running'] or checks['gateway_running'])
        sender = writers['value'][0]['properties']
        for change in (dict(scope=storage), dict(scope=storage, conditionVersion='2.0', condition='restricted'),
                       dict(delegatedManagedIdentityResourceId=topic)):
            with patch.dict(sender, change):
                self.assertFalse(runtime_checks(read, root, config, suffix)['scan_queue_writers'])
        with patch.dict(writers, value=writers['value']*2):
            self.assertFalse(runtime_checks(read, root, config, suffix)['scan_queue_writers'])
        for obj, change in [(subscribed, dict(id=topic+'/eventSubscriptions/other')), (subscription, dict(topic=topic+'-other')),
                    (subscription, dict(destination={'endpointType':'WebHook'})), (subscription, dict(deadLetterDestination=delivery)),
                    (subscription['filter'], dict(advancedFilters=[{'key':'data.scanResultType'}])),
                    (subscription['filter'], dict(subjectEndsWith='.pdf')),
                    (subscription['retryPolicy'], dict(maxDeliveryAttempts=1)),
                    (subscription['retryPolicy'], dict(eventTimeToLiveInMinutes=15)),
                    (target, dict(queueMessageTimeToLiveInSeconds=-1)), (target, dict(resourceId=storage+'-other'))]:
            with patch.dict(obj, change):
                self.assertFalse(runtime_checks(read, root, config, suffix)['queue_delivery'])
        with patch.dict('os.environ', FDE_DEFENDER_PUBLISHER_ID=publisher):
            self.assertTrue(runtime_checks(read, root, config, suffix)['scan_publisher'])
            for obj, change in [(grant, dict(scope=storage)), (grant, dict(principalId=principals['delivery'])),
                                (grant, dict(principalType='User')), (senders, dict(nextLink='additional page')),
                                (senders, dict(value=[*senders['value'], inherited]))]:
                with patch.dict(obj, change):
                    self.assertFalse(runtime_checks(read, root, config, suffix)['scan_publisher'])
            with patch.dict(writers, value=[*writers['value'], inherited]), patch.dict(custom, dataActions=['*']):
                self.assertFalse(runtime_checks(read, root, config, suffix)['scan_queue_writers'])
        with patch.dict(target, queueName='ingestion'), patch.dict(role, scope=storage):
            checks = runtime_checks(read, root, config, suffix)
            self.assertFalse(checks['queue_delivery'] or checks['delivery_sender'])

    def test_service_review_preserves_other_aliases_and_existing_protections(self):
        from infra.knowledge_check import ALIASES, DOCUMENT_SEARCH, IMAGE_SEARCH, MODELS, service_review

        checks = {key:True for key in (DOCUMENT_SEARCH, IMAGE_SEARCH, 'scan_queue', 'dedicated_topic', 'queue_delivery',
                                       'delivery_sender', 'scan_publisher', 'scan_queue_writers')}
        endpoint = 'https://example.services.ai.azure.com/contentunderstanding'
        topic = '/providers/Microsoft.EventGrid/topics/fde-scans-example'
        defaults = {'unrelated':'keep', ALIASES['embedding']:MODELS['embedding']}
        upload = dict(isEnabled=False)
        scanner = dict(onUpload=upload, automatedResponse='BlobSoftDelete')
        defender = dict(isEnabled=False, sensitiveDataDiscovery=dict(isEnabled=True), malwareScanning=scanner)

        def review(cap=2):
            return service_review(checks, endpoint, defaults, defender, topic, cap)

        report = review()
        self.assertEqual(report['analyzer']['body'], dict(modelDeployments={ALIASES['completion']:MODELS['completion']}))
        self.assertEqual(report['analyzer']['method'], 'PATCH')
        self.assertNotIn('unrelated', str(report))
        self.assertNotIn('sensitiveDataDiscovery', report['scanning']['account_changes'])
        self.assertEqual(report['scanning']['account_changes']['malwareScanning.onUpload.capGBPerMonth'], 2)
        self.assertEqual(review(None)['scanning']['blockers'], ['monthly_cap_required'])
        with patch.dict(defender, isEnabled=True, overrideSubscriptionLevelSettings=False), \
                patch.dict(upload, isEnabled=True, capGBPerMonth=5000):
            inherited = review(None)['scanning']
            self.assertEqual(inherited['observed'], dict(policy='subscription', reported_cap_gb=5000,
                                                         filters_reported=False, destination='not_reported'))
            self.assertEqual(inherited['blockers'], ['monthly_cap_required'])
            self.assertNotIn('account_changes', inherited)
            self.assertEqual(review(2)['scanning']['blockers'], ['different_active_cap'])
            with patch.dict(upload, capGBPerMonth=True):
                self.assertIsNone(review(1)['scanning']['observed']['reported_cap_gb'])
                self.assertEqual(review(1)['scanning']['blockers'], ['different_active_cap'])
            with patch.dict(scanner, scanResultsEventGridTopicResourceId='private-other-target'), \
                    patch.dict(upload, filters={'excludeBlobsWithPrefix':['private-other-prefix']}):
                blocked = review(None)['scanning']
                self.assertEqual(blocked['observed']['destination'], 'other')
                self.assertTrue(blocked['observed']['filters_reported'])
                self.assertNotIn('private-other', str(blocked))
        for invalid in (-1, 0, 10001, True):
            with self.assertRaises(ValueError):
                review(invalid)
        for obj, change in [(scanner, dict(scanResultsEventGridTopicResourceId='other')), (upload, dict(filters={'excludeBlobsLargerThan':1})),
                            (checks, dict(scan_publisher=False)), (checks, dict(scan_queue_writers=False)),
                            (defender, dict(sensitiveDataDiscovery={})), (upload, dict(isEnabled=True, capGBPerMonth=4))]:
            with patch.dict(obj, change):
                self.assertEqual(review()['scanning']['status'], 'blocked')
                self.assertNotIn('account_changes', review()['scanning'])
        with patch.dict(defaults, {ALIASES['embedding']:'different'}):
            self.assertNotIn('body', review()['analyzer'])
        with patch.dict(checks, {IMAGE_SEARCH:False}):
            self.assertNotIn('body', review()['analyzer'])
        defaults[ALIASES['completion']] = MODELS['completion']
        defender.update(isEnabled=True, overrideSubscriptionLevelSettings=True)
        scanner['scanResultsEventGridTopicResourceId'] = topic
        upload.update(isEnabled=True, capGBPerMonth=2)
        self.assertEqual(review()['scanning']['status'], 'unchanged')
        self.assertEqual(review()['scanning']['observed']['policy'], 'account')
        self.assertEqual(review()['scanning']['observed']['destination'], 'expected')
        self.assertEqual(review()['analyzer']['status'], 'unchanged')

    def test_transport_inventory_only_reads_the_bound_k02_resources(self):
        import httpx
        from infra import knowledge_check

        subscription, suffix = str(uuid4()), 'abcdefgh12345'
        root = f'/subscriptions/{subscription}/resourceGroups/example/providers'
        storage = root+'/Microsoft.Storage/storageAccounts/stfdelib'+suffix
        ingestion = storage+'/queueServices/default/queues/ingestion'
        queue = storage+'/queueServices/default/queues/scan-results'
        topic = root+'/Microsoft.EventGrid/topics/fde-scans-'+suffix
        deployment = root+'/Microsoft.Resources/deployments/k02'
        library = dict(account='stfdelib'+suffix, originals='originals', analysis='analysis', catalog='FdeSources', queue='ingestion')
        config = dict(enableKnowledge=True, worker='fde-ingest-'+suffix, search='srch-fde-'+suffix, location='swedencentral',
                      plan=root+'/Microsoft.Web/serverfarms/asp-fdek-'+suffix, account='ai-fdek-'+suffix,
                      library=library, planner='gpt-5.4-mini', embedding='text-embedding-3-large')
        properties = dict(provisioningState='Succeeded', supportsHttpsTrafficOnly=True, minimumTlsVersion='TLS1_2',
                          allowSharedKeyAccess=False, defaultToOAuthAuthentication=True, allowBlobPublicAccess=False,
                          allowCrossTenantReplication=False)
        account = dict(id=storage, kind='StorageV2', location='swedencentral', sku=dict(name='Standard_LRS'),
                       properties=properties, tags={'application':'azure-fde-enterprise'})
        original = dict(name='ingestion', id=ingestion)
        responses = {deployment:(200, dict(properties=dict(provisioningState='Succeeded', outputs=dict(config=dict(value=config))))),
                     storage:(200, account), ingestion:(200, original), queue:(404, dict(error=dict(code='QueueNotFound'))),
                     topic:(404, dict(error=dict(code='ResourceNotFound')))}
        requests = []

        def read(request):
            self.assertEqual((request.method, request.url.host), ('GET', 'management.azure.com'))
            self.assertFalse(request.content)
            self.assertEqual(request.headers['Authorization'], 'Bearer operator')
            requests.append(request.url.path)
            code, metadata = responses[request.url.path]
            return httpx.Response(code, json=metadata)

        def token(scope):
            self.assertEqual(scope, 'https://management.azure.com/.default')
            return SimpleNamespace(token='operator')

        with httpx.Client(transport=httpx.MockTransport(read)) as client:
            def check(*, inventory=True, **options):
                requests.clear()
                return knowledge_check.inspect(subscription, 'example', 'k02', credential=SimpleNamespace(get_token=token),
                                               client=client, transport_inventory=inventory, **options)

            report = check()
            self.assertEqual(requests, list(responses))
            self.assertEqual(report['mode'], 'transport-inventory')
            self.assertFalse(report['blockers'] or report['deployed'] or report['previewed'] or report['arm_validated'])
            self.assertNotIn(subscription, str(report))
            self.assertNotIn(suffix, str(report))
            for obj, change, blocker in [(account, dict(location='elsewhere'), 'storage_bound'),
                                         (account, dict(tags={}), 'storage_bound'), (properties, dict(allowSharedKeyAccess=True), 'storage_keyless'),
                                         (properties, dict(minimumTlsVersion='TLS1_0'), 'storage_https'),
                                         (properties, dict(allowBlobPublicAccess=True), 'storage_public_blobs_off'),
                                         (original, dict(id=queue), 'ingestion_queue'), (responses, {queue:(200, dict(id=queue))}, 'scan_queue_absent'),
                                         (responses, {topic:(200, dict(id=topic))}, 'scan_topic_absent')]:
                with patch.dict(obj, change):
                    self.assertEqual(check()['blockers'], [blocker])
            for invalid in [(404, {}), (404, dict(error=dict(code='ParentResourceNotFound'))), (200, {}), (403, {}), (429, {})]:
                with patch.dict(responses, {queue:invalid}), self.assertRaises(ValueError):
                    check()
                self.assertNotIn(topic, requests)
            with patch.dict(library, queue='other'), self.assertRaises(ValueError):
                check()
            self.assertEqual(requests, [deployment])
            with self.assertRaises(ValueError):
                check(runtime=True)
            self.assertFalse(requests)

            retention = dict(enabled=True, days=7)
            protections = {'/blobServices/default':dict(deleteRetentionPolicy=retention, containerDeleteRetentionPolicy=retention,
                                                        isVersioningEnabled=False),
                           '/blobServices/default/containers/originals':dict(publicAccess='None'),
                           '/blobServices/default/containers/analysis':dict(publicAccess='None'),
                           '/tableServices/default/tables/FdeSources':{}}
            for path, settings in protections.items():
                metadata = dict(id=storage+path, name=path.rsplit('/', 1)[-1], properties=settings)
                responses[storage+path] = (200, metadata)
            planned_queue = dict(id=queue, name='scan-results', resourceGroup='example', apiVersion='2025-06-01',
                                 type='Microsoft.Storage/storageAccounts/queueServices/queues')
            planned_topic = dict(location=config['location'], identity=dict(type='SystemAssigned'),
                                 properties=dict(disableLocalAuth=True, inputSchema='EventGridSchema',
                                                 minimumTlsVersionAllowed='1.2', publicNetworkAccess='Enabled'))
            preview = dict(changes=[dict(resourceId=queue, changeType='Create', after=planned_queue),
                                    dict(resourceId=topic, changeType='Create', after=planned_topic)])
            report = check(inventory=False, stage='transport', preview=preview)
            self.assertCountEqual(requests, list(responses))
            self.assertEqual(report['mode'], 'transport-preview')
            self.assertTrue(report['checks']['preview_transport_only'])
            self.assertFalse(report['blockers'] or report['deployed'] or report['arm_validated'] or report['runtime_checked'])
            self.assertNotIn(subscription, str(report))
            self.assertNotIn(suffix, str(report))
            ignored = [dict(resourceId=root+'/Microsoft.Web/sites/example-'+str(index), changeType='Ignore') for index in range(21)]
            payload = dict(status='Succeeded', properties=dict(changes=ignored+preview['changes']))
            args = ['infra.knowledge_check', '--subscription', subscription, '--resource-group', 'example',
                    '--deployment', 'k02', '--stage', 'transport', '--what-if', '-']
            requests.clear()
            with patch('sys.argv', args), patch('sys.stdin', io.TextIOWrapper(io.BytesIO(json.dumps(payload).encode()))), \
                    patch('sys.stdout', new_callable=io.StringIO) as output, patch.object(knowledge_check, 'AzureCliCredential') as credential, \
                    patch.object(knowledge_check.httpx, 'Client') as transport:
                credential.return_value.__enter__.return_value = SimpleNamespace(get_token=token)
                transport.return_value.__enter__.return_value = client
                self.assertEqual(knowledge_check.main(), 0)
            self.assertCountEqual(requests, list(responses))
            self.assertEqual(json.loads(output.getvalue())['changes'], dict(Create=2, Modify=0, Delete=0, Ignore=21, NoChange=0))
            for hidden in (subscription, suffix, 'example-', 'Bearer operator'):
                self.assertNotIn(hidden, output.getvalue())
            for obj, change in [(retention, dict(days=1)), (planned_queue, dict(properties=None)),
                                (planned_topic['properties'], dict(disableLocalAuth=False)),
                                (responses, {queue:(200, dict(id=queue))}), (responses, {topic:(200, dict(id=topic))})]:
                with patch.dict(obj, change), self.assertRaises(ValueError):
                    check(inventory=False, stage='transport', preview=preview)

    def test_library_protections_check_retention_and_only_management_resources(self):
        from infra.knowledge_check import ARM, library_protections

        storage = f'/subscriptions/{uuid4()}/resourceGroups/example/providers/Microsoft.Storage/storageAccounts/example'
        retention = dict(enabled=True, days=7, allowPermanentDelete=False)
        containers = dict(enabled=True, days=7)
        service = dict(deleteRetentionPolicy=retention, containerDeleteRetentionPolicy=containers, isVersioningEnabled=False)
        originals, analysis = dict(publicAccess='None'), dict(publicAccess='None')
        routes = {'/blobServices/default':service, '/blobServices/default/containers/originals':originals,
                  '/blobServices/default/containers/analysis':analysis, '/tableServices/default/tables/FdeSources':{}}
        seen = []

        def read(url, version):
            self.assertEqual(version, '2025-06-01')
            self.assertTrue(url.startswith(ARM+storage+'/'))
            path = url.removeprefix(ARM+storage)
            seen.append(path)
            return dict(id=storage+path, name=path.rsplit('/', 1)[-1], properties=routes[path])

        checks = library_protections(read, storage)
        self.assertTrue(all(checks.values()))
        self.assertEqual(seen, list(routes))
        self.assertEqual(len(checks), 6)
        for item, change, blocker in [(service, dict(isVersioningEnabled=True), 'versioning_off'),
                                      (retention, dict(days=1), 'blob_retention'),
                                      (retention, dict(allowPermanentDelete=True), 'blob_retention'),
                                      (containers, dict(enabled=False), 'container_retention'),
                                      (originals, dict(publicAccess='Blob'), 'originals_private'),
                                      (analysis, dict(publicAccess='Container'), 'analysis_private')]:
            with patch.dict(item, change):
                actual = library_protections(read, storage)
                self.assertEqual([key for key, passed in actual.items() if not passed], [blocker])
        with self.assertRaises(ValueError):
            library_protections(lambda url, version:dict(read(url, version), id=storage+'/other'), storage)

    def test_knowledge_check_reads_only_bound_metadata(self):
        import httpx
        from infra import knowledge_check

        subscription, suffix = str(uuid4()), 'abcdefgh12345'
        root = f'/subscriptions/{subscription}/resourceGroups/example/providers'
        config = dict(enableKnowledge=True, worker='fde-ingest-'+suffix, search='srch-fde-'+suffix,
                      plan=root+'/Microsoft.Web/serverfarms/asp-fdek-'+suffix, account='ai-fdek-'+suffix,
                      library=dict(account='stfdelib'+suffix), planner='gpt-5.4-mini', embedding='text-embedding-3-large')
        settings = dict(isEnabled=False, malwareScanning={'onUpload': {'isEnabled': False}})
        defaults = {}
        requests = []
        stats = dict(counters=dict(documentCount=dict(usage=0), indexesCount=dict(usage=0, quota=15),
                 knowledgeSourcesCount=dict(usage=0, quota=30), knowledgeBasesCount=dict(usage=0, quota=10),
                 storageSize=dict(usage=0, quota=100000), vectorIndexSize=dict(usage=0, quota=20000)),
                 unexpected='not-for-output')

        def read(request):
            self.assertEqual(request.method, 'GET')
            requests.append(request.url.path)
            if request.url.host == f'srch-fde-{suffix}.search.windows.net':
                self.assertEqual(request.url.path, '/servicestats')
                self.assertEqual(dict(request.url.params), {'api-version':'2026-10-01'})
                self.assertEqual(request.headers['authorization'], 'Bearer search')
                self.assertTrue(request.headers['x-ms-client-request-id'])
                self.assertFalse(request.content)
                return httpx.Response(200, json=stats)
            if request.url.host == 'management.azure.com':
                self.assertEqual(request.headers['authorization'], 'Bearer management')
                if request.url.path.endswith('/deployments/k02'):
                    return httpx.Response(200, json={'properties':dict(provisioningState='Succeeded', outputs={'config':{'value':config}})})
                if request.url.path.endswith('/current'):
                    return httpx.Response(200, json={'properties':settings})
                self.assertTrue(request.url.path.endswith('/queues/scan-results'))
                if not defaults:
                    return httpx.Response(404, json=dict(error=dict(code='QueueNotFound')))
                return httpx.Response(200, json={'name':'scan-results','id':request.url.path})
            self.assertEqual(request.url.host, f'ai-fdek-{suffix}.services.ai.azure.com')
            self.assertEqual(request.headers['authorization'], 'Bearer cognitive')
            if request.url.path.endswith('/defaults'):
                if not defaults:
                    return httpx.Response(400, json={'error':{'innererror':{'code':'DefaultsNotSet'}}})
                return httpx.Response(200, json={'modelDeployments': defaults})
            name = request.url.path.rsplit('/', 1)[-1]
            models = knowledge_check.ALIASES.copy()
            if name == 'prebuilt-imageSearch':
                del models['embedding']
            return httpx.Response(200, json=dict(analyzerId=name, status='ready', models=models,
                                  supportedModels={key:[knowledge_check.MODELS[key]] for key in models}))

        def token(scope):
            if scope == 'https://search.azure.com/.default':
                return SimpleNamespace(token='search')
            return SimpleNamespace(token='management' if scope == 'https://management.azure.com/.default' else 'cognitive')

        with httpx.Client(transport=httpx.MockTransport(read)) as client:
            def check(**options):
                return knowledge_check.inspect(subscription, 'example', 'k02', credential=SimpleNamespace(get_token=token),
                                               client=client, **options)
            report = check()
            self.assertCountEqual(report['blockers'], ['defender', 'on_upload', 'scan_topic', 'scan_queue',
                                                        'completion_default', 'embedding_default'])
            requests.clear()
            with patch.object(knowledge_check, 'transport_baseline', return_value=dict(storage_keyless=True)), \
                    patch.object(knowledge_check, 'library_protections', return_value=dict(originals_private=False)), \
                    patch.object(knowledge_check, 'runtime_checks', return_value=dict(worker_running=False)) as runtime:
                pilot = check(runtime=True, file_scan_mode='pilot')
                self.assertFalse(runtime.call_args.kwargs['scan_required'])
                self.assertEqual(pilot['service_review']['scanning'], dict(status='deferred'))
                self.assertCountEqual(pilot['blockers'], ['originals_private', 'worker_running', 'completion_default', 'embedding_default'])
                self.assertFalse(any('defenderForStorageSettings' in item or 'scan-results' in item for item in requests))
                for invalid in (dict(scan_cap=20), dict(transport_inventory=True), dict(stage='transport'), dict(resume=['a','1'])):
                    with self.assertRaises(ValueError):
                        check(file_scan_mode='pilot', **invalid)
            settings.update(isEnabled=True, malwareScanning={'onUpload':{'isEnabled':True},
                            'scanResultsEventGridTopicResourceId':root+'/Microsoft.EventGrid/topics/fde-scans-'+suffix})
            defaults.update({value:knowledge_check.MODELS[key] for key, value in knowledge_check.ALIASES.items()})
            self.assertFalse(check()['blockers'])
            with patch.object(knowledge_check, 'transport_baseline', return_value=dict(storage_keyless=True)), \
                    patch.object(knowledge_check, 'library_protections', return_value=dict(originals_private=False)), \
                    patch.object(knowledge_check, 'runtime_checks', return_value={}) as runtime:
                self.assertIn('originals_private', check(runtime=True)['blockers'])
                runtime.reset_mock()
                for stage in ('transport', 'workspace'):
                    with self.assertRaisesRegex(ValueError, 'storage'):
                        check(runtime=True, preview=dict(changes=[]), stage=stage)
                runtime.assert_not_called()
            self.assertNotIn('/servicestats', requests)
            capacity = check(search_capacity=True)
            self.assertTrue(capacity['checks']['search_capacity'])
            self.assertEqual(capacity['search']['counters']['documentCount'], dict(usage=0, quota=None))
            self.assertNotIn('not-for-output', str(capacity))
            with patch.dict(stats['counters']['knowledgeBasesCount'], usage=10):
                capacity = check(search_capacity=True)
                self.assertEqual(capacity['blockers'], ['search_capacity'])
                self.assertEqual(capacity['search']['exhausted'], ['knowledgeBasesCount'])
            with patch.dict(stats['counters']['vectorIndexSize'], quota=None):
                self.assertEqual(check(search_capacity=True)['search']['status'], 'unknown')
            for record, change in [(stats['counters']['documentCount'], dict(usage=False)),
                                   (stats['counters']['indexesCount'], dict(quota=-1)), (stats, {'@odata.nextLink':'other'})]:
                with patch.dict(record, change), self.assertRaises(knowledge_check.IngestionError):
                    check(search_capacity=True)
            requests.clear()
            with patch.dict(config, account='different'), self.assertRaises(ValueError):
                check(search_capacity=True)
            self.assertEqual(len(requests), 1)

    def test_registration_requests_match_k02_and_only_nominate_one_admin(self):
        from uuid import UUID, uuid5
        from infra import entra

        suffix = 'abcdefgh12345'
        tenant, admin, api_id, browser_id, principal_id = [str(uuid4()) for _ in range(5)]
        config = dict(enableKnowledge=True, tenantId=tenant, initialAdminId=admin, initialAdminType='User',
                      project='fde-enterprise', worker='fde-ingest-'+suffix, library=dict(account='stfdelib'+suffix),
                      account='ai-fdek-'+suffix, search='srch-fde-'+suffix)
        with patch.dict(os.environ, FDE_K02_CONFIG=json.dumps(config)), patch('sys.argv', ['infra.entra', '--prepare-registration']), \
                patch('azure.identity.AzureCliCredential') as credential, patch('infra.entra.httpx.Client') as client, \
                patch('sys.stdout', new_callable=io.StringIO) as output:
            entra.main()
            first = json.loads(output.getvalue())
            credential.assert_not_called()
            client.assert_not_called()
        self.assertEqual(first['mode'], 'review-only')
        self.assertIsNone(first['workspaceHost'])
        self.assertTrue(first['redirectsDeferred'])
        self.assertEqual(first, entra.registration_requests(config))
        api, = first['requests']
        browser, = entra.registration_requests(config, api_id)['requests']
        self.assertEqual(browser['body']['spa']['redirectUris'], [])
        binding, resource, client = entra.registration_requests(config, api_id, browser_id)['requests']
        grant, = entra.registration_requests(config, api_id, browser_id, principal_id)['requests']
        self.assertEqual(binding['method'], 'PATCH')
        self.assertEqual(binding['url'], f"https://graph.microsoft.com/v1.0/applications(appId='{api_id}')")
        self.assertEqual(grant['url'], f'https://graph.microsoft.com/v1.0/servicePrincipals/{principal_id}/appRoleAssignedTo')
        self.assertEqual(grant['body']['principalId'], admin)
        self.assertEqual(api['body']['requiredResourceAccess'], [])
        self.assertEqual(binding['body']['api']['preAuthorizedApplications'], [dict(appId=browser_id,
                         delegatedPermissionIds=[api['body']['api']['oauth2PermissionScopes'][0]['id']])])
        snapshot = dict(api={**api['body'], **binding['body'], 'appId':api_id}, browser=dict(browser['body'], appId=browser_id),
                        apiPrincipal=dict(resource['body'], id=principal_id, appOwnerOrganizationId=tenant,
                                          appRoleAssignedTo=[dict(grant['body'], principalType='User')]),
                        browserPrincipal=dict(client['body'], id=str(uuid4()), appOwnerOrganizationId=tenant))
        profile = release.installation_profile(enable_knowledge=True, tenant_id=tenant, admin_id=admin, admin_type='User')
        host = 'fde-workspace-'+suffix+'.azurewebsites.net'
        namespace = uuid5(UUID(tenant), host)
        for definition in [*api['body']['appRoles'], *api['body']['api']['oauth2PermissionScopes']]:
            self.assertEqual(definition['id'], str(uuid5(namespace, definition['value'])))
        with self.assertRaises(ValueError):
            entra.registration_settings(profile, host, snapshot)
        snapshot['browser']['spa'] = dict(redirectUris=entra.workspace_redirects(host))
        self.assertEqual(entra.registration_settings(profile, host, snapshot)['FDE_ENTRA_CLIENT_ID'], browser_id)
        for ids in [(None, browser_id), (admin,), (api_id, api_id), (api_id, browser_id, browser_id)]:
            with self.assertRaises(ValueError):
                entra.registration_requests(config, *ids)
        with patch.dict(config, search='other'), self.assertRaises(ValueError):
            entra.registration_requests(config)

    def test_stack_registration_before_provisioning_matches_the_deployed_pair(self):
        from infra import entra

        group = f'/subscriptions/{uuid4()}/resourceGroups/FDE-Test'
        tenant, admin, api_id, browser_id = [str(uuid4()) for _ in range(4)]
        command = ['infra.entra', '--prepare-stack-registration', group, '--tenant-id', tenant,
                   '--initial-admin-id', admin, '--initial-admin-type', 'Group']

        def prepare(*extra):
            with patch('sys.argv', command+list(extra)), patch('azure.identity.AzureCliCredential') as credential, \
                    patch('infra.entra.httpx.Client') as client, patch('sys.stdout', new_callable=io.StringIO) as output:
                entra.main()
                credential.assert_not_called()
                client.assert_not_called()
                return json.loads(output.getvalue())

        api = prepare()
        browser = prepare('--api-id', api_id)
        uri, = prepare('--api-id', api_id, '--browser-id', browser_id)['requests']
        self.assertEqual(uri['body'], dict(identifierUris=['api://'+api_id]))
        self.assertIsNone(browser['workspaceHost'])
        self.assertEqual(browser['requests'][0]['body']['spa']['redirectUris'], [])
        suffix = 'abcdefgh12345'
        config = dict(enableKnowledge=True, tenantId=tenant, initialAdminId=admin, initialAdminType='Group',
                      registrationScope=group.lower(), plan=group+'/providers/Microsoft.Web/serverfarms/asp-fdek-'+suffix,
                      project='fde-enterprise', worker='fde-ingest-'+suffix, library=dict(account='stfdelib'+suffix),
                      account='ai-fdek-'+suffix, search='srch-fde-'+suffix)
        self.assertEqual(api, entra.registration_requests(config))
        self.assertEqual(browser, entra.registration_requests(config, api_id))
        with patch.dict(config, registrationScope=group.lower()+'-other'), self.assertRaises(ValueError):
            entra.registration_requests(config)
        with patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
            prepare('--workspace-host', 'unverified.example')

    def test_registration_updates_only_target_the_existing_empty_pair(self):
        from infra import entra

        suffix = 'abcdefgh12345'
        tenant, admin, api_id, browser_id, api_object, browser_object = [str(uuid4()) for _ in range(6)]
        web_root = f'/subscriptions/{uuid4()}/resourceGroups/test/providers/Microsoft.Web'
        config = dict(enableKnowledge=True, tenantId=tenant, initialAdminId=admin, initialAdminType='User',
                  plan=web_root+'/serverfarms/asp-fdek-'+suffix,
                      project='fde-enterprise', worker='fde-ingest-'+suffix, library=dict(account='stfdelib'+suffix),
                      account='ai-fdek-'+suffix, search='srch-fde-'+suffix)
        targets = dict(api=(api_id, api_object), browser=(browser_id, browser_object))
        apps = {}
        for role, (client_id, object_id) in targets.items():
            label = 'API' if role == 'api' else 'Browser'
            apps[role] = dict(id=object_id, appId=client_id, displayName=f'FDE Enterprise {label} {suffix}',
                              signInAudience='AzureADMyOrg', identifierUris=[], appRoles=[], groupMembershipClaims=None,
                              api=dict(requestedAccessTokenVersion=None, oauth2PermissionScopes=[], preAuthorizedApplications=[]),
                              requiredResourceAccess=[], isFallbackPublicClient=None, spa=dict(redirectUris=[]),
                              publicClient=dict(redirectUris=[]), web=dict(redirectUris=[], implicitGrantSettings=dict(
                                  enableAccessTokenIssuance=False, enableIdTokenIssuance=False)))

        def review(site=None):
            return entra.registration_updates(config, targets, apps, site=site)['requests']

        api, browser = review()
        for request, object_id in [(api, api_object), (browser, browser_object)]:
            self.assertEqual(request['method'], 'PATCH')
            self.assertEqual(request['url'], 'https://graph.microsoft.com/v1.0/applications/'+object_id)
        self.assertEqual(set(api['body']), {'identifierUris', 'api', 'appRoles', 'groupMembershipClaims'})
        self.assertEqual(api['body']['identifierUris'], ['api://'+api_id])
        self.assertNotIn('preAuthorizedApplications', api['body']['api'])
        self.assertEqual({role['value'] for role in api['body']['appRoles']}, {'FDE.Admin', 'FDE.KnowledgeManager', 'FDE.User'})
        scope, = api['body']['api']['oauth2PermissionScopes']
        self.assertEqual((scope['value'], scope['type']), ('access_as_user', 'Admin'))
        self.assertEqual(browser['body']['requiredResourceAccess'], [dict(resourceAppId=api_id,
                         resourceAccess=[dict(id=scope['id'], type='Scope')])])
        self.assertEqual(set(browser['body']), {'requiredResourceAccess', 'isFallbackPublicClient'})
        for obj, change in [(apps['api'], dict(id=browser_object)), (apps['browser'], dict(appId=api_id)),
                            (apps['browser'], dict(displayName='Other')), (apps['api'], dict(signInAudience='AzureADMultipleOrgs')),
                            (apps['api'], dict(appRoles=[{}])), (apps['browser'], dict(requiredResourceAccess=[{}])),
                            (apps['api']['api'], dict(preAuthorizedApplications=[{}])),
                            (apps['browser']['spa'], dict(redirectUris=['https://other.invalid/']))]:
            with patch.dict(obj, change), self.assertRaises(ValueError):
                review()
        apps['api'].update(api['body'])
        apps['api']['api']['preAuthorizedApplications'] = []
        apps['api']['api']['oauth2PermissionScopes'][0].update(userConsentDescription=None, userConsentDisplayName=None)
        for role in apps['api']['appRoles']:
            role['origin'] = 'Application'
        self.assertEqual(review(), [browser])
        apps['browser'].update(browser['body'])
        self.assertEqual(review(), [])
        host = 'fde-workspace-'+suffix+'-a1b2c3d4e5f6.swedencentral-01.azurewebsites.net'
        site = dict(id=web_root+'/sites/fde-workspace-'+suffix,
                    properties=dict(httpsOnly=True, defaultHostName=host, serverFarmId=config['plan']))
        for obj, change in [(site, dict(id=web_root+'/sites/other')), (site['properties'], dict(httpsOnly=False)),
                            (site['properties'], dict(defaultHostName='other.azurewebsites.net')),
                            (site['properties'], dict(defaultHostName=host+'.example.org')),
                            (site['properties'], dict(defaultHostName='fde-workspace-'+suffix+'.scm.azurewebsites.net')),
                            (site['properties'], dict(defaultHostName='https://'+host+'/')),
                            (site['properties'], dict(serverFarmId=web_root+'/serverfarms/other'))]:
            with patch.dict(obj, change), self.assertRaises(ValueError):
                review(site)
        redirects, = review(site)
        self.assertEqual(redirects['url'], browser['url'])
        self.assertEqual(redirects['body'], dict(spa=dict(redirectUris=[f'https://{host}/auth/return', f'https://{host}/'])))
        apps['browser'].update(redirects['body'])
        self.assertEqual(review(site), [])
        with self.assertRaises(ValueError):
            review()

    def test_registration_review_reads_only_two_apps_and_the_bound_site(self):
        import httpx
        from infra import entra

        suffix = 'abcdefgh12345'
        tenant, admin, api_id, browser_id, api_object, browser_object = [str(uuid4()) for _ in range(6)]
        web_root = f'/subscriptions/{uuid4()}/resourceGroups/test/providers/Microsoft.Web'
        config = dict(enableKnowledge=True, tenantId=tenant, initialAdminId=admin, initialAdminType='User',
                      plan=web_root+'/serverfarms/asp-fdek-'+suffix, project='fde-enterprise', worker='fde-ingest-'+suffix,
                      library=dict(account='stfdelib'+suffix), account='ai-fdek-'+suffix, search='srch-fde-'+suffix)
        args = ['infra.entra', '--api-id', api_id, '--browser-id', browser_id, '--review-registrations', api_object, browser_object]
        site = web_root+'/sites/fde-workspace-'+suffix
        applications = {'/v1.0/applications/'+api_object:('API', api_id, api_object),
                        '/v1.0/applications/'+browser_object:('Browser', browser_id, browser_object)}
        expected = [*applications, site]
        requests = []
        responses = {site:(404, {'error':{'code':'ResourceNotFound'}})}

        def read(request):
            self.assertEqual(request.method, 'GET')
            self.assertFalse(request.content)
            requests.append(request.url.path)
            self.assertEqual(request.headers['Authorization'], 'Bearer https://'+request.url.host+'/.default')
            if request.url.path == site:
                self.assertEqual(request.url.host, 'management.azure.com')
                self.assertEqual(dict(request.url.params), {'api-version':'2024-11-01'})
            else:
                self.assertEqual(request.url.host, 'graph.microsoft.com')
                self.assertNotIn('credential', request.url.params['$select'].lower())
            if request.url.path in responses:
                code, body = responses[request.url.path]
                return httpx.Response(code, json=body)
            label, client_id, object_id = applications[request.url.path]
            return httpx.Response(200, json=dict(id=object_id, appId=client_id, displayName=f'FDE Enterprise {label} {suffix}',
                        signInAudience='AzureADMyOrg', groupMembershipClaims=None, isFallbackPublicClient=None,
                        appRoles=[], identifierUris=[], api=dict(requestedAccessTokenVersion=None, oauth2PermissionScopes=[],
                        preAuthorizedApplications=[], knownClientApplications=[]), requiredResourceAccess=[],
                        spa=dict(redirectUris=[]), publicClient=dict(redirectUris=[]), web=dict(redirectUris=[],
                        implicitGrantSettings=dict(enableAccessTokenIssuance=False, enableIdTokenIssuance=False))))

        def run(command):
            requests.clear()
            with patch.dict(os.environ, FDE_K02_CONFIG=json.dumps(config)), patch('sys.argv', command), \
                    patch('sys.stdout', new_callable=io.StringIO) as output, patch('sys.stderr', new_callable=io.StringIO) as error, \
                    patch('azure.identity.AzureCliCredential') as credential, httpx.Client(transport=httpx.MockTransport(read)) as client, \
                    patch.object(entra.httpx, 'Client') as factory:
                factory.return_value.__enter__.return_value = client
                credential.return_value.__enter__.return_value.get_token.side_effect = lambda scope:SimpleNamespace(token=scope)
                try:
                    entra.main()
                except SystemExit as stopped:
                    self.assertEqual(stopped.code, 2)
                    self.assertEqual(output.getvalue(), '')
                    self.assertNotIn('hidden-value', error.getvalue())
                    if not requests:
                        credential.assert_not_called()
                    return None
                credential.assert_called_once_with(tenant_id=tenant)
                self.assertNotIn(admin, output.getvalue())
                return json.loads(output.getvalue())

        result = run(args)
        self.assertEqual(requests, expected)
        self.assertTrue(result['redirectsDeferred'])
        self.assertIsNone(result['workspaceHost'])
        self.assertEqual(result['mode'], 'review-only')
        self.assertEqual(len(result['requests']), 2)
        self.assertNotIn('spa', result['requests'][1]['body'])
        for endpoint, code in [(site, 403), (site, 404), (site, 429), (expected[0], 404), (expected[1], 200)]:
            with patch.dict(responses, {endpoint:(code, {'error':{'code':'hidden-value'}})}):
                self.assertIsNone(run(args))
                self.assertEqual(requests[-1], endpoint)
        for invalid in (args[:-1]+[api_object], args+['--prepare-registration'], args+['--api-principal-id', str(uuid4())],
                        args+['--tenant-id', str(uuid4())], args+['--check-provider', 'sharepoint', '--config-principal-id', str(uuid4())]):
            self.assertIsNone(run(invalid))
            self.assertFalse(requests)

    def test_workspace_deployment_binds_only_verified_spa_redirects(self):
        import httpx
        from infra import entra

        suffix = 'abcdefgh12345'
        root = f'/subscriptions/{uuid4()}/resourceGroups/test/providers'
        config = dict(enableKnowledge=True, tenantId=str(uuid4()), initialAdminId=str(uuid4()), initialAdminType='User',
                      registrationScope=root.removesuffix('/providers').lower(),
                      plan=root+'/Microsoft.Web/serverfarms/asp-fdek-'+suffix, project='fde-enterprise', worker='fde-ingest-'+suffix,
                      library=dict(account='stfdelib'+suffix), account='ai-fdek-'+suffix, search='srch-fde-'+suffix)
        api_id, browser_id, api_object, browser_object = [str(uuid4()) for _ in range(4)]
        site_id = root+'/Microsoft.Web/sites/fde-workspace-'+suffix
        host = 'fde-workspace-'+suffix+'-hg46frk78.swedencentral-01.azurewebsites.net'
        site = dict(id=site_id, properties=dict(defaultHostName=host, serverFarmId=config['plan'], httpsOnly=True))
        deployment = root+'/Microsoft.Resources/deployments/fde-install'
        worker = dict(FDE_WORKSPACE_HOST=host, FDE_ENTRA_TENANT_ID=config['tenantId'], FDE_ENTRA_API_ID=api_id,
                      FDE_INITIAL_ADMIN_ID=config['initialAdminId'], FDE_INITIAL_ADMIN_TYPE=config['initialAdminType'],
                      FDE_ENTRA_CLIENT_ID=browser_id, FDE_INSTALLATION_SUFFIX=suffix)
        outputs = dict(gatewayId=dict(value=site_id), workspaceHost=dict(value=host), workerSettings=dict(value=worker))
        record = dict(id=deployment, name='fde-install', properties=dict(provisioningState='Succeeded', outputs=outputs))
        api = entra.registration_requests(config)['requests'][0]['body']
        browser = entra.registration_requests(config, api_id)['requests'][0]['body']
        api.update(id=api_object, appId=api_id, identifierUris=['api://'+api_id], spa=dict(redirectUris=[]),
                   web=browser['web'], publicClient=browser['publicClient'], isFallbackPublicClient=None)
        api['api']['preAuthorizedApplications'] = []
        browser.update(id=browser_object, appId=browser_id, groupMembershipClaims=None, identifierUris=[], appRoles=[],
                       api=dict(requestedAccessTokenVersion=None, oauth2PermissionScopes=[], preAuthorizedApplications=[]))
        callbacks = [f'https://{host}/auth/return', f'https://{host}/']
        browser_path = '/v1.0/applications/'+browser_object
        resources = {site_id:site, deployment:record, '/v1.0/applications/'+api_object:api, browser_path:browser}
        writes = []
        update_status = 204
        persist = True

        def respond(request):
            path = request.url.path
            authority = 'graph.microsoft.com' if path.startswith('/v1.0/') else 'management.azure.com'
            self.assertEqual(request.url.host, authority)
            self.assertEqual(request.headers['Authorization'], 'Bearer https://'+authority+'/.default')
            if request.method == 'GET':
                if path not in resources:
                    return httpx.Response(404, json={'error':{'code':'ResourceNotFound'}})
                return httpx.Response(200, json=resources[path])
            self.assertEqual((request.method, path), ('PATCH', browser_path))
            body = json.loads(request.content)
            self.assertEqual(body, {'spa':{'redirectUris':callbacks}})
            writes.append(body)
            if persist and update_status == 204:
                browser.update(body)
            return httpx.Response(update_status)

        def run(mode='--bind-redirects', name='fde-install', *, piped=None):
            args = ['infra.entra', '--api-id', api_id, '--browser-id', browser_id, mode, api_object, browser_object,
                    '--workspace-deployment', name]
            stream = io.TextIOWrapper(io.BytesIO(json.dumps(piped).encode()))
            with patch.dict(os.environ, FDE_K02_CONFIG='' if piped else json.dumps(config)), patch('sys.argv', args), \
                    patch('sys.stdin', stream), \
                    patch('sys.stdout', new_callable=io.StringIO) as output, patch('sys.stderr', new_callable=io.StringIO), \
                    patch('azure.identity.AzureCliCredential') as credentials, httpx.Client(transport=httpx.MockTransport(respond)) as client, \
                    patch.object(entra.httpx, 'Client') as factory:
                factory.return_value.__enter__.return_value = client
                credentials.return_value.__enter__.return_value.get_token.side_effect = lambda scope:SimpleNamespace(token=scope)
                entra.main()
                return json.loads(output.getvalue())

        review = run('--review-registrations')
        self.assertEqual(review['workspaceHost'], host)
        self.assertEqual(review['requests'][0]['body'], {'spa':{'redirectUris':callbacks}})
        for obj, change in [(record, dict(id=deployment+'-other')), (record['properties'], dict(provisioningState='Running')),
                            (record['properties'], dict(provisioningState='Failed')), (record['properties'], dict(outputs={})),
                            (outputs['workspaceHost'], dict(value='other.azurewebsites.net')), (outputs['gatewayId'], dict(value=site_id+'2')),
                            (worker, dict(FDE_INITIAL_ADMIN_ID=str(uuid4()))), (worker, dict(FDE_INITIAL_ADMIN_TYPE='Group')),
                            (worker, dict(FDE_ENTRA_CLIENT_ID=api_id)), (worker, dict(FDE_WORKSPACE_HOST='other.example')),
                            (site['properties'], dict(httpsOnly=False)), (browser, dict(requiredResourceAccess=[])),
                            (browser['spa'], dict(redirectUris=['https://other.example/']))]:
            with patch.dict(obj, change), self.assertRaises(SystemExit):
                run()
        with self.assertRaises(SystemExit):
            run(name='../other')
        with patch.dict(resources), self.assertRaises(SystemExit):
            del resources[site_id]
            run()
        with self.assertRaises(SystemExit):
            run(name='-', piped=record)
        outputs['config'] = dict(value=config)
        stale = json.loads(json.dumps(record))
        stale_outputs = stale['properties']['outputs']
        with patch.dict(stale_outputs['config']['value'], location='different'), self.assertRaises(SystemExit):
            run(name='-', piped=stale)
        previous_host = 'fde-workspace-'+suffix+'.azurewebsites.net'
        stale_outputs['workspaceHost']['value'] = stale_outputs['workerSettings']['value']['FDE_WORKSPACE_HOST'] = previous_host
        with self.assertRaises(SystemExit):
            run(name='-', piped=stale)
        with patch.dict(site['properties'], defaultHostName=previous_host), self.assertRaises(SystemExit):
            run(name='-', piped=record)
        self.assertFalse(writes)
        for update_status, persist in [(403, False), (204, False)]:
            with self.assertRaises(SystemExit):
                run(name='-', piped=record)
            self.assertEqual(len(writes), 1)
            self.assertEqual(browser['spa']['redirectUris'], [])
            writes.clear()
        update_status, persist = 204, True
        scope, = api['api']['oauth2PermissionScopes']
        authorization = dict(appId=browser_id, delegatedPermissionIds=[scope['id']])
        with patch.dict(api['api'], preAuthorizedApplications=[authorization]):
            with self.assertRaises(SystemExit):
                run(name='-', piped=record)
            self.assertFalse(writes)
        self.assertTrue(run(name='-', piped=record)['updated'])
        self.assertEqual(browser['spa']['redirectUris'], callbacks)
        self.assertFalse(run()['updated'])
        api['api']['preAuthorizedApplications'] = [authorization]
        self.assertFalse(run()['updated'])
        with patch.dict(authorization, appId=str(uuid4())), self.assertRaises(SystemExit):
            run()
        with patch.dict(authorization, delegatedPermissionIds=[str(uuid4())]), self.assertRaises(SystemExit):
            run()
        self.assertEqual(len(writes), 1)

    def test_directory_check_is_pinned_and_requires_complete_roles(self):
        import httpx
        from infra.entra import verify_directory

        sample = json.loads((release.ROOT / 'infra/entra.example.json').read_text())
        principal = sample['apiPrincipal']
        grants = {'value': principal['appRoleAssignedTo']}
        profile = release.installation_profile(enable_knowledge=True, tenant_id=principal['appOwnerOrganizationId'],
                                                admin_id=grants['value'][0]['principalId'], admin_type='Group')
        api, browser = sample['api']['appId'], sample['browser']['appId']
        permission = sample['api']['api']['oauth2PermissionScopes'][0]['id']
        sample['api']['api']['preAuthorizedApplications'] = [dict(appId=browser, delegatedPermissionIds=[permission])]

        def graph(request):
            self.assertEqual(request.method, 'GET')
            self.assertNotIn('Credentials', request.url.params['$select'])
            if request.url.path.endswith('/appRoleAssignedTo'):
                return httpx.Response(200, json=grants)
            key = 'api' if api in request.url.path else 'browser'
            if key == 'browser' and 'applications(' in request.url.path:
                self.assertIn('isFallbackPublicClient', request.url.params['$select'].split(','))
            return httpx.Response(200, json=sample[key + ('Principal' if 'servicePrincipals' in request.url.path else '')])

        with httpx.Client(base_url='https://graph.microsoft.com/v1.0/', transport=httpx.MockTransport(graph)) as client:
            args = profile, 'demo.example', api, browser, client
            self.assertEqual(verify_directory(*args)['FDE_ENTRA_API_ID'], api)
            extra = dict(grants['value'][0], principalId=str(uuid4()), appRoleId=sample['api']['appRoles'][2]['id'])
            with patch.dict(grants, value=[*grants['value'], extra]):
                self.assertEqual(verify_directory(*args)['FDE_ENTRA_CLIENT_ID'], browser)
            roles = {role['value']:role['id'] for role in sample['api']['appRoles']}
            publisher = dict(extra, principalType='User', principalId=str(uuid4()), appRoleId=roles['FDE.KnowledgeManager'])
            reader = dict(extra, principalType='Group', appRoleId=roles['FDE.User'])
            assignments = [*grants['value'], reader, publisher]
            with patch.dict(os.environ, {'FDE_GROUP_PLATFORM_ID':reader['principalId']}, clear=True):
                with self.assertRaisesRegex(ValueError, 'KnowledgeManager'):
                    verify_directory(*args, shared_publisher=publisher['principalId'])
                with patch.dict(grants, value=assignments):
                    self.assertEqual(verify_directory(*args, shared_publisher=publisher['principalId'])['FDE_ENTRA_API_ID'], api)
                    for target, change in [(reader, dict(principalType='User')), (reader, dict(appRoleId=roles['FDE.KnowledgeManager'])),
                                           (publisher, dict(principalType='Group')), (os.environ, dict(FDE_GROUP_PLATFORM_ID='')),
                                           (os.environ, dict(FDE_GROUP_OPERATIONS_ID=reader['principalId'])),
                                           (os.environ, dict(FDE_GROUP_OPERATIONS_ID=str(uuid4()))),
                                           (grants, dict(value=[*assignments, dict(reader, appRoleId=roles['FDE.KnowledgeManager'])]))]:
                        with patch.dict(target, change), self.assertRaises(ValueError):
                            verify_directory(*args, shared_publisher=publisher['principalId'])
            other = dict(appId=str(uuid4()), delegatedPermissionIds=[permission])
            for target, change in [(grants, {'@odata.nextLink': 'https://elsewhere.invalid'}),
                                   (grants, {'value': [*grants['value'], dict(extra, principalType='ServicePrincipal')]}),
                                   (grants, {'value': [*grants['value'], dict(extra, resourceId=str(uuid4()))]}),
                                   (grants, {'value': [*grants['value'], dict(extra, appRoleId=str(uuid4()))]}),
                                   (sample['api']['api'], {'preAuthorizedApplications': [*sample['api']['api']['preAuthorizedApplications'], other]}),
                                   (sample['api']['api'], {'preAuthorizedApplications': []}),
                                   (sample['browser'], {'appId': api})]:
                with patch.dict(target, change), self.assertRaises(ValueError):
                    verify_directory(*args)

    def test_connector_directory_readback_requires_exact_delegated_consent_and_federation(self):
        import httpx
        from infra.entra import DRIVE_SCOPES, GRAPH_APP, verify_directory

        sample = json.loads((release.ROOT / 'infra/entra.example.json').read_text())
        api, browser, resource = sample['api'], sample['browser'], sample['apiPrincipal']
        admin, = resource['appRoleAssignedTo']
        tenant = resource['appOwnerOrganizationId']
        profile = release.installation_profile(enable_knowledge=True, tenant_id=tenant, admin_id=admin['principalId'], admin_type='Group')
        config = str(uuid4())
        api['id'] = str(uuid4())
        scope, = api['api']['oauth2PermissionScopes']
        api['api']['preAuthorizedApplications'] = [dict(appId=browser['appId'], delegatedPermissionIds=[scope['id']])]
        scopes = [dict(id=str(uuid4()), value=value, isEnabled=True) for value in DRIVE_SCOPES.values()]
        graph = dict(id=str(uuid4()), appId=GRAPH_APP, accountEnabled=True, oauth2PermissionScopes=scopes)
        required = [dict(id=entry['id'], type='Scope') for entry in scopes]
        api['requiredResourceAccess'] = [dict(resourceAppId=GRAPH_APP, resourceAccess=required)]
        trust = dict(issuer=f'https://login.microsoftonline.com/{tenant}/v2.0', subject=config, audiences=['api://AzureADTokenExchange'])
        grant = dict(clientId=resource['id'], resourceId=graph['id'], consentType='AllPrincipals', principalId=None,
                     scope=' '.join(reversed(list(DRIVE_SCOPES.values()))))
        routes = {f"applications(appId='{api['appId']}')":api, f"applications(appId='{browser['appId']}')":browser,
                  f"servicePrincipals(appId='{api['appId']}')":resource, f"servicePrincipals(appId='{browser['appId']}')":sample['browserPrincipal'],
                  f"servicePrincipals/{resource['id']}/appRoleAssignedTo":dict(value=[admin]),
                  f"servicePrincipals(appId='{GRAPH_APP}')":graph,
                  f"applications/{api['id']}/federatedIdentityCredentials":dict(value=[trust]),
                  f"servicePrincipals/{resource['id']}/appRoleAssignments":dict(value=[]),
                  f"servicePrincipals/{resource['id']}/oauth2PermissionGrants":dict(value=[grant])}
        requested = []

        def read(request):
            self.assertEqual((request.method, request.url.host), ('GET', 'graph.microsoft.com'))
            self.assertNotRegex(request.url.params['$select'], r'passwordCredentials|keyCredentials')
            route = request.url.path.removeprefix('/v1.0/')
            requested.append(route)
            return httpx.Response(200, json=routes[route])

        with httpx.Client(base_url='https://graph.microsoft.com/v1.0/', transport=httpx.MockTransport(read)) as client:
            def check(providers=('sharepoint', 'onedrive'), principal=config):
                return verify_directory(profile, 'demo.example', api['appId'], browser['appId'], client,
                                        providers=providers, configuration_principal=principal)

            with self.assertRaises(ValueError):
                check(principal=None)
            self.assertFalse(requested)
            self.assertEqual(check()['FDE_ENTRA_API_ID'], api['appId'])
            self.assertCountEqual(requested, routes)
            with self.assertRaises(ValueError):
                check(('sharepoint',))
            app_roles = routes[f"servicePrincipals/{resource['id']}/appRoleAssignments"]
            permission_grants = routes[f"servicePrincipals/{resource['id']}/oauth2PermissionGrants"]
            incomplete = grant.copy()
            del incomplete['principalId']
            for obj, change in [(trust, dict(subject=str(uuid4()))), (trust, dict(audiences=['another'])),
                                (trust, dict(issuer='https://other.invalid')), (required[0], dict(type='Role')),
                                (scopes[0], dict(isEnabled=False)), (graph, dict(accountEnabled=False)),
                                (grant, dict(clientId=api['appId'])), (grant, dict(resourceId=GRAPH_APP)),
                                (grant, dict(consentType='Principal')), (grant, dict(scope=grant['scope']+' Files.Read.All')),
                                (grant, dict(scope=grant['scope']+' Sites.Selected')), (permission_grants, dict(value=[incomplete])),
                                (app_roles, dict(value=[dict(resourceId=graph['id'])])), (permission_grants, {'@odata.nextLink':'more'})]:
                with patch.dict(obj, change), self.assertRaises(ValueError):
                    check()
            with patch.dict(api['requiredResourceAccess'][0], resourceAccess=required[:1]), patch.dict(grant, scope='Sites.Selected'):
                self.assertEqual(check(('sharepoint',))['FDE_ENTRA_CLIENT_ID'], browser['appId'])
            with patch.dict(api['requiredResourceAccess'][0], resourceAccess=required[1:]), patch.dict(grant, scope='Files.SelectedOperations.Selected'):
                self.assertEqual(check(('onedrive',))['FDE_ENTRA_CLIENT_ID'], browser['appId'])

    def test_selected_resource_grants_bind_target_and_read_only_api(self):
        from infra.entra import verify_resource_grant

        tenant, api, other = (str(uuid4()) for _ in range(3))
        site = f'example.sharepoint.com,{uuid4()},{uuid4()}'
        recipient = dict(application=dict(id=api, displayName='Synthetic FDE'))
        permission = dict(id='grantId==', roles=['read'])
        for provider, target, route, fields in [
                ('sharepoint', (site,), 'sites/'+site, dict(grantedToIdentitiesV2=[recipient], grantedToIdentities=[recipient])),
                ('onedrive', ('b!drive', 'folder'), 'drives/b!drive/items/folder', dict(grantedToV2=recipient))]:
            url = f'https://graph.microsoft.com/v1.0/{route}/permissions/grantId%3D%3D'
            body = dict(permission, **fields)
            report = dict(tenant=tenant, request=url, status=200, body=body)
            verify_resource_grant(provider, target, tenant, api, report)
            for change in (dict(tenant=other), dict(status=403), dict(request=url+'?extra=true'),
                           dict(request=url.replace(route, route+'2')), dict(request=url.replace('grantId','other')),
                           dict(request=url.replace('graph.microsoft.com','elsewhere.invalid'))):
                with self.assertRaises(ValueError):
                    verify_resource_grant(provider, target, tenant, api, dict(report, **change))
            for change in (dict(roles=['write']), dict(roles=['read','owner']), dict(inheritedFrom={'id':'parent'}),
                           dict(link={}), dict(invitation={}), dict(grantedToV2=dict(user=dict(id=api))),
                           dict(grantedToIdentitiesV2=[recipient,recipient]), dict(grantedTo=dict(application=dict(id=other))),
                           {'@odata.nextLink':'more'}):
                with self.assertRaises(ValueError):
                    verify_resource_grant(provider, target, tenant, api, dict(report, body=dict(body, **change)))
            with self.assertRaises(ValueError):
                verify_resource_grant(provider, target, tenant, other, report)
            with self.assertRaises(ValueError):
                verify_resource_grant(provider, target, tenant, api, dict(report, body=dict(permission, grantedTo=recipient)))

    def test_grant_readbacks_are_local_and_screened_before_authentication(self):
        from infra import entra

        tenant, api, browser, admin, principal = (str(uuid4()) for _ in range(5))
        site = f'example.sharepoint.com,{uuid4()},{uuid4()}'
        args = ['infra.entra', '--tenant-id', tenant, '--initial-admin-id', admin, '--initial-admin-type', 'User',
                '--api-id', api, '--browser-id', browser, '--workspace-host', 'demo.example', '--config-principal-id', principal,
                '--check-provider', 'sharepoint', '--check-provider', 'onedrive']
        location = 'drives/b!test/items/FOLDER'
        recipient = dict(application=dict(id=api, displayName='Not for output'))

        def evidence(route):
            return json.dumps(dict(tenant=tenant, status=200, request=f'https://graph.microsoft.com/v1.0/{route}/permissions/1',
                                   body=dict(id='1', roles=['read'], grantedToIdentitiesV2=[recipient])))

        with tempfile.TemporaryDirectory() as directory:
            first, second = Path(directory)/'site.json', Path(directory)/'folder.json'
            first.write_text(evidence('sites/'+site))
            flags = [*args, '--check-site-grant', site, str(first), '--check-folder-grant', 'b!test', 'FOLDER', str(second)]
            for value in ('{', '{"body":1,"body":2}', ' '*65537, evidence(location+'2'), evidence(location).replace('read','write')):
                second.write_text(value)
                with patch('sys.argv', flags), patch('azure.identity.AzureCliCredential') as identity, \
                        patch('sys.stderr', new_callable=io.StringIO) as output, self.assertRaises(SystemExit) as stopped:
                    entra.main()
                self.assertEqual(stopped.exception.code, 2)
                self.assertNotIn('Not for output', output.getvalue())
                identity.assert_not_called()
            second.write_text(evidence(location))
            with patch('sys.argv', flags), patch('azure.identity.AzureCliCredential') as identity, \
                    patch('infra.entra.httpx.Client') as client, patch.object(entra, 'verify_directory') as verify, \
                    patch('sys.stdout', new_callable=io.StringIO) as output:
                identity.return_value.__enter__.return_value.get_token.return_value.token = 'synthetic'
                entra.main()
                verify.assert_called_once()
                self.assertEqual(verify.call_args.kwargs['providers'], ['sharepoint','onedrive'])
                client.return_value.__enter__.return_value.get.assert_not_called()
            self.assertEqual(output.getvalue().count('No live resource check.'), 2)
            for sensitive in (site, 'b!test', 'Not for output', api, tenant, directory):
                self.assertNotIn(sensitive, output.getvalue())

    def test_connector_directory_cli_rejects_mixed_modes_before_authentication(self):
        from infra import entra

        provider = ['--check-provider', 'sharepoint']
        identity = ['--config-principal-id', str(uuid4())]
        site = ['--check-site-grant', 'site', 'report']
        folder = ['--check-folder-grant', 'drive', 'folder', 'report']
        for flags in (identity, provider, provider + provider + identity, ['--prepare-registration'] + provider + identity,
                  ['--prepare-registration', '--check-shared-publisher', str(uuid4())], ['--prepare-registration', *site],
                  site, folder, provider + identity + folder, provider + identity + site + site):
            with patch('sys.argv', ['infra.entra', *flags]), patch('sys.stderr'), patch('azure.identity.AzureCliCredential') as credential:
                with self.assertRaises(SystemExit) as error:
                    entra.main()
                self.assertEqual(error.exception.code, 2)
                credential.assert_not_called()

    def test_offline_entra_reuse(self):
        from fde.identity import EnterpriseEntra

        snapshot = json.loads((release.ROOT / 'infra/entra.example.json').read_text(encoding='utf-8'))
        assignment, = snapshot['apiPrincipal']['appRoleAssignedTo']
        tenant, admin = snapshot['apiPrincipal']['appOwnerOrganizationId'], assignment['principalId']
        api, client = snapshot['api']['appId'], snapshot['browser']['appId']
        principal = snapshot['apiPrincipal']['id']
        roles = snapshot['api']['appRoles']
        with tempfile.TemporaryDirectory() as directory, patch.object(release, 'command') as command:
            args = SimpleNamespace(enable_knowledge=True, tenant_id=tenant, initial_admin_id=admin,
                                   initial_admin_type='Group', workspace_host='demo.example',
                                   check_entra=Path(directory) / 'registration.json')
            for kind in ('User', 'Group'):
                args.initial_admin_type = assignment['principalType'] = kind
                args.check_entra.write_text(json.dumps(snapshot), encoding='utf-8')
                with patch('sys.stdout', new_callable=io.StringIO) as output:
                    release.release(args)
                report = json.loads(output.getvalue())
                self.assertEqual(report['mode'], 'offline')
                self.assertNotIn(principal, output.getvalue())
                with patch.dict(os.environ, report['settings'], clear=True):
                    auth = EnterpriseEntra.from_env()
                    self.assertEqual((auth.admin, auth.admin_type, auth.client, auth.audience), (admin, kind, client, api))
            for target, changes in [(snapshot['api'], dict(signInAudience='AzureADMultipleOrgs')),
                                    (snapshot['api'], dict(groupMembershipClaims='All')),
                                    (snapshot['api']['api'], dict(requestedAccessTokenVersion=1)),
                                    (snapshot['api']['api']['oauth2PermissionScopes'][0], dict(type='User')),
                                    (snapshot['browser'], dict(isFallbackPublicClient=True)),
                                    (snapshot['browser'], dict(isFallbackPublicClient=None)),
                                    (snapshot['browser'], dict(requiredResourceAccess=[])),
                                    (snapshot['browser']['spa'], dict(redirectUris=['https://other.example/'])),
                                    (snapshot['browser']['web'], dict(redirectUris=['https://other.example/'])),
                                    (snapshot['browser']['web']['implicitGrantSettings'], dict(enableIdTokenIssuance=True)),
                                    (snapshot['browserPrincipal'], dict(appOwnerOrganizationId=admin)),
                                    (snapshot['apiPrincipal'], dict(appRoleAssignmentRequired=False)),
                                    (snapshot['apiPrincipal'], dict(appRoleAssignedTo=[])),
                                    (snapshot['apiPrincipal'], dict(appRoleAssignedTo=[assignment, dict(assignment, principalId=client)])),
                                    (assignment, dict(principalId=client)), (assignment, dict(resourceId=api)),
                                    (assignment, dict(principalType='User')), (roles[1], dict(isEnabled=False))]:
                with self.subTest(changes=changes), patch.dict(target, changes), self.assertRaises(ValueError):
                    args.check_entra.write_text(json.dumps(snapshot), encoding='utf-8')
                    release.release(args)
            command.assert_not_called()

    def test_installation_profiles(self):
        self.assertEqual(release.installation_profile(), {'enableKnowledge': False})
        enterprise = {'fde/ingestion.py', 'fde/identity.py', 'fde/enterprise.py', 'fde/enterprise.html', 'fde/onboarding.py',
                      'fde/preview.py', 'fde/library.py', 'fde/indexing.py', 'fde/foundry_index.py', 'fde/dialogue.py', 'fde/structured.py',
                      'fde/gateway.py', 'fde/azure_storage.py', 'fde/azure_library.py', 'fde/azure_catalog.py', 'fde/azure_runtime.py',
                      'fde/external.py', 'fde/graph_checks.py', 'fde/graph_reader.py', 'infra/entra.py', 'infra/entra.example.json',
                      'infra/knowledge_check.py'}
        self.assertTrue(enterprise.isdisjoint(package.runtime_files() | package.shared_files()))
        tenant, admin = str(uuid4()), str(uuid4())
        settings = dict(enable_knowledge=True, tenant_id=tenant, admin_id=admin, admin_type='User')
        for invalid in [dict(enable_knowledge=False), dict(enable_knowledge='false'), dict(tenant_id=None), dict(admin_id=None),
                        dict(admin_type=None), dict(admin_type='Owner'), dict(admin_id=tenant),
                        dict(admin_id='0' * 32), dict(tenant_id='invalid')]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                release.installation_profile(**{**settings, **invalid})
        for kind in ('User', 'Group'):
            profile = release.installation_profile(**dict(settings, admin_type=kind))
            self.assertTrue(profile['enableKnowledge'])
            runtime = profile['settings']
            self.assertEqual((runtime['FDE_ENTRA_TENANT_ID'], runtime['FDE_INITIAL_ADMIN_ID'],
                              runtime['FDE_INITIAL_ADMIN_TYPE']), (tenant, admin, kind))
            self.assertEqual(profile['settings']['FDE_TRACE_PUBLIC_TURNS'], '0')
            self.assertEqual(profile['settings']['OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT'], 'false')
            with patch.dict(os.environ, profile['settings'], clear=True):
                self.assertRaises(RuntimeError, app_service.require_public_profile)

    def test_enterprise_foundation_parameters(self):
        tenant, admin = str(uuid4()), str(uuid4())
        profile = release.installation_profile(enable_knowledge=True, tenant_id=tenant, admin_id=admin,
                                               admin_type='Group')
        with patch.object(release, 'command') as command:
            for sku in ('DataZoneStandard', 'GlobalStandard'):
                self.assertEqual(release.enterprise_parameters(profile, 'eastus2', sku),
                                 dict(location='eastus2', chatSku=sku, tenantId=tenant, initialAdminId=admin,
                                      initialAdminType='Group'))
            self.assertRaises(ValueError, release.enterprise_parameters, release.installation_profile(), 'eastus2', 'GlobalStandard')
            self.assertRaises(ValueError, release.enterprise_parameters, profile, 'eastus2', None)
            for location in (None, '', 'East US 2', '../another'):
                self.assertRaises(ValueError, release.enterprise_parameters, profile, location, 'DataZoneStandard')
            command.assert_not_called()

    def test_library_requires_complete_enterprise_settings(self):
        from fde.ingestion import LibraryAnalyzer

        settings = release.installation_profile(enable_knowledge=True, tenant_id=str(uuid4()), admin_id=str(uuid4()),
                                                admin_type='User')['settings']
        with patch.dict(os.environ, settings, clear=True):
            analyzer = LibraryAnalyzer(AsyncMock(), scan=AsyncMock())
            self.assertEqual(analyzer.tenant, settings['FDE_ENTRA_TENANT_ID'])
        for key in settings:
            incomplete = dict(settings)
            incomplete.pop(key)
            with self.subTest(missing=key), patch.dict(os.environ, incomplete, clear=True):
                self.assertRaises(RuntimeError, LibraryAnalyzer, AsyncMock(), scan=AsyncMock())
        for key, value in [('FDE_AUTH_MODE', 'public'), ('FDE_TRACE_PUBLIC_TURNS', '1'),
                           ('OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT', 'true')]:
            with self.subTest(unsafe=key), patch.dict(os.environ, {**settings, key: value}, clear=True):
                self.assertRaises(RuntimeError, LibraryAnalyzer, AsyncMock(), scan=AsyncMock())

    def test_public_release_never_activates_knowledge(self):
        args = SimpleNamespace(enable_knowledge=True, tenant_id=str(uuid4()), initial_admin_id=str(uuid4()),
                               initial_admin_type='Group', check_profile=False, check_foundation=False, apply=True)
        with patch.object(release, 'command') as command:
            with self.assertRaisesRegex(ValueError, 'separate enterprise'):
                release.release(args)
            command.assert_not_called()
        record = dict(state='Succeeded', config=dict(enableKnowledge=True))
        with patch.object(release, 'az', return_value=record):
            self.assertRaises(RuntimeError, release.foundation, 'subscription', 'group')
            record['config'] = dict(existingSite=True)
            self.assertEqual(release.foundation('subscription', 'group'), record['config'])

    def test_gateway_blocks_private_config_before_any_role_assignment(self):
        with patch.object(release, 'deploy_template') as deploy:
            for flag in (True, 'false', None):
                for activate in (False, True):
                    with self.assertRaisesRegex(RuntimeError, 'enterprise foundation'):
                        release.gateway('subscription', 'group', dict(enableKnowledge=flag), 'agent',
                                        activate=activate, apply=True)
            deploy.assert_not_called()
            release.gateway('subscription', 'group', dict(existingSite=True), 'agent', activate=False, apply=False)
            deploy.assert_called_once()

    def test_page_labels_provider_failures(self):
        page = (Path(__file__).resolve().parents[1] / 'research/solo.html').read_text(encoding='utf-8')
        for code in ('model_capacity', 'model_response_error', 'hosted_http_error', 'interrupted'):
            self.assertIn(f'{code}:', page)

    def test_version_marks_unreleased_checkout_code(self):
        self.assertRegex(version.VERSION, r'^\d+\.\d+\.\d+$')
        with tempfile.TemporaryDirectory() as packaged:
            self.assertEqual(version.detect(Path(packaged)), version.VERSION)
            (Path(packaged) / '.git').mkdir()
            with patch.object(version.subprocess, 'run', side_effect=OSError):
                self.assertEqual(version.detect(Path(packaged)), version.VERSION + '+checkout')
        self.assertTrue(re.fullmatch(re.escape(version.VERSION) + r'(\+[0-9a-f]+(\.modified)?|\+checkout)?', version.BUILD))

    async def test_public_full_designs_stay_capped(self):
        from pilot import app

        settings = dict(WEBSITE_HOSTNAME='example.azurewebsites.net', FDE_AUTH_MODE='public', FDE_MANAGED_IDENTITY='1',
                        FDE_RUN_LIVE='1', FDE_SCOPES='chat', OTEL_SDK_DISABLED='true', FDE_PUBLIC_UNLIMITED='1',
                        FDE_PUBLIC_DAILY_DESIGNS='1')
        self.enterContext(patch.dict(os.environ, settings, clear=True))
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(app_service, 'USAGE', Path(temporary)))
        tickets = []

        async def run(ticket, checkpoint, publish):
            tickets.append(ticket)
            await publish(dict(type='progress', step='design'))
            return dict(type='result')

        research = app.capped_designs(run, app_service.PublicSite())
        publish = AsyncMock()
        first = await research(dict(job='a', ticket='b'), None, publish)
        second = await research(dict(job='c', ticket='d'), None, publish)
        self.assertEqual(first, dict(type='result'))
        self.assertEqual(tickets, [dict(job='a', ticket='b'), dict(job='c', ticket='d', design=False)])
        self.assertEqual(second['code'], 'design_limit')
        publish.assert_awaited_once()

    async def test_design_off_downgrades_before_announcing_it(self):
        from contextlib import asynccontextmanager
        from types import SimpleNamespace

        from research import agent

        @asynccontextmanager
        async def session(client):
            yield SimpleNamespace()

        async def scope(model, question, context, trace, progress):
            trace.depth = 'design'
            return True, 1

        steps, choices = [], []

        async def complete(model, inputs, tools, *args, **kwargs):
            choices.append(set(tools))
            return SimpleNamespace(output=[]), 50

        for target, name, value in [(agent.solo, 'check_access', lambda: None), (agent.learn, 'document_session', session),
                (agent.learn, 'discover_tools', AsyncMock(return_value=tuple(agent.learn.DOC_TOOLS))),
                (agent, 'check_scope', scope), (agent, 'complete', complete),
                (agent.solo_flexible, 'final_text', lambda response: 'Synthetic Azure summary.')]:
            self.enterContext(patch.object(target, name, value))
        answer = await agent.run(None, 'Design Azure storage.', focused=True, design=False,
                                 progress=lambda step, usage: steps.append(step))
        self.assertEqual(answer['depth'], 'standard')
        self.assertEqual(steps[0], 'design_limit')
        self.assertNotIn('design', steps)
        self.assertTrue(choices and all('start_design' not in names for names in choices))

    def test_explicit_enterprise_turn_trace_records_only_visible_text(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        try:
            from fde.turn_trace import TurnTrace
            from azure.monitor.opentelemetry.exporter.export.trace import _exporter
        except ModuleNotFoundError as error:
            if not error.name.startswith(('azure.monitor', 'opentelemetry')):
                raise
            self.skipTest('Requires the hosted telemetry dependencies')

        processor = Mock()
        trace = TurnTrace(processor)
        turn = SimpleNamespace(status='answered', question='Private question', public_research_question='Public brief',
            result=dict(claims=[dict(citation=1, text='Answer')], citations=[dict(generated=True, text='raw evidence')]))
        operation = trace.finish(turn)
        span = processor.on_end.call_args.args[0]
        self.assertEqual(operation, f'{span.context.trace_id:032x}')
        self.assertIn(f'{span.context.trace_id:032x}', trace.traceparent)
        self.assertTrue(_exporter._convert_span_to_envelope(span).data.base_data.success)
        self.assertIn('Private question', span.attributes['gen_ai.input.messages'])
        self.assertIn('Public brief', span.attributes['gen_ai.input.messages'])
        self.assertIn('Interpretation: Answer [1]', span.attributes['gen_ai.output.messages'])
        self.assertNotIn('raw evidence', span.to_json())
        turn.result = dict(report='Visual answer data:image/png;base64,QUJD token=private ' + 'x' * 12000)
        trace.finish(turn)
        value = processor.on_end.call_args.args[0].attributes['gen_ai.output.messages']
        self.assertLessEqual(len(value.encode()), 8100)
        self.assertEqual(json.loads(value)[0]['role'], 'assistant')
        self.assertNotIn('QUJD', value)
        self.assertNotIn('token=private', value)
        long_span = processor.on_end.call_args.args[0]
        self.assertNotIn('QUJD', long_span.to_json())
        self.assertNotIn('token=private', long_span.to_json())
        parts = ''.join(long_span.attributes[f'fde.output.part.{index:03}']
                for index in range(1, long_span.attributes['fde.output.parts'] + 1))
        self.assertTrue(parts.endswith('x' * 12000))
        turn.status = 'unavailable'
        trace.finish(turn)
        self.assertEqual(processor.on_end.call_count, 2)

        turn.status = 'failed'
        turn.result = dict(failed=[dict(reason='public_research_failed')], report='unverified draft',
                   stages=dict(research='completed', repair='citation_format', failed='synthesis',
                           cause='unknown_reference', delivery='withheld', draft='sensitive draft'))
        self.assertEqual(trace.finish(turn), operation)
        failed = processor.on_end.call_args.args[0]
        self.assertFalse(_exporter._convert_span_to_envelope(failed).data.base_data.success)
        self.assertIn('Private question', failed.attributes['gen_ai.input.messages'])
        self.assertIn('No partial answer', failed.attributes['gen_ai.output.messages'])
        self.assertNotIn('unverified draft', failed.to_json())
        self.assertNotIn('sensitive draft', failed.to_json())
        self.assertEqual(failed.attributes['fde.cause'], 'unknown_reference')
        self.assertEqual(failed.attributes['fde.delivery'], 'withheld')

    async def test_enterprise_tracing_records_enabled_turns_and_safe_errors(self):
        try:
            from hosted import enterprise
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor
            from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        except ModuleNotFoundError as error:
            if not error.name.startswith(('azure.ai', 'azure.keyvault', 'azure.monitor', 'opentelemetry')):
                raise
            self.skipTest('Requires hosted telemetry dependencies')
        with patch.dict(os.environ, OTEL_SDK_DISABLED='false'):
            provider = enterprise.TracerProvider()
        with patch.dict(os.environ, APPLICATIONINSIGHTS_CONNECTION_STRING=''), patch.object(enterprise, 'AzureMonitorTraceExporter') as exporter_factory:
            enterprise.monitor_provider(None).shutdown()
            exporter_factory.assert_not_called()
        with patch.dict(os.environ, APPLICATIONINSIGHTS_CONNECTION_STRING='synthetic'), patch.object(enterprise, 'AzureMonitorTraceExporter') as exporter_factory:
            identity = object()
            enterprise.monitor_provider(identity).shutdown()
            exporter_factory.assert_called_once_with(credential=identity, disable_offline_storage=True)
        self.addCleanup(provider.shutdown)
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer('offline')

        async def research(payload, *args, **kwargs):
            result = await enterprise.rehearsal(payload, None, None, design=True)
            result['usage'] = dict(tools=3, tokens=120, draft='sensitive')
            return result

        async def fail(*args, **kwargs):
            raise RuntimeError('sensitive exception')

        with patch.dict(os.environ, FDE_TRACE_ENTERPRISE_TURNS='0'):
            for runner in (research, fail):
                packets = [part async for part in enterprise.stream(runner, {'question':'sensitive prompt'}, tracer)]
                self.assertNotIn('sensitive', str(packets))
        success, failure = exporter.get_finished_spans()
        self.assertEqual(success.attributes['fde.tools'], 3)
        self.assertEqual(success.attributes['gen_ai.agent.name'], enterprise.NAME)
        self.assertEqual(success.attributes['http.response.status_code'], 200)
        self.assertEqual(failure.attributes['fde.outcome'], 'failed')
        self.assertEqual(failure.attributes['http.response.status_code'], 500)
        for span in (success, failure):
            self.assertFalse(span.events)
            self.assertNotIn('sensitive', span.to_json())
            self.assertNotIn('Offline fixture', span.to_json())

        exporter.clear()
        with patch.dict(os.environ, FDE_TRACE_ENTERPRISE_TURNS='1'):
            for runner in (research, fail):
                packets = [part async for part in enterprise.stream(runner, {'question':'What is Azure Backup?'}, tracer)]
        recorded, failure = exporter.get_finished_spans()
        for direction, role in [('input', 'user'), ('output', 'assistant')]:
            attribute = f'gen_ai.{direction}.messages'
            failed_message, = json.loads(failure.attributes[attribute])
            self.assertEqual(failed_message['role'], role)
            self.assertIn('What is Azure Backup?' if direction == 'input' else 'No partial answer',
                          failed_message['parts'][0]['content'])
            record, = json.loads(recorded.attributes[attribute])
            self.assertEqual(record['role'], role)
            self.assertEqual(record['parts'][0]['type'], 'text')
            self.assertIn('What is Azure Backup?' if direction == 'input' else 'Offline fixture', record['parts'][0]['content'])
        self.assertNotIn('sensitive', recorded.to_json())
        self.assertNotIn('sensitive', failure.to_json())
        self.assertEqual(failure.attributes['fde.failure_stage'], 'research')

        import asyncio

        async def interrupt(payload, checkpoint, publish, *, design):
            await publish(dict(type='progress', step='writing', seconds=1))
            raise asyncio.CancelledError('sensitive unfinished draft')

        with patch.dict(os.environ, FDE_TRACE_ENTERPRISE_TURNS='1'), self.assertRaises(asyncio.CancelledError):
            await enterprise.measured_research(interrupt, {'question':'What is Azure Backup?'}, tracer)
        interrupted = exporter.get_finished_spans()[-1]
        self.assertEqual(interrupted.attributes['fde.outcome'], 'interrupted')
        self.assertEqual(interrupted.attributes['fde.last_step'], 'writing')
        self.assertIn('What is Azure Backup?', interrupted.attributes['gen_ai.input.messages'])
        self.assertIn('No final answer', interrupted.attributes['gen_ai.output.messages'])
        self.assertNotIn('sensitive', interrupted.to_json())

    async def test_enterprise_recovers_writing_from_verified_learn_checkpoint_once(self):
        try:
            from hosted import enterprise
        except ModuleNotFoundError as error:
            if not error.name.startswith(('azure.ai', 'azure.keyvault', 'azure.monitor', 'opentelemetry')):
                raise
            self.skipTest('Requires hosted telemetry dependencies')
        passage = dict(title='Backup', url='https://learn.microsoft.com/en-us/azure/backup/backup-overview',
                       quote='Azure Backup protects data.')
        calls = []

        async def run(payload, checkpoint, publish, *, design):
            calls.append((checkpoint, design))
            if checkpoint is None:
                await publish(dict(type='checkpoint', evidence={'MS1:P1': passage, 'EXT1:P1': passage,
                              'MS2:P2': dict(passage, url='https://private.invalid/')}))
                return dict(type='error', code=code, message='sensitive error', usage=dict(tools=8, lead=4))
            return dict(type='result', text='Protection [MS1:P1]', citations=checkpoint, usage=dict(lead=1))

        code = 'unverified_link'
        result = await enterprise.measured_research(run, {'question':'What is Azure Backup?'}, None)
        self.assertEqual(calls, [(None, True), ({'MS1:P1':passage}, False)])
        self.assertEqual(result['run']['tools'], 8)
        self.assertEqual(result['run']['lead'], 5)
        self.assertNotIn('sensitive', str(result))
        code = 'output_rejected'
        calls.clear()
        with self.assertRaises(ValueError):
            await enterprise.measured_research(run, {'question':'What is Azure Backup?'}, None)
        self.assertEqual(calls, [(None, True)])

    async def test_enterprise_stream_delivers_scope_before_completion(self):
        try:
            from hosted import enterprise
        except ModuleNotFoundError as error:
            if not error.name.startswith(('azure.ai', 'azure.monitor', 'opentelemetry')):
                raise
            self.skipTest('Requires the hosted dependencies')
        import asyncio

        release = asyncio.Event()

        async def rejected(payload, checkpoint, publish, *, design):
            await publish(dict(type='checkpoint', evidence='private'))
            await publish(dict(type='progress', step='private', seconds=0))
            await publish(dict(type='progress', step='scope', seconds=0, completed_tools=['private'],
                               usage=dict(lead=1, tools=0, draft='private')))
            await release.wait()
            return dict(type='result', out_of_scope=True, text='private', citations={})

        events = enterprise.stream(rejected, {}, None)
        try:
            self.assertIn(': ready', await anext(events))
            update = await asyncio.wait_for(anext(events), 1)
            self.assertTrue(update.startswith('event: progress\n'))
            self.assertEqual(json.loads(update.split('data: ')[1]), dict(step='scope', seconds=0, lead=1, tools=0))
            release.set()
            self.assertEqual(json.loads((await anext(events)).split('data: ')[1]), {'out_of_scope': True})
        finally:
            await events.aclose()

        stopped = asyncio.Event()

        async def running(payload, checkpoint, publish, *, design):
            try:
                await publish(dict(type='progress', step='read_doc', seconds=1, usage=dict(tools=1)))
                await asyncio.Event().wait()
            finally:
                stopped.set()

        events = enterprise.stream(running, {}, None)
        await anext(events)
        self.assertIn('read_doc', await asyncio.wait_for(anext(events), 1))
        await events.aclose()
        self.assertTrue(stopped.is_set())

    async def test_enterprise_hosted_research_accepts_only_public_brief(self):
        try:
            from hosted import enterprise
        except ModuleNotFoundError as error:
            if not error.name.startswith(('azure.ai', 'azure.keyvault', 'azure.monitor', 'opentelemetry')):
                raise
            self.skipTest('Requires the hosted dependencies')
        import httpx
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from fde.azure_runtime import hosted_research
        from fde.dialogue import research_details, research_evidence

        question = 'What does Azure Backup protect?'
        passage = dict(title='Azure Backup', url='https://learn.microsoft.com/en-us/azure/backup/backup-overview',
                       quote='Azure Backup protects data.')
        run = AsyncMock(return_value=dict(type='result', text='Backup [MS1:P1]', citations={'MS1:P1':passage},
                                         activity=['private trace'], lead_outputs=['private draft']))
        server = enterprise.create_agent(run)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url='http://localhost') as local:
            for field in ('owner', 'sources', 'context', 'attachments', 'skill_edits', 'question'):
                reply = await local.post('/invocations', json={'public_question':question, field:'not allowed'})
                self.assertEqual(reply.status_code, 422)
            run.assert_not_called()

            async def forward(request):
                self.assertEqual(request.url.host, 'ai-fdek-abcdefgh12345.services.ai.azure.com')
                self.assertEqual(request.url.path, '/api/projects/fde-enterprise/agents/fde-enterprise-research/endpoint/protocols/invocations')
                self.assertEqual(json.loads(request.content), {'public_question':question})
                self.assertEqual(request.headers['authorization'], 'Bearer synthetic')
                response = await local.post('/invocations', json=json.loads(request.content))
                self.assertNotIn('private', response.text)
                return httpx.Response(response.status_code, content=response.content, headers=response.headers)

            identity = SimpleNamespace(get_token=AsyncMock(return_value=SimpleNamespace(token='synthetic')))
            async with httpx.AsyncClient(transport=httpx.MockTransport(forward)) as client:
                result = await hosted_research(client, identity, 'ai-fdek-abcdefgh12345', question)
                report, citations = research_evidence(result)
                self.assertEqual(report, 'Backup [MS1:P1]')
                self.assertEqual(citations[0]['text'], passage['quote'])
                self.assertEqual(run.await_args.args[0], dict(question=question, public_metered=True, include_topology=True))
                self.assertTrue(run.await_args.kwargs['design'])
                graph = dict(title='Connectivity', nodes=[dict(id='app', label='App'), dict(id='aks', label='AKS', kind='aks')],
                             edges=[dict(source='app', target='aks', label='HTTPS')])
                diagrams = enterprise.public_result(dict(run.return_value, topology=graph, additional_views=[dict(graph, title='Flow')]))
                self.assertEqual([view['title'] for view in diagrams['views']], ['Connectivity', 'Flow'])
                self.assertNotIn('private', str(diagrams))
                run.return_value.update(topology=graph, additional_views=[dict(graph, title='Flow')],
                                        depth='standard', usage=dict(lead=12, tools=31, draft='private'))
                result = await hosted_research(client, identity, 'ai-fdek-abcdefgh12345', question)
                details = research_details(result)
                self.assertEqual(details['views'], diagrams['views'])
                self.assertEqual(details['run']['tools'], 31)
                self.assertEqual(details['diagram_icons']['aks'], 'compute/Kubernetes_Services')
                with self.assertRaises(ValueError):
                    research_details(dict(result, views=[dict(graph, title='<svg>')]))
                with self.assertRaises(ValueError):
                    enterprise.public_result(dict(run.return_value, topology=dict(graph, title='<script>')))
                run.return_value = dict(type='result', depth='quick', text='A stable definition.', citations={})
                quick = await hosted_research(client, identity, 'ai-fdek-abcdefgh12345', question)
                self.assertEqual(research_evidence(quick, allow_quick=True), ('A stable definition.', []))
                from fde.dialogue import PublicResearchFailed
                with self.assertRaises(PublicResearchFailed):
                    research_evidence(quick)
                with self.assertRaises(ValueError):
                    enterprise.public_result(dict(run.return_value, depth='standard'))

                async def research(payload, checkpoint, publish, *, design):
                    for step in ('scope', 'search_docs', 'read_doc', 'writing'):
                        await publish(dict(type='progress', step=step, seconds=1, completed_tools=['private']))
                    return dict(type='result', text='Backup [MS1:P1]', citations={'MS1:P1':passage})

                run.side_effect = research
                updates = []
                streamed = await hosted_research(client, identity, 'ai-fdek-abcdefgh12345', question, progress=updates.append)
                self.assertEqual([item['step'] for item in updates], ['scope', 'search_docs', 'read_doc', 'writing'])
                self.assertEqual(streamed['report'], 'Backup [MS1:P1]')
                run.side_effect = None
                run.return_value = dict(type='result', out_of_scope=True, text='private', citations={})
                self.assertEqual(await hosted_research(client, identity, 'ai-fdek-abcdefgh12345', question),
                                 {'out_of_scope': True})
                run.side_effect = RuntimeError('private provider detail')
                with self.assertRaises(ValueError):
                    await hosted_research(client, identity, 'ai-fdek-abcdefgh12345', question)

    async def test_hosted_worker_honors_the_design_flag(self):
        try:
            from hosted import worker
        except ModuleNotFoundError as error:
            if not error.name.startswith(('azure.ai', 'azure.keyvault', 'azure.monitor', 'opentelemetry')):
                raise
            self.skipTest('Requires the hosted dependencies')
        import httpx

        received = []

        async def run(payload, checkpoint, publish, *, design=True):
            received.append(design)
            return dict(type='result', text='Synthetic answer')

        async def tracer():
            return worker.TracerProvider().get_tracer('test')

        server = worker.build_server(run, lambda job, ticket: (dict(question='Azure?', public_metered=True), None), tracer)
        async with server.router.lifespan_context(server), httpx.AsyncClient(base_url='http://localhost',
                transport=httpx.ASGITransport(app=server)) as client:
            for body in (dict(job='a', ticket='b'), dict(job='a', ticket='b', design=False)):
                self.assertIn('Synthetic answer', (await client.post('/invocations', json=body)).text)
            self.assertEqual((await client.post('/invocations', json=dict(job='a', ticket='b', design=True))).status_code, 422)
        self.assertEqual(received, [True, False])


if __name__ == '__main__':
    unittest.main()
