"""Offline checks for the installer, packages and setup page."""

import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import httpx

from fde.runtime import ANSWER_MODELS, REPORT_MODELS
from infra import build


ROOT = Path(__file__).resolve().parents[1]
RAW = 'https://raw.githubusercontent.com/roie9876/azure-fde/main/'


def resources(template):
    items = template['resources']
    for item in items.values() if isinstance(items, dict) else items:
        yield item
        if item['type'] == 'Microsoft.Resources/deployments':
            yield from resources(item['properties']['template'])


class Installer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.template = json.loads((ROOT / 'infra/azuredeploy.json').read_text(encoding='utf-8'))
        self.wizard = json.loads((ROOT / 'infra/createUiDefinition.json').read_text(encoding='utf-8'))['parameters']

    def test_wizard_matches_template(self):
        parameters = self.template['parameters']
        self.assertLessEqual(self.wizard['outputs'].keys(), parameters.keys())
        self.assertTrue(all('defaultValue' in item for item in parameters.values()))
        self.assertEqual(set(self.wizard['config']['basics']['location']['allowedValues']), set(parameters['location']['allowedValues']))
        elements = {item['name']: item for step in self.wizard['steps'] for item in step['elements']}
        for name, parameter in [('processing', 'modelProcessing'), ('storage', 'storageNetwork'), ('size', 'appServiceSize'),
                                ('model', 'answerModel'), ('record', 'recordConversations')]:
            offered = {item['value'] for item in elements[name]['constraints']['allowedValues']}
            self.assertLessEqual(offered, set(parameters[parameter]['allowedValues']))

    def test_answers_use_the_best_model_by_default(self):
        self.assertEqual(self.template['parameters']['answerModel']['defaultValue'], 'gpt-6.3-astra')
        models = [item for item in resources(self.template) if item['type'] == 'Microsoft.CognitiveServices/accounts/deployments']
        chosen, = [item for item in models if item['properties']['model']['name'] == "[parameters('answerModel')]"]
        self.assertEqual(chosen['condition'], "[not(equals(parameters('answerModel'), 'gpt-5.4-mini'))]")
        self.assertIn("if(equals(parameters('answerModel'), 'gpt-5.4-mini'), 'not-used', parameters('answerModel'))", chosen['name'])
        self.assertEqual(self.template['parameters']['answerModel']['allowedValues'], list(ANSWER_MODELS))
        self.assertEqual(tuple(self.template['variables']['answerVersions']), REPORT_MODELS)
        self.assertIn("'FDE_INTERACTIVE_DEPLOYMENT', parameters('answerModel')", json.dumps(self.template['variables'])
                      + json.dumps(self.template['resources']))

    def test_operating_defaults(self):
        for name in ('chatCapacity', 'embeddingCapacity'):
            self.assertEqual(self.template['parameters'][name]['defaultValue'], 200)
        elements = {item['name']: item for step in self.wizard['steps'] for item in step['elements']}
        self.assertEqual(elements['speed']['defaultValue'], 200)
        self.assertIs(self.template['variables']['siteDefaults']['alwaysOn'], True)
        logs = [item['properties']['applicationLogs'] for item in resources(self.template)
                if item['type'] == 'Microsoft.Web/sites/config' and 'logs' in item['name']]
        self.assertEqual(logs, [{'fileSystem': {'level': 'Information'}}] * 2)

    def test_recording_reaches_only_the_website(self):
        self.assertEqual(self.template['parameters']['recordConversations']['defaultValue'], 'No')
        sites = {item['properties']['siteConfig'] for item in resources(self.template) if item['type'] == 'Microsoft.Web/sites'}
        recorded = [site for site in sites if "'FDE_TRACE_ENTERPRISE_TURNS', if(equals(parameters('recordConversations'), 'Yes'), '1', '0')" in site]
        self.assertEqual(len(recorded), 1)
        self.assertIn("'gateway'", recorded[0])

    def test_both_web_apps_report_to_application_insights(self):
        sites = [item for item in resources(self.template) if item['type'] == 'Microsoft.Web/sites']
        self.assertEqual(len(sites), 2)
        for site in sites:
            settings = site['properties']['siteConfig']
            self.assertIn("'APPLICATIONINSIGHTS_CONNECTION_STRING', reference('monitor').ConnectionString", settings)
            self.assertIn("'ApplicationInsightsAgent_EXTENSION_VERSION', '~3'", settings)
            self.assertEqual(site['tags'], "[variables('siteTags')]")
        self.assertIn('hidden-link: /app-insights-resource-id', self.template['variables']['siteTags'])
        for role in ('gateway', 'worker'):
            self.assertIn('fde/telemetry.py', build.runtime_inputs(role)['files'])

    def test_saved_chats_are_readable_only_by_the_website(self):
        self.assertEqual(self.template['parameters']['chatHistoryDays']['defaultValue'], 90)
        chats, = [item['properties']['template']['resources'] for item in resources(self.template)
                  if item['type'] == 'Microsoft.Resources/deployments' and 'fde-chats-' in item['name']]
        items = list(chats.values() if isinstance(chats, dict) else chats)
        grant, = [item for item in items if item['type'] == 'Microsoft.Authorization/roleAssignments']
        self.assertIn('FdeChats', grant['scope'])
        self.assertIn('id-fde-config-', grant['properties']['principalId'])
        sites = [item['properties']['siteConfig'] for item in resources(self.template) if item['type'] == 'Microsoft.Web/sites']
        self.assertEqual(sum('FDE_CHAT_DAYS' in site for site in sites), 1)

    def test_services_use_sign_in_instead_of_keys(self):
        found = {}
        for item in resources(self.template):
            found.setdefault(item['type'], []).append(item.get('properties', {}))
        storage, = found['Microsoft.Storage/storageAccounts']
        self.assertFalse(storage['allowSharedKeyAccess'] or storage['allowBlobPublicAccess'])
        for kind in ('Microsoft.Search/searchServices', 'Microsoft.CognitiveServices/accounts'):
            self.assertTrue(all(item['disableLocalAuth'] is True for item in found[kind]), kind)
        for container in found['Microsoft.Storage/storageAccounts/blobServices/containers']:
            self.assertEqual(container['publicAccess'], 'None')
        self.assertTrue(found['Microsoft.KeyVault/vaults'][0]['enableRbacAuthorization'])
        self.assertTrue(all(item['httpsOnly'] is True for item in found['Microsoft.Web/sites']))
        script = (ROOT / 'finish-setup.py').read_text(encoding='utf-8')
        self.assertEqual(self.template['variables']['tags']['installer'], 'deploy-to-azure')
        self.assertIn("tags.installer == 'deploy-to-azure'", script)
        self.assertTrue(all(item == {'allow': False} for item in found['Microsoft.Web/sites/basicPublishingCredentialsPolicies']))

    def test_packages_match_source(self):
        for name, role in build.PACKAGES.items():
            build.package_role(role, ROOT / f'packages/{name}.zip', check=True)

    def test_readme_button(self):
        page = (ROOT / 'README.md').read_text(encoding='utf-8')
        target = ('https://portal.azure.com/#create/Microsoft.Template/uri/' + quote(RAW + 'infra/azuredeploy.json', safe='')
                  + '/createUIDefinitionUri/' + quote(RAW + 'infra/createUiDefinition.json', safe=''))
        self.assertIn(target, page)
        from fde.setup_page import COMMAND
        self.assertIn(COMMAND, page)
        self.assertEqual(self.template['outputs']['finishCommand']['value'], COMMAND)

    async def test_site_stays_closed_until_setup_finishes(self):
        from fde import azure_runtime

        with patch.dict('os.environ', {'FDE_SETUP_PENDING': '1'}, clear=True):
            for create in (azure_runtime.create_gateway, azure_runtime.create_worker):
                async with httpx.AsyncClient(base_url='https://example.test', transport=httpx.ASGITransport(app=create())) as client:
                    self.assertIn('One step left', (await client.get('/')).raise_for_status().text)
                    self.assertEqual((await client.get('/healthz')).json(), {'ready': True, 'setup': 'pending'})
                    self.assertEqual((await client.get('/api/session')).status_code, 404)
        with patch.dict('os.environ', {}, clear=True), self.assertRaises(ValueError):
            azure_runtime.create_gateway()


class FinishSetup(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('finish_setup', ROOT / 'finish-setup.py')
        self.setup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.setup)

    def test_choice(self):
        one = dict(name='fde-workspace-a', resourceGroup='rg-one', location='swedencentral')
        two = dict(one, resourceGroup='rg-two')
        self.assertIs(self.setup.choose([one], None), one)
        self.assertIs(self.setup.choose([one, two], 'RG-Two'), two)
        with self.assertRaises(self.setup.SetupError):
            self.setup.choose([], None)
        with patch('builtins.input', return_value='9'), patch('builtins.print'), self.assertRaises(self.setup.SetupError):
            self.setup.choose([one, two], None)

    def test_upload_is_not_repeated_after_a_timeout(self):
        done = dict(complete=True, status=4)
        records, posts = [dict(done, id='old', received_time='1')], []

        class Azure:
            def arm(self, method, route, body=None, **options):
                return dict(properties=dict(hostNameSslStates=[dict(name='x.scm.example', hostType='Repository')], appCommandLine='start'))

            def send(self, method, url, **options):
                if method == 'GET':
                    return list(records)
                posts.append(url)
                records.append(dict(done, id=f'new{len(posts)}', received_time=str(len(posts) + 1)))
                raise setup.SetupError('504')

        setup = self.setup
        with patch.object(setup.time, 'sleep'), patch('builtins.print'):
            app = setup.App(Azure(), '/site')
            app.upload(b'zip', 'start')
            app.wait()
            self.assertEqual(posts, ['https://x.scm.example/api/publish?type=zip&async=true'])
            records[-1].update(status=3, status_text='Deployment has been stopped due to SCM container restart.')
            app.wait()
            self.assertEqual(len(posts), 2)
            records[-1].update(status=3, status_text='pip failed')
            with self.assertRaises(setup.SetupError):
                app.wait()

    def test_research_agent_uses_the_chosen_model(self):
        sent = []
        agent = dict(versions=dict(latest=dict(status='active')), instance_identity=dict(principal_id='agent'))

        class Azure:
            def send(self, method, url, data=None, **options):
                sent.append(data)
                return agent

        self.assertEqual(self.setup.research_agent(Azure(), 'account', b'zip', 'gpt-6.3-astra', '1'), 'agent')
        self.assertIn(b'"FDE_TRACE_ENTERPRISE_TURNS": "1"', sent[1])
        self.assertIn(b'"FDE_DEPLOYMENT": "gpt-6.3-astra"', sent[1])
        self.assertIn(b'"FDE_DESIGN_V21": "1"', sent[1])

    def test_settings_are_kept(self):
        calls = []

        class Azure:
            def arm(self, method, route, body=None, **options):
                calls.append((method, body))
                return dict(properties=dict(KEEP='1', FDE_SETUP_PENDING='1'))

        self.setup.configure(Azure(), '/site', dict(ADDED='2'), remove=('FDE_SETUP_PENDING',))
        self.assertEqual(calls[-1], ('PUT', dict(properties=dict(KEEP='1', ADDED='2'))))

    def test_sign_in_is_limited_to_assigned_people(self):
        sent = []

        class Azure:
            def graph(self, method, route, body=None, missing=False, **options):
                sent.append((method, route, body))
                if route.startswith('applications(') and method == 'GET':
                    return dict(id='object', appId='api' if 'api' in route else 'browser')
                if route.startswith('servicePrincipals(appId'):
                    return None
                if route.endswith('appRoleAssignedTo?$top=999'):
                    return dict(value=[])
                return dict(id='service')

        self.assertEqual(self.setup.sign_in(Azure(), '/subscriptions/x/resourceGroups/y', 'suffix', 'site.example', 'person'), ('api', 'browser'))
        created = {body['appId']: body for method, route, body in sent if route == 'servicePrincipals'}
        self.assertTrue(created['api']['appRoleAssignmentRequired'])
        self.assertEqual(sum(route.endswith('/appRoleAssignedTo') for _, route, _ in sent), 3)
        redirects = [body['spa']['redirectUris'] for _, _, body in sent if body and 'spa' in body]
        self.assertEqual(redirects, [['https://site.example/auth/return', 'https://site.example/']])


if __name__ == '__main__':
    unittest.main()
