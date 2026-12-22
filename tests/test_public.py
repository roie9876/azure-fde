"""Offline contract checks for the public application and deployment."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import httpx
import yaml

from fde import version
from fde.runtime import SourceError, public_question
from research import agent, app_service, topology


class PublicAgent(unittest.IsolatedAsyncioTestCase):
    async def test_site(self):
        host = 'example.azurewebsites.net'
        settings = dict(WEBSITE_HOSTNAME=host, FDE_AUTH_MODE='public', FDE_MANAGED_IDENTITY='1',
                        FDE_RUN_LIVE='1', FDE_SCOPES='chat', OTEL_SDK_DISABLED='true',
                        FDE_ACCOUNT='example', FDE_DEPLOYMENT='gpt-5.4-mini', FDE_PUBLIC_DAILY_TURNS='1')

        async def answer(model, question, **options):
            self.assertTrue(options['focused'])
            self.assertFalse(options['web'])
            return dict(text='Synthetic answer.', citations={}, activity=[], usage=options['trace'].usage)

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, settings, clear=True), \
                patch.object(app_service, 'USAGE', Path(directory)), patch.object(agent, 'run', answer):
            for unlimited in (False, True):
                os.environ['FDE_PUBLIC_UNLIMITED'] = '1' if unlimited else '0'
                app = app_service.create_app()
                async with app.router.lifespan_context(app), httpx.AsyncClient(
                        base_url=f'https://{host}', transport=httpx.ASGITransport(app=app),
                        headers={'x-fde': 'workspace', 'origin': f'https://{host}'}) as client:
                    page = (await client.get('/')).raise_for_status().text
                    self.assertIn('Azure FDE', page)
                    self.assertNotIn('id="confirm"', page)
                    for route in ('/healthz', '/icons.svg', '/api/solo/skills', '/fde-layout.js',
                                  '/fde-topology.js', '/fde-azure2/vm.svg', '/solo-markdown.js'):
                        (await client.get(route)).raise_for_status()
                    config = (await client.get('/api/solo')).raise_for_status().json()
                    self.assertTrue(config['version'].startswith(version.VERSION))
                    self.assertEqual((await client.get('/healthz')).json()['version'], config['version'])
                    self.assertEqual(config['public_daily_turns'], None if unlimited else 1)
                    self.assertEqual(config['research']['max_web'], 0)
                    self.assertEqual((await client.get('/api/solo', headers={'origin': 'https://example.org'})).status_code, 403)
                    request = dict(question='What is Azure Storage?', public_metered=True)
                    blocked = await client.post('/api/solo', json=dict(request, web_search=True))
                    self.assertEqual(blocked.status_code, 422)
                    result = (await client.post('/api/solo', json=request)).raise_for_status().json()
                    self.assertEqual(result['text'], 'Synthetic answer.')
                    again = await client.post('/api/solo', json=request)
                    self.assertEqual(again.status_code, 200 if unlimited else 429)

    def test_public_content(self):
        with self.assertRaises(SourceError):
            public_question('Use my customer email: example@example.org')
        invalid = 'Recommendation.\n```fde-topology\n{"nodes":[],"edges":[]}\n```'
        self.assertEqual(topology.extract(invalid), ('Recommendation.', {'topology_error': True}))

    def test_hosted_delivery(self):
        root = Path(__file__).resolve().parents[1]
        template = json.loads((root / 'infra/azuredeploy.json').read_text())
        self.assertEqual(template['parameters']['dailyTurns']['defaultValue'], 10)
        self.assertEqual(set(template['outputs']), {'config'})
        resources = {item['type']: item for item in template['resources']}
        self.assertIn('Microsoft.CognitiveServices/accounts/projects', resources)
        self.assertIn('Microsoft.CognitiveServices/accounts/deployments', resources)
        self.assertIn('Microsoft.CognitiveServices/accounts/projects/connections', resources)
        runtime = next(item['properties']['template']['resources'] for item in template['resources']
                       if item['type'] == 'Microsoft.Resources/deployments' and 'fde-runtime-' in item['name'])
        settings = {item['type']: item.get('properties', {}) for item in runtime}
        for kind in ('Microsoft.KeyVault/vaults', 'Microsoft.Storage/storageAccounts'):
            self.assertEqual(settings[kind]['publicNetworkAccess'], 'Enabled')
            self.assertEqual(settings[kind]['networkAcls']['defaultAction'], 'Allow')
        self.assertEqual(settings['Microsoft.Storage/storageAccounts/blobServices/containers']['publicAccess'], 'None')
        self.assertTrue(settings['Microsoft.KeyVault/vaults']['enableRbacAuthorization'])
        self.assertFalse(settings['Microsoft.Storage/storageAccounts']['allowSharedKeyAccess'])
        self.assertFalse(settings['Microsoft.Storage/storageAccounts']['allowBlobPublicAccess'])
        with ZipFile(root / 'infra/fde.zip') as web:
            self.assertIn('pilot/remote.py', web.namelist())
            self.assertNotIn('hosted/worker.py', web.namelist())
            self.assertNotIn('pilot/documents.py', web.namelist())
            self.assertIn(b'public-turn-v1', web.read('research/solo.html'))
        manifest = yaml.safe_load((root / 'pilot/azure.yaml').read_text())
        worker = manifest['services']['fde-background-pilot']
        flags = {setting['name']: setting['value'] for setting in worker['environmentVariables']}
        self.assertEqual(flags['FDE_PDF_ANALYZER'], 'prebuilt-layout')
        self.assertEqual(flags['FDE_TRACE_PUBLIC_TURNS'], '1')
        self.assertEqual(flags['OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT'], 'false')
        self.assertIn('379c52cb-64de-498c-8b5b-c6170d6c49d4', (root / 'infra/modules/role-assignments.bicep').read_text())
        site = (root / 'infra/modules/app-service.bicep').read_text()
        self.assertIn('FDE_TRACE_PUBLIC_TURNS', site)
        self.assertIn('pilot.app:create_app', site)
        self.assertIn('@Microsoft.KeyVault(', site)
        self.assertNotIn('ApplicationInsightsAgent_EXTENSION_VERSION', site)
        self.assertNotIn('FDE_ACCOUNT', site)